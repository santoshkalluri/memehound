"""Position warden: held-coin safety re-checks on a spare free key.

Entry-time safety is a snapshot — authorities can be re-instated, Token-2022
extensions can spring, and holder concentration can pile up WHILE we hold.
Every warden.interval_s the warden re-reads mint_info + top10 for each open
position on the dedicated alchemy warden key: at 6 positions max that is
~17M CU/mo, comfortably inside one free key, and it never competes with the
Helius hot path (the warden Rpc's only fallback is the public node).

When Solscan is armed (solscan.enabled + key, solscan.py) each position
also gets a paced total-holder-count read — the second-source rug tell the
top10 RPC read cannot see. Holder drain is a moderate MARK, never a close.

The same cycle also sweeps the ghost's diamond-bag vault mints
(ghost.diamond_bag, vault.py): the rug reflex is one of only two doors out
of the vault, and it reuses these exact checks on the same key — a handful
of bags adds two calls each per pass, cheap. Market insight behind the low
alert rate (user, 2026-07-11): pool drains and authority games rarely
happen above $500k mcap, and bags are high-mcap winners by definition —
they mostly just ride.
"""
from __future__ import annotations

import asyncio
import time

from . import solscan
from . import sources as S
from .audit import NullAudit
from .rpc import Rpc

# absolute severe line: above this the top10 own the float regardless of
# where the baseline was — same threshold family as the entry safety gate
TOP10_SEVERE_PCT = 60.0
# moderate: concentration drifted this many points above the warden's own
# first-pass baseline — flag it for conviction/exit logic, don't fire
TOP10_DRIFT_PTS = 15.0


class PositionWarden:
    def __init__(self, cfg, trader, log, audit=None, rpc=None):
        wcfg = getattr(cfg, "warden", object())
        self.enabled = bool(getattr(wcfg, "enabled", False))
        self.interval_s = max(10.0, float(getattr(wcfg, "interval_s", 120)))
        alch = getattr(cfg, "alchemy", None)
        self.url = str(getattr(alch, "warden_url", "") or "") if alch else ""
        self.trader = trader
        self.log = log
        self.audit = audit or NullAudit()
        # own Rpc on the warden key; its implicit fallback is the PUBLIC
        # node — the warden must never spend the Helius keys
        self.rpc = rpc or (Rpc(self.url, say=log) if self.url else None)
        self.baselines: dict[str, float | None] = {}  # mint -> first-pass top10 (RAM only)
        self._calls = 0            # rough per-day call meter, logged at rollover
        self._calls_day: int | None = None
        # Solscan holder-count second source (solscan.warden_holders): the
        # RPC top10 read cannot see the TOTAL holder count collapsing —
        # evidence + a moderate mark, never an exit gate.
        self.cfg = cfg
        sscfg = getattr(cfg, "solscan", object())
        self.holders_on = (solscan.enabled(cfg)
                           and bool(getattr(sscfg, "warden_holders", True)))
        self.holders_every_s = max(
            0.0, float(getattr(sscfg, "holders_every_s", 600)))
        self.holder_drain_pct = float(
            getattr(sscfg, "holder_drain_pct", 30.0))
        self.solscan_budget = (solscan.budget_for(cfg, say=log)
                               if self.holders_on else None)
        self.holder_baselines: dict[str, int] = {}  # mint -> first-seen count
        self._holder_at: dict[str, float] = {}      # mint -> last probe ts

    @property
    def should_run(self) -> bool:
        """Gate for starting the watch task: flag on AND a key to spend."""
        return self.enabled and bool(self.url) and self.rpc is not None

    async def run(self, stop: asyncio.Event):
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.interval_s)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await self.check_once()
            except Exception as e:                    # one bad pass must not
                self.log(f"⚠ warden pass failed: {e}")  # kill the watch task

    async def check_once(self):
        self._roll_day()
        mints = list(self.trader.positions)
        # closed positions stop being re-baselined on a later re-entry
        # (an empty book clears every baseline and spends nothing below)
        stale_keys = (set(self.baselines) | set(self.holder_baselines)
                      | set(self._holder_at)) - set(mints)
        for stale in stale_keys:
            self.baselines.pop(stale, None)
            self.holder_baselines.pop(stale, None)
            self._holder_at.pop(stale, None)
        for mint in mints:
            if mint in self.trader.positions:         # may close mid-pass
                await self._check_mint(mint)
        await self._check_vault_bags()

    def _severe(self, info: dict, top10: float | None) -> list[str]:
        """The severe lines, shared by positions and vault bags."""
        severe: list[str] = []
        if info.get("mint_renounced") is False:
            severe.append("mint-authority-reinstated")
        if info.get("freeze_renounced") is False:
            severe.append("freeze-authority-reinstated")
        # the entry gates reject trapped mints (score_reasons:
        # token2022-trap), so any trap seen while holding is NEW by definition
        traps = info.get("t22_traps") or []
        if traps:
            severe.append("t22-trap:" + ",".join(traps))
        if top10 is not None and top10 > TOP10_SEVERE_PCT:
            severe.append(f"top10-{top10:.0f}pct")
        return severe

    async def _check_vault_bags(self):
        """Rug reflex for diamond bags: the vault's only FAST door out (the
        catastrophic floor is the slow one — vault.py). Same two reads,
        same severe lines; no baseline/drift lane because a bag has no
        conviction to feed. Booked at last swept price by the vault: the
        on-chain tell precedes the drain, so that is the honest paper fill."""
        vault = getattr(getattr(self.trader, "ghost", None), "vault", None)
        if vault is None or self.rpc is None:
            return
        for mint in sorted(vault.held_mints()):
            bag = vault.bags.get(mint)
            info = await self.rpc.mint_info(mint)
            self._calls += 1
            if info is None or bag is None:
                continue                 # RPC miss: no evidence, no action
            top10 = await self.rpc.top10_pct(mint, info.get("supply") or 0.0)
            self._calls += 1
            severe = self._severe(info, top10)
            if not severe:
                continue
            self.log(f"🚨 warden: vault bag {bag.get('symbol')} "
                     f"{'+'.join(severe)} — booking at last price")
            vault.rug_close(mint, "+".join(severe))
            self.audit.write(
                "trade", "warden_vault_rug", decision="close",
                reason="+".join(severe), mint=mint,
                symbol=bag.get("symbol"),
                evidence={"mint_renounced": info.get("mint_renounced"),
                          "freeze_renounced": info.get("freeze_renounced"),
                          "t22_traps": info.get("t22_traps") or [],
                          "top10_pct": (round(top10, 2)
                                        if top10 is not None else None)})

    async def _holder_probe(self, mint: str) -> int | None:
        """Solscan total-holder count, paced per mint (holders_every_s):
        six positions stay under ~1k calls/day, far inside the monthly
        budget guard. A miss/spent budget is no evidence, no action."""
        if not self.holders_on:
            return None
        now = time.time()
        if now - self._holder_at.get(mint, 0.0) < self.holders_every_s:
            return None
        self._holder_at[mint] = now
        return await solscan.holder_count(self.cfg, self.solscan_budget,
                                          mint)

    async def _check_mint(self, mint: str):
        pos = self.trader.positions.get(mint)
        info = await self.rpc.mint_info(mint)
        self._calls += 1
        if info is None or pos is None:
            return                       # RPC miss: no evidence, no action
        top10 = await self.rpc.top10_pct(mint, info.get("supply") or 0.0)
        self._calls += 1
        # tee the holder table into the insider-flow tracker (one extra
        # getTokenLargestAccounts read on the warden key; held-coin alert
        # edges are written for the discord pusher)
        try:
            table = await self.rpc.holder_table(mint)
            self._calls += 1
            if table:
                self.trader.record_flow(mint, table, pos.symbol, held=True)
        except Exception:
            pass                     # flow read never breaks the safety pass
        first_pass = mint not in self.baselines
        if first_pass:
            self.baselines[mint] = top10
        baseline = self.baselines.get(mint)

        severe = self._severe(info, top10)

        evidence = {"mint_renounced": info.get("mint_renounced"),
                    "freeze_renounced": info.get("freeze_renounced"),
                    "t22_traps": info.get("t22_traps") or [],
                    "top10_pct": round(top10, 2) if top10 is not None else None,
                    "baseline_top10": (round(baseline, 2)
                                       if baseline is not None else None)}
        holders = await self._holder_probe(mint)
        if holders is not None:
            evidence["holders"] = holders
            evidence["baseline_holders"] = self.holder_baselines.setdefault(
                mint, holders)
        if severe:
            self.log(f"🚨 warden: {pos.symbol} {'+'.join(severe)} — "
                     f"closing at market")
            # book at market (force=False: a live sell that fails stays a
            # position, and the warden retries next pass)
            ok = await self.trader.close(mint, None, "warden-rug",
                                         await S.sol_price(), force=False)
            self.audit.write("trade", "warden_rug",
                             decision="close" if ok else "close-failed",
                             reason="+".join(severe), mint=mint,
                             symbol=pos.symbol, evidence=evidence)
            if ok:
                self.baselines.pop(mint, None)
            return
        if (not first_pass and baseline is not None and top10 is not None
                and top10 - baseline >= TOP10_DRIFT_PTS):
            # MODERATE: concentration crept up — mark, never exit; the flag
            # rides pos.risk_flags into conviction and the close journal
            if self.trader._mark_position_risk(pos, ["warden-concentration"]):
                self.log(f"⚠ warden: {pos.symbol} top10 {baseline:.0f}%"
                         f"→{top10:.0f}% — marked warden-concentration")
                self.audit.write("trade", "warden_mark", decision="mark",
                                 reason="warden-concentration", mint=mint,
                                 symbol=pos.symbol, evidence=evidence)
        hbase = self.holder_baselines.get(mint)
        if (holders is not None and hbase
                and holders <= hbase * (1.0 - self.holder_drain_pct / 100.0)):
            # MODERATE: holders are leaving in bulk — a rug tell the top10
            # read can't see; mark for conviction/exit logic, never exit here
            if self.trader._mark_position_risk(pos, ["warden-holder-drain"]):
                self.log(f"⚠ warden: {pos.symbol} holders {hbase}→{holders}"
                         f" — marked warden-holder-drain")
                self.audit.write("trade", "warden_mark", decision="mark",
                                 reason="warden-holder-drain", mint=mint,
                                 symbol=pos.symbol, evidence=evidence)

    def _roll_day(self):
        """Once a day, say roughly what the watching cost."""
        d = time.gmtime().tm_yday
        if self._calls_day is None:
            self._calls_day = d
            return
        if d != self._calls_day:
            self.log(f"🛡 warden: ~{self._calls} rpc calls on the warden key "
                     f"yesterday")
            self._calls_day, self._calls = d, 0
