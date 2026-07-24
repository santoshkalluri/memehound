"""The ghost trader: paper-on-paper A/B for the concentration thesis.

Mirrors every real (paper) entry at probe size, then runs the locked
conviction policy on the same live market: add into confirmed strength,
free-roll the basis at 2x, hold with a wide peak-trail, keep a forever
moonbag. It writes its own ledger and state; it never touches real
positions, budgets, or exits. After ~2 weeks the scoreboard against the
real ledger decides whether the policy earns flags (see
docs/superpowers/specs/2026-07-07-pnl-strategy-design.md).

Positions the real bot closes before confirmation are mirror-closed at the
same fill, so the A/B isolates exactly one variable: what happens to
runners. OFF unless `ghost: {enabled: true}`. Every entry point is
exception-guarded — the ghost can die, trading cannot.

`ghost: {moonshot_ladder: true}` swaps the exit policy for the winner-study
ladder (2026-07-11): bank 25% at +50% (50% on a blow-off tape), trail the
rest 50%-wide until 5x, then 30%. Positions opened under one policy finish
under it — a flag flip mid-flight must not contaminate the measurement.

`ghost: {diamond_bag: true}` answers the standing complaint (2026-07-11):
the bot always sells EVERYTHING — no position ever diamond-hands, so a coin
running 2M→100M after our exit earns us nothing. When the ladder's trailing
stop fires the FINAL close on a winner, only 80% sells; the other 20%
becomes a DIAMOND BAG in the vault (vault.py, data/ghost_vault.json) —
no trail, no stop, no max-hold, exits only on the warden's rug reflex or
the catastrophic floor.

`ghost: {leader_keep: true}` (2026-07-14): copy positions whose leader
grades DIAMOND hands (kept bags / ridden 5x — scout hands grade) borrow the
leader's patience. When the real bot's CLOCK exit (max-hold) closes such a
copy while the leader still holds, the ghost does NOT mirror-close — it
keeps riding until the leader sells >=50% of what we watched them buy
(then we leave with them), the ladder's own bank/trail takes over past
+50%, or the dead-route reap fires. Paper/mid leaders get the plain ladder:
their patience is measured absent, so ours stays ours. Never holds blind:
keeping requires the leader's buy size to have been observed on the feed;
an unobserved leader falls back to the ladder. Measured motive: 10/40
roster wallets hold live bags (one 26 bags, one 70% kept 23.6 days) while
our copies clock out at 6h — the febu complaint, A/B-tested before any
real behavior changes.

Ledger `"final": True` (2026-07-24): rows whose `pnl` carries the RUNNING
banked-minus-invested total appear more than once per position (e.g.
trail-close -> dust-sweep on the same coin) — summing every pnl row
double-counts. Every row written at the moment a position fully dies
(state -> "closed": mirror-close, stage-stop, stage-maxhold,
stage-bag-close, ladder-trail-close, leader-exit-close, dust-sweep, dead;
plus the vault's terminal vault-rug / vault-floor-dead) is stamped
final=True, so consumers sum pnl over final rows only — exactly one per
position lifetime. pnl semantics on every row are unchanged.
"""
from __future__ import annotations

import json
import os
import time

from .vault import GhostVault

CONFIRM1_X = 1.75      # price multiple that unlocks add #1 (sized 2x probe)
CONFIRM2_X = 3.0       # price multiple that unlocks add #2 (sized 3x probe)
NEAR_PEAK = 0.92       # adds fire only at/near highs — into strength,
                       # never into a retrace (audit 2026-07-07 finding #4)
ADD_MIN_COND = 3       # monster conditions required for adds (strict bar)
COND_FRESH_S = 600     # a condition reading stays valid this long
FREEROLL_X = 2.0       # sell invested basis once (house money from here)
FREEROLL_THIN_X = 1.5  # thin pools free-roll earlier (locked knob #2)
THIN_LIQ_USD = 15_000
TRAIL_KEEP = 0.60      # exit run when price <= 60% of peak
MOONBAG = 0.12         # fraction of the run that never sells (locked #4)
DEAD_AFTER_S = 24 * 3600
SAVE_EVERY_S = 5.0

# --- moonshot exit ladder (ghost.moonshot_ladder) ---------------------------
# Winner study 2026-07-11 (859 shadow marks, 62 dense price paths): once a
# mark tags +50%, NOTHING died within 4h but 48% round-tripped — the enemy
# is the round-trip, not the rug. Eventual 5x+ elites dipped median 50%,
# p90 91% from peak mid-run (febu: -91% mid-8.9x) and reclaimed; the killer
# shakeout sits in the 2.3x-4x band at 40-70% deep. Wide-then-tight kept
# 7/7 elites above 5x in-sample: 2.96x avg vs 2.25x hold-4h, and the edge
# survives dropping the top-2 outlier paths (2.30x vs 2.03/2.10 for flat
# trails). Widths are a prior from 4 days / 7 elite paths, not a fit —
# re-run the study after 2-3 more weeks of marks.
LADDER_BANK_X = 1.5          # the +50% checkpoint arms the ladder
LADDER_BANK_FRAC = 0.25      # bank a quarter (not half): <0.9x finishes drop
                             # 39% -> ~5% while 5x+ tails stay intact
LADDER_TRAIL_KEEP = 0.50     # wide 50% trail: elites' median dip IS 50%; a
                             # 25-30% trail there amputates most 5x runs
LADDER_TIGHT_X = 5.0         # past 5x from entry...
LADDER_TIGHT_KEEP = 0.70     # ...tighten to 30% — kept 7/7 elites in-sample
# Blow-off override: a +50% print on vol5>=50k / br>=0.60 / trend>=10 had
# ZERO 3x+ continuation (vol5>=50k fired on 13 hit50 marks: 0/24 winners,
# 8 round-trips; br>=0.60 hit 11% vs 17% base) — treat that +50% as the
# exit, not the free-roll: bank half and trail tight immediately.
BLOWOFF_VOL5 = 50_000.0
BLOWOFF_BR = 0.60
BLOWOFF_TREND = 10.0
LADDER_BANK_FRAC_BLOWOFF = 0.50
LADDER_BLOWOFF_KEEP = 0.75   # tight 25% trail from the bank onward
FEAT_FRESH_S = 600           # mark-time features stick this long (like cond);
                             # stale/missing features default to the WIDE path
# --- diamond bag (ghost.diamond_bag) ----------------------------------------
# The ladder's trail close on a winner keeps this fraction as a vault bag
# (user chose 20%, 2026-07-11) instead of selling everything — the answer to
# "we sold the lot and it went 2M→100M without us". Winners only: a shallow
# bank plus a deep trail CAN print a small loser, and losers never bag.
BAG_FRAC = 0.20

# stage-scaled micro ladder (backtest 2026-07-24, 162 replayed positions:
# +79% vs the current ladder, robust +$454..490 across knob sweeps; cost =
# median trade turns red — the moonshot side of the two-trader doctrine)
STAGE_LIQ_MAX = 25_000       # "micro" = entry pool below this
STAGE_R1_X = 2.5             # first bank at +150% (real book banks +40%)
STAGE_R2_X = 4.0             # second bank at +300%
STAGE_STOP_X = 0.80          # same -20% stop as the real book
STAGE_TRAIL_KEEP = 0.50      # wide 50% trail once R1 armed...
STAGE_TIGHT_KEEP = 0.70      # ...tighten to 30% past 5x
STAGE_TIGHT_X = 5.0
STAGE_BAG_FRAC = 0.12        # final close keeps a trailed moonbag
STAGE_BAG_TRAIL = 0.40       # bag sells 40% off its own peak
STAGE_CONFIRM_X = 1.4        # below the real book's first rung the A/B is
                             # non-differential: mirror the real close
# --- leader-keep (ghost.leader_keep) -----------------------------------------
# a leader sell of >=50% of the tokens we watched them accumulate since our
# entry counts as "leader exited" — smaller trims are how diamond hands bank
CLOCK_EXITS = ("max-hold",)   # real-bot exits that are a CLOCK, not a verdict
LEADER_EXIT_FRAC = 0.50


class Ghost:
    def __init__(self, cfg, data_dir: str, log=None):
        g = getattr(cfg, "ghost", None)
        self.enabled = bool(getattr(g, "enabled", False)) if g else False
        # new opens follow this policy; in-flight positions keep the policy
        # they opened under (recorded per-position as p["policy"])
        self.moonshot = bool(getattr(g, "moonshot_ladder", False)) if g else False
        self.stage = bool(getattr(g, "stage_ladder", False)) if g else False
        self.diamond = bool(getattr(g, "diamond_bag", False)) if g else False
        self.leader_keep = bool(getattr(g, "leader_keep", False)) if g else False
        self.log = log or (lambda *_: None)
        self.state_path = os.path.join(data_dir, "ghost_state.json")
        self.ledger_path = os.path.join(data_dir, "ghost-ledger.jsonl")
        self.pos: dict[str, dict] = {}
        self.errors = 0
        self._last_save = 0.0
        # the vault exists whenever the ghost runs (not only when diamond_bag
        # is on): bags vaulted before a flag flip must keep being managed
        self.vault: GhostVault | None = None
        if self.enabled:
            self._load()
            self.vault = GhostVault(cfg, data_dir, self._ledger, self.log)

    # ---------------------------------------------------------------- intake
    def on_open(self, mint: str, symbol: str, price: float, usd: float,
                entry_liq: float = 0.0, now: float | None = None,
                leader: str = "", hands: str = "",
                leader_tokens: float = 0.0):
        if not self.enabled or not price or not usd:
            return
        prev = self.pos.get(mint)
        if prev is not None:
            if prev["state"] != "closed":
                return                    # still riding (incl. moonbag)
            # re-entry: archive the closed record so the mirror keeps
            # covering EVERY real trade (audit 2026-07-07 finding #1)
            self.pos[f"{mint}#{int(prev['opened'])}"] = self.pos.pop(mint)
        try:
            now = now or time.time()
            self.pos[mint] = {
                "mint": mint, "symbol": symbol, "e": price, "peak": price,
                "tokens": usd / price, "invested": usd, "probe": usd,
                "banked": 0.0, "adds": 0, "freerolled": False,
                "thin": bool(entry_liq and entry_liq < THIN_LIQ_USD),
                "state": "open", "opened": now, "last_px_t": now,
                "last_px": price,
                "policy": ("stage" if (self.stage and entry_liq
                                       and entry_liq < STAGE_LIQ_MAX)
                           else "ladder" if self.moonshot else "classic"),
                # leader-keep bookkeeping: who led us in, their measured
                # temperament, and their observed token flow since our entry
                # (the trigger buy seeds it — zero seed = unobservable =
                # never kept)
                "leader": leader, "hands": hands,
                "ldr_bought": float(leader_tokens or 0.0), "ldr_sold": 0.0,
            }
            self._ledger({"t": now, "ev": "open", "mint": mint,
                          "symbol": symbol, "price": price, "usd": usd,
                          "policy": self.pos[mint]["policy"],
                          "hands": hands})
            self._save(now, force=True)   # an open must survive a crash
            self._housekeep(now)
        except Exception:
            self.errors += 1

    def _housekeep(self, now: float):
        """Bound the state: archived/closed records beyond the cap drop
        oldest-first (the ledger keeps the full history); moonbags whose
        remaining value decayed to dust close at last price (locked knob #4:
        forever bag, dust swept)."""
        for m, p in list(self.pos.items()):
            if (p["state"] == "moonbag"
                    and p["tokens"] * (p.get("last_px") or 0) < 0.50
                    and now - p["last_px_t"] > 6 * 3600):
                p["banked"] += p["tokens"] * (p.get("last_px") or 0)
                p["tokens"], p["state"] = 0.0, "closed"
                self._ledger({"t": now, "ev": "dust-sweep", "mint": p["mint"],
                              "final": True,
                              "pnl": round(p["banked"] - p["invested"], 2)})
        closed = [m for m, p in self.pos.items() if p["state"] == "closed"]
        if len(closed) > 400:
            closed.sort(key=lambda m: self.pos[m].get("opened", 0))
            for m in closed[:len(closed) - 400]:
                del self.pos[m]

    def on_price(self, mint: str, price: float, now: float | None = None,
                 cond: int | None = None, veto: bool | None = None,
                 feats: tuple | None = None, mcap: float | None = None):
        """cond/veto are the monster-condition readings computed by the
        trader when token context exists; they stick for COND_FRESH_S so
        tick-path calls without context still see the last reading.
        feats = (vol_m5, buy_ratio_m5, trend) — the blow-off tells the
        winner study measured at the +50% mark; sticky like cond.
        mcap is best-effort context for the diamond bag's vault record
        (mcap-at-vaulting): sticky, last reading wins, 0 when never seen."""
        if not self.enabled or not price:
            return
        try:
            self._on_price(mint, price, now or time.time(), cond, veto,
                           feats, mcap)
        except Exception:
            self.errors += 1

    def _on_price(self, mint: str, price: float, now: float,
                  cond: int | None, veto: bool | None,
                  feats: tuple | None = None, mcap: float | None = None):
        p = self.pos.get(mint)
        if not p or p["state"] not in ("open", "moonbag"):
            return
        p["last_px_t"] = now
        p["last_px"] = price
        p["peak"] = max(p["peak"], price)
        if cond is not None:
            p["cond"], p["cond_t"], p["veto"] = cond, now, bool(veto)
        if feats is not None:
            p["vol5"], p["br"], p["trendf"] = feats
            p["feat_t"] = now
        if mcap:
            p["mcap"] = mcap
        if p.get("policy") == "stage":
            self._stage(p, price, now)     # handles its own moonbag trail
            self._save(now)
            return
        if p["state"] == "moonbag":
            self._save(now)
            return
        if p.get("policy") in ("ladder", "leader-keep"):
            # leader-keep is the ladder plus borrowed patience — the bank
            # and trail keep managing a kept position exactly the same
            self._ladder(p, price, now)
            self._save(now)
            return
        x = price / p["e"]
        # adds into strength, never down (locked #3: max 2): price bar AND
        # at/near the highs AND fresh monster conditions AND no narrative
        # veto (arming is a sizing event). One add per price event.
        armed = (p.get("cond", 0) >= ADD_MIN_COND
                 and now - p.get("cond_t", 0) < COND_FRESH_S
                 and not p.get("veto")
                 and price >= NEAR_PEAK * p["peak"])
        if armed and p["adds"] == 0 and x >= CONFIRM1_X:
            self._buy(p, 2 * p["probe"], price, now, "add-1")
        elif armed and p["adds"] == 1 and x >= CONFIRM2_X:
            self._buy(p, 3 * p["probe"], price, now, "add-2")
        # free-roll once: basis out, house money rides (thin pools earlier)
        bar = FREEROLL_THIN_X if p["thin"] else FREEROLL_X
        if not p["freerolled"] and x >= bar:
            sell = min(p["invested"] / price, p["tokens"])
            p["tokens"] -= sell
            p["banked"] += sell * price
            p["freerolled"] = True
            self._ledger({"t": now, "ev": "freeroll", "mint": mint,
                          "price": price, "usd": round(sell * price, 2)})
        # wide structural trail (price backstop half; condition-break exits
        # join when the monster score ships)
        if p["peak"] >= 2 * p["e"] and price <= TRAIL_KEEP * p["peak"]:
            run = p["tokens"] * (1 - MOONBAG)
            p["banked"] += run * price
            p["tokens"] -= run
            p["state"] = "moonbag"
            # peak+banked ride along so the nightly autopsy can grade
            # capture-of-peak straight off the ledger (stuck at 0.14-0.15
            # of peak on the REAL book for three straight days, 07-10)
            self._ledger({"t": now, "ev": "trail-close", "mint": mint,
                          "price": price, "usd": round(run * price, 2),
                          "peak": p["peak"], "banked": round(p["banked"], 2),
                          "pnl": round(p["banked"] - p["invested"], 2)})
        self._save(now)

    # --------------------------------------------------- stage-scaled micro
    def _stage(self, p: dict, price: float, now: float):
        """Micro-caps hold for +150%/+300% behind the same -20% stop; wide
        trail; final close keeps a 12% moonbag trailed 40% off its peak."""
        mint = p["mint"]
        x = price / p["e"]
        if p["state"] == "moonbag":
            p["bag_peak"] = max(p.get("bag_peak", price), price)
            if price <= p["bag_peak"] * (1 - STAGE_BAG_TRAIL):
                p["banked"] += p["tokens"] * price
                p["tokens"] = 0.0
                p["state"] = "closed"
                self._ledger({"t": now, "ev": "stage-bag-close",
                              "mint": mint, "price": price,
                              "policy": "stage", "final": True,
                              "banked": round(p["banked"], 2),
                              "pnl": round(p["banked"] - p["invested"], 2)})
            return
        if not p.get("sb1") and x <= STAGE_STOP_X:
            p["banked"] += p["tokens"] * price
            p["tokens"] = 0.0
            p["state"] = "closed"
            self._ledger({"t": now, "ev": "stage-stop", "mint": mint,
                          "price": price, "policy": "stage", "final": True,
                          "banked": round(p["banked"], 2),
                          "pnl": round(p["banked"] - p["invested"], 2)})
            return
        if not p.get("sb1") and x >= STAGE_R1_X:
            sell = p["tokens"] * 0.25
            p["tokens"] -= sell
            p["banked"] += sell * price
            p["sb1"] = True
            self._ledger({"t": now, "ev": "stage-bank1", "mint": mint,
                          "price": price, "usd": round(sell * price, 2)})
        elif p.get("sb1") and not p.get("sb2") and x >= STAGE_R2_X:
            sell = p["tokens"] * 0.5
            p["tokens"] -= sell
            p["banked"] += sell * price
            p["sb2"] = True
            self._ledger({"t": now, "ev": "stage-bank2", "mint": mint,
                          "price": price, "usd": round(sell * price, 2)})
        if (p.get("sb1") and p["tokens"] > 0
                and p["peak"] >= STAGE_R1_X * p["e"]):
            keep = (STAGE_TIGHT_KEEP if p["peak"] >= STAGE_TIGHT_X * p["e"]
                    else STAGE_TRAIL_KEEP)
            if price <= keep * p["peak"]:
                bag = p["tokens"] * STAGE_BAG_FRAC
                p["banked"] += (p["tokens"] - bag) * price
                p["tokens"] = bag
                p["bag_peak"] = price
                p["state"] = "moonbag"
                self._ledger({"t": now, "ev": "stage-trail-close",
                              "mint": mint, "price": price,
                              "peak": p["peak"], "policy": "stage",
                              "banked": round(p["banked"], 2),
                              "pnl": round(p["banked"] - p["invested"], 2)})
                return
        if (p["state"] == "open" and not p.get("sb1")
                and now - p["opened"] > 360 * 60):
            p["banked"] += p["tokens"] * price
            p["tokens"] = 0.0
            p["state"] = "closed"
            self._ledger({"t": now, "ev": "stage-maxhold", "mint": mint,
                          "price": price, "policy": "stage", "final": True,
                          "banked": round(p["banked"], 2),
                          "pnl": round(p["banked"] - p["invested"], 2)})

    # ------------------------------------------------------- moonshot ladder
    def _ladder(self, p: dict, price: float, now: float):
        """Winner-study exit ladder (2026-07-11). After the +50% bank there
        is deliberately NO stop-loss / max-hold / conviction exit on the bag
        — only the peak trail below and the dead-route reap: the study's
        hit50 cohort had zero 4h deaths, and its 5x+ elites survived median
        50% (p90 91%) drawdowns before reclaiming."""
        x = price / p["e"]
        mint = p["mint"]
        if not p.get("lb_done") and x >= LADDER_BANK_X:
            # bank once at +50%. Blow-off character at the mark = de-risk
            # now (0/24 such marks continued to 3x); a fresh feature reading
            # is required — stale/missing defaults to the wide path.
            blow = (now - p.get("feat_t", 0) < FEAT_FRESH_S
                    and ((p.get("vol5") or 0) >= BLOWOFF_VOL5
                         or (p.get("br") or 0) >= BLOWOFF_BR
                         or (p.get("trendf") or 0) >= BLOWOFF_TREND))
            frac = LADDER_BANK_FRAC_BLOWOFF if blow else LADDER_BANK_FRAC
            sell = p["tokens"] * frac
            p["tokens"] -= sell
            p["banked"] += sell * price
            p["lb_done"], p["blowoff"] = True, blow
            self._ledger({"t": now, "ev": "ladder-bank", "mint": mint,
                          "price": price, "frac": frac, "blowoff": blow,
                          "usd": round(sell * price, 2)})
        # monster-condition adds survive under the ladder, but spend is
        # capped at banked proceeds — the ghost bag never sinks new money
        # beyond the probe (task bar 2026-07-11)
        armed = (p.get("cond", 0) >= ADD_MIN_COND
                 and now - p.get("cond_t", 0) < COND_FRESH_S
                 and not p.get("veto")
                 and price >= NEAR_PEAK * p["peak"])
        if armed and p["adds"] == 0 and x >= CONFIRM1_X:
            self._ladder_add(p, 2 * p["probe"], price, now, "add-1")
        elif armed and p["adds"] == 1 and x >= CONFIRM2_X:
            self._ladder_add(p, 3 * p["probe"], price, now, "add-2")
        # peak trail on the remainder: wide 50% until 5x, then 30%; blow-off
        # entries trail tight 25% from the bank. Two consecutive breaching
        # ticks confirm — the study's calibration used 2-tick confirmation
        # (radar mcap sightings spike; one bad print must not eject a run).
        # Full exit, no moonbag: the ladder measures exactly the studied
        # policy, and its own wide trail already holds the moonshot tail.
        if p.get("lb_done") and p["tokens"] > 0:
            keep = (LADDER_BLOWOFF_KEEP if p.get("blowoff")
                    else LADDER_TIGHT_KEEP
                    if p["peak"] >= LADDER_TIGHT_X * p["e"]
                    else LADDER_TRAIL_KEEP)
            if price <= keep * p["peak"]:
                if p.get("breach"):
                    # DIAMOND BAG (2026-07-11): on the ladder's FINAL close
                    # of a WINNER, sell only 80% — 20% vaults as a lottery
                    # ticket (vault.py). Post-bank this close is a winner by
                    # construction ALMOST always; the explicit profit check
                    # keeps the rare shallow-bank/deep-trail loser bagless.
                    bag = 0.0
                    if (self.diamond and self.vault is not None
                            and p["banked"] + p["tokens"] * price
                            > p["invested"]):
                        bag = p["tokens"] * BAG_FRAC
                        self.vault.add_bag(mint, p["symbol"], bag, price,
                                           p["e"], p["peak"],
                                           p.get("mcap") or 0.0, now)
                    p["banked"] += (p["tokens"] - bag) * price
                    p["tokens"] = 0.0
                    p["state"] = "closed"
                    self._ledger({"t": now, "ev": "ladder-trail-close",
                                  "mint": mint, "price": price,
                                  "final": True,
                                  "peak": p["peak"], "keep": keep,
                                  "policy": p.get("policy"),
                                  "bag_usd": round(bag * price, 2),
                                  "banked": round(p["banked"], 2),
                                  "pnl": round(p["banked"] - p["invested"], 2)})
                else:
                    p["breach"] = True
            else:
                p["breach"] = False

    def _ladder_add(self, p: dict, usd: float, price: float, now: float,
                    ev: str):
        room = p["banked"] - p.get("adds_spent", 0.0)
        usd = min(usd, room)
        if usd < 1.0:               # no room yet: retry while armed, skip dust
            return
        p["adds_spent"] = p.get("adds_spent", 0.0) + usd
        self._buy(p, usd, price, now, ev)

    def on_prices(self, prices: dict, now: float | None = None,
                  exclude: set | None = None):
        """Sweep prices for ghost-held mints. `exclude` = mints the exit
        ladder already fed this cycle (avoids double on_price per sweep,
        which could fire two adds in one pass — audit finding #10)."""
        if not self.enabled:
            return
        now = now or time.time()
        for mint, p in list(self.pos.items()):
            if p["state"] == "closed" or (exclude and mint in exclude):
                continue
            px = prices.get(mint)
            if px:
                self.on_price(mint, px, now)
        # vault bags re-price on the same sweep, best-effort (task point 4);
        # the clock-only sweep runs regardless so the catastrophic floor
        # books bags whose route died mid-drawdown
        if self.vault is not None:
            try:
                for mint in self.vault.held_mints():
                    px = prices.get(mint)
                    if px:
                        self.vault.on_price(mint, px, now)
                self.vault.sweep(now)
            except Exception:
                self.errors += 1

    def on_leader_event(self, mint: str, wallet: str, side: str,
                        tokens: float, now: float | None = None):
        """Wallet-feed event from OUR leader in a mint the ghost still rides.
        Tracks their token flow since our entry; a >=50% sell releases a
        kept position — we borrowed the leader's patience, so we leave when
        they do (at last seen price: the sell event itself carries none)."""
        if not self.enabled:
            return
        try:
            p = self.pos.get(mint)
            if (not p or p["state"] != "open"
                    or wallet != p.get("leader") or not tokens):
                return
            now = now or time.time()
            if (side or "").upper() == "BUY":
                p["ldr_bought"] = p.get("ldr_bought", 0.0) + tokens
            else:
                p["ldr_sold"] = p.get("ldr_sold", 0.0) + tokens
                if p.get("kept") and self._leader_exited(p):
                    px = p.get("last_px") or 0.0
                    p["banked"] += p["tokens"] * px
                    p["tokens"] = 0.0
                    p["state"] = "closed"
                    self._ledger({"t": now, "ev": "leader-exit-close",
                                  "mint": mint, "price": px,
                                  "final": True, "peak": p["peak"],
                                  "policy": p.get("policy"),
                                  "banked": round(p["banked"], 2),
                                  "pnl": round(p["banked"] - p["invested"],
                                               2)})
            self._save(now)
        except Exception:
            self.errors += 1

    @staticmethod
    def _leader_exited(p: dict) -> bool:
        bought = p.get("ldr_bought", 0.0)
        return bought > 0 and p.get("ldr_sold", 0.0) >= LEADER_EXIT_FRAC * bought

    def on_real_close(self, mint: str, price: float | None,
                      now: float | None = None, reason: str = ""):
        """Real bot fully exited. Unconfirmed ghost positions mirror the
        close (isolates the runner variable); confirmed ones keep riding.

        leader_keep divergence: a CLOCK exit (max-hold — a timer, not a
        verdict on the coin) on a diamond-hands leader's copy does NOT
        mirror while that leader observably still holds. Every judgment
        exit (stop-loss, rug, dev-sold, leader-sold…) mirrors as before —
        the policy borrows patience, never overrides safety."""
        if not self.enabled:
            return
        try:
            p = self.pos.get(mint)
            if not p or p["state"] != "open":
                return
            now = now or time.time()
            if (self.leader_keep and p.get("policy") == "ladder"
                    and reason in CLOCK_EXITS
                    and p.get("hands") == "diamond"
                    and p.get("ldr_bought", 0.0) > 0
                    and not self._leader_exited(p) and not p.get("kept")):
                p["kept"] = True
                p["policy"] = "leader-keep"   # A/B scoreboard splits on this
                self._ledger({"t": now, "ev": "leader-keep", "mint": mint,
                              "reason": reason, "peak": p["peak"],
                              "price": p.get("last_px") or 0.0,
                              "leader": p.get("leader", "")})
                self._save(now, force=True)
                return
            # "confirmed" = the policy's first divergence point: the +50%
            # bank for the ladder, add-1 (1.75x) for the classic policy —
            # so each A/B isolates behavior past its own checkpoint
            bar = (STAGE_CONFIRM_X if p.get("policy") == "stage"
                   else LADDER_BANK_X
                   if p.get("policy") in ("ladder", "leader-keep")
                   else CONFIRM1_X)
            if p["peak"] < bar * p["e"] and not p.get("kept"):
                px = price or 0.0
                p["banked"] += p["tokens"] * px
                p["tokens"] = 0.0
                p["state"] = "closed"
                self._ledger({"t": now, "ev": "mirror-close", "mint": mint,
                              "price": px, "final": True,
                              "peak": p["peak"],
                              "policy": p.get("policy"),
                              "banked": round(p["banked"], 2),
                              "pnl": round(p["banked"] - p["invested"], 2)})
                self._save(now, force=True)
        except Exception:
            self.errors += 1

    def reap(self, now: float | None = None):
        """No route for a day = dead: book what remains at zero."""
        if not self.enabled:
            return
        try:
            now = now or time.time()
            for p in self.pos.values():
                if (p["state"] in ("open", "moonbag")
                        and now - p["last_px_t"] > DEAD_AFTER_S):
                    p["tokens"] = 0.0
                    p["state"] = "closed"
                    self._ledger({"t": now, "ev": "dead", "mint": p["mint"],
                                  "final": True, "peak": p["peak"],
                                  "policy": p.get("policy"),
                                  "banked": round(p["banked"], 2),
                                  "pnl": round(p["banked"] - p["invested"], 2)})
            self._save(now)
        except Exception:
            self.errors += 1

    # ---------------------------------------------------------------- reads
    def pending_mints(self) -> set[str]:
        if not self.enabled:
            return set()
        out = {m for m, p in self.pos.items()
               if p["state"] in ("open", "moonbag")}
        if self.vault is not None:
            # held bags want quotes too — a handful of extra free Jupiter
            # lookups on the sweep that already runs
            out |= self.vault.held_mints()
        return out

    def stats(self) -> dict:
        states = {}
        invested = banked = riding = 0.0
        for p in self.pos.values():
            states[p["state"]] = states.get(p["state"], 0) + 1
            invested += p["invested"]
            banked += p["banked"]
            if p["state"] in ("open", "moonbag"):
                # mark-to-market at last seen price: without this the
                # moonbag tail counts ZERO and the scoreboard is biased
                # against the very thesis under test (audit finding #5)
                riding += p["tokens"] * (p.get("last_px") or 0)
        out = {"enabled": self.enabled, "positions": len(self.pos),
               "states": states, "invested": round(invested, 2),
               "banked": round(banked, 2), "riding_usd": round(riding, 2),
               "pnl_marked": round(banked + riding - invested, 2),
               "errors": self.errors}
        if self.vault is not None:
            # the lottery tickets in the morning report: count, banked
            # profit forgone, mark-to-market, best bag (task point 4)
            out["vault"] = self.vault.stats()
        return out

    # ---------------------------------------------------------------- plumbing
    def _buy(self, p: dict, usd: float, price: float, now: float, ev: str):
        p["tokens"] += usd / price
        p["invested"] += usd
        p["adds"] += 1
        self._ledger({"t": now, "ev": ev, "mint": p["mint"], "price": price,
                      "usd": usd})

    def _ledger(self, row: dict):
        with open(self.ledger_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def _save(self, now: float, force: bool = False):
        if not force and now - self._last_save < SAVE_EVERY_S:
            return
        self._last_save = now
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"pos": self.pos}, fh)
        os.replace(tmp, self.state_path)

    def _load(self):
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                self.pos = json.load(fh).get("pos") or {}
        except (OSError, ValueError):
            self.pos = {}
