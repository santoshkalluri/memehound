"""Position warden: held-coin safety re-checks on a spare free key.

Entry-time safety is a snapshot — authorities can be re-instated, Token-2022
extensions can spring, and holder concentration can pile up WHILE we hold.
Every warden.interval_s the warden re-reads mint_info + top10 for each open
position on the dedicated alchemy warden key: at 6 positions max that is
~17M CU/mo, comfortably inside one free key, and it never competes with the
Helius hot path (the warden Rpc's only fallback is the public node).
"""
from __future__ import annotations

import asyncio
import time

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
        # budget guard: an empty book spends nothing
        if not mints:
            self.baselines.clear()
            return
        # closed positions stop being re-baselined on a later re-entry
        for stale in set(self.baselines) - set(mints):
            self.baselines.pop(stale, None)
        for mint in mints:
            if mint in self.trader.positions:         # may close mid-pass
                await self._check_mint(mint)

    async def _check_mint(self, mint: str):
        pos = self.trader.positions.get(mint)
        info = await self.rpc.mint_info(mint)
        self._calls += 1
        if info is None or pos is None:
            return                       # RPC miss: no evidence, no action
        top10 = await self.rpc.top10_pct(mint, info.get("supply") or 0.0)
        self._calls += 1
        first_pass = mint not in self.baselines
        if first_pass:
            self.baselines[mint] = top10
        baseline = self.baselines.get(mint)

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

        evidence = {"mint_renounced": info.get("mint_renounced"),
                    "freeze_renounced": info.get("freeze_renounced"),
                    "t22_traps": traps,
                    "top10_pct": round(top10, 2) if top10 is not None else None,
                    "baseline_top10": (round(baseline, 2)
                                       if baseline is not None else None)}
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
