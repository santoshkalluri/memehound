"""insiderflow — read which way the insiders on a coin are moving.

The dev-sell alarm (launch.py) catches an insider selling from their OWN
wallet. It is blind to the shell game: insider TRANSFERS the bag to a fresh
wallet, and the fresh wallet sells — the insider's wallet never shows a sell,
so the alarm stays quiet while the exit happens next door. The user named
this exactly (2026-07-15).

We don't chase transfers (a transfer-parse per coin is dear and noisy). We
watch the TOP-20 HOLDER TABLE over time — because tokens moved by a transfer
still have to SIT somewhere, they can't leave the table, only change seats:

  accumulating  — aggregate top-holder balance rising over the window
  holding       — flat within epsilon
  distributing  — aggregate falling (the ordinary exit; we can't always see
                  the matching swap-sell, so a fall alone is enough)
  shell-exit    — one holder's balance drops ≥DROP in a single diff AND a
                  previously-unseen address appears holding ≈ the missing
                  amount (±MATCH). If that fresh wallet then starts falling in
                  a later diff, it is confirmed 'shell-exit-selling'.

Snapshots are HOLDER TABLES the system already reads: the position warden
re-reads top holders for every open coin every ~2min (positionwarden.py) — we
tee those in for free. Re-look candidates and insider-survivor mints get a
slower dedicated read on the spare holder key.

State per mint lives in a small history ring, persisted lightly to
data/insider-flow.json (atomic, 48h prune). Pure functions here; the daemon
owns cadence and the alert/veto wiring.
"""
from __future__ import annotations

import gzip
import json
import os
import time

# --- classifier thresholds (share, per-diff, of the tracked top-N float) ---
ACCUM_RISE = 0.05          # top-holder aggregate up >5% of supply-share -> accumulating
DISTRIB_FALL = 0.05        # aggregate down >5% -> distributing
EPSILON = 0.02             # within ±2% -> holding
SHELL_DROP = 0.40          # a single holder shedding ≥40% of their balance...
SHELL_MATCH = 0.15         # ...and a fresh wallet appears with ≈ that (±15%)
HISTORY = 8                # snapshots kept per mint
PRUNE_S = 48 * 3600        # forget a mint not refreshed in 48h

# --- whale-holdings counter (2026-08-04, unfair-players study) ------------
# A top-table holder sitting on >=1% of supply is a whale seat. Direction,
# not prints, is the upside signal (net-buying whales 10.6% vs net-selling
# 4.8% up1.5) — the counter records what the study could not study because
# no holdings HISTORY ever existed (insider-flow kept 1 live mint, 0 rows).
WHALE_MIN_BALANCE = 0.01 * 1_000_000_000.0   # pump-era supply is 1e9 flat
HISTORY_FILE = "holder-flow.jsonl"
HISTORY_MIN_GAP_S = 600     # unchanged state re-logs at most 1/10min/mint


def whales_in(snapshot: dict) -> int:
    """Seats in the top-N table above the whale bar."""
    return sum(1 for v in (snapshot or {}).values()
               if float(v or 0) >= WHALE_MIN_BALANCE)

STATES = ("accumulating", "holding", "distributing",
          "shell-exit", "shell-exit-selling")
ALERT_STATES = ("distributing", "shell-exit", "shell-exit-selling")
VETO_STATES = ("distributing", "shell-exit", "shell-exit-selling")


def _agg(snap: dict) -> float:
    """Aggregate balance across a holder snapshot (address -> balance)."""
    return sum(float(v or 0) for v in snap.values())


def classify(prev: dict | None, cur: dict,
             prev_state: str = "holding") -> tuple[str, dict]:
    """One diff -> (state, detail). prev/cur are {address: balance} for the
    top-N holders (the caller decides N and excludes the pool vault). detail
    carries the shell-exit actors when found. Unknown/empty -> 'holding'
    (never invent a signal from missing data)."""
    if not cur or prev is None or not prev:
        return "holding", {}

    # --- shell-exit: a holder sheds a chunk, a newcomer holds ≈ that chunk ---
    prev_total = _agg(prev)
    if prev_total > 0:
        for addr, pbal in prev.items():
            pbal = float(pbal or 0)
            if pbal <= 0:
                continue
            cbal = float(cur.get(addr, 0) or 0)
            dropped = pbal - cbal
            if dropped <= 0 or dropped < SHELL_DROP * pbal:
                continue
            # a previously-unseen address now holding ≈ the dropped amount
            for naddr, nbal in cur.items():
                if naddr in prev:
                    continue
                nbal = float(nbal or 0)
                if nbal <= 0:
                    continue
                if abs(nbal - dropped) <= SHELL_MATCH * dropped:
                    return "shell-exit", {"from": addr, "to": naddr,
                                          "amount": round(dropped, 4)}

    # --- shell-exit-selling: last diff flagged a shell move; the fresh
    # wallet is now bleeding -> the exit is executing ---
    if prev_state in ("shell-exit", "shell-exit-selling"):
        # aggregate still falling confirms the sell-through
        if _agg(cur) < prev_total * (1 - EPSILON):
            return "shell-exit-selling", {}

    # --- ordinary accumulate / hold / distribute on the aggregate ---
    if prev_total <= 0:
        return "holding", {}
    delta = (_agg(cur) - prev_total) / prev_total
    if delta > ACCUM_RISE:
        return "accumulating", {}
    if delta < -DISTRIB_FALL:
        return "distributing", {}
    return "holding", {}


class InsiderFlow:
    """Per-mint holder-flow state machine with light persistence."""

    def __init__(self, path: str | None = None):
        self.path = path
        # mint -> {"snaps": [ {addr:bal}, ... ], "state": str,
        #          "detail": dict, "t": last_update_epoch, "symbol": str,
        #          "whales": int}
        self.mints: dict[str, dict] = {}
        # durable observation history — the record the July "self-healed"
        # tracker never kept (the study's blocker). Lives beside the state
        # file; rolled to holder-flow-YYYYMM.jsonl.gz on month change.
        self.history_path = (os.path.join(os.path.dirname(path), HISTORY_FILE)
                             if path else None)
        self._hist_last: dict[str, tuple[float, str, int]] = {}
        self._hist_month: str | None = None
        self._load()

    # -- persistence -------------------------------------------------------
    def _load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self.mints = data.get("mints", {}) or {}
        except (OSError, ValueError):
            self.mints = {}
        self._prune()

    def save(self):
        if not self.path:
            return
        self._prune()
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"mints": self.mints}, fh)
            os.replace(tmp, self.path)
        except OSError:
            pass                    # persistence never blocks the daemon

    def _prune(self, now: float | None = None):
        now = now if now is not None else time.time()
        for m in [m for m, r in self.mints.items()
                  if now - float(r.get("t", 0)) > PRUNE_S]:
            del self.mints[m]

    # -- ingestion ---------------------------------------------------------
    def update(self, mint: str, snapshot: dict, symbol: str = "",
               now: float | None = None, held: bool = False
               ) -> tuple[str, dict]:
        """Feed a fresh top-N holder snapshot ({address: balance}). Returns
        (new_state, detail). A None/empty snapshot is ignored (keeps prior
        state) — a failed read is no evidence, never a state change."""
        now = now if now is not None else time.time()
        if not snapshot:
            rec = self.mints.get(mint)
            return (rec.get("state", "holding") if rec else "holding",
                    rec.get("detail", {}) if rec else {})
        rec = self.mints.get(mint)
        if rec is None:
            rec = {"snaps": [], "state": "holding", "detail": {},
                   "t": now, "symbol": symbol}
            self.mints[mint] = rec
        prev = rec["snaps"][-1] if rec["snaps"] else None
        state, detail = classify(prev, snapshot, rec.get("state", "holding"))
        rec["snaps"].append(snapshot)
        if len(rec["snaps"]) > HISTORY:
            rec["snaps"] = rec["snaps"][-HISTORY:]
        rec["state"], rec["detail"] = state, detail
        rec["t"] = now
        rec["whales"] = whales_in(snapshot)
        if symbol:
            rec["symbol"] = symbol
        self._record_history(mint, state, rec["whales"], symbol, held, now)
        return state, detail

    def whale_flow(self, mint: str) -> dict | None:
        """{"whales_in": N, "net": state} for a mint we have observed —
        None (no stamp) for a mint the tracker has never seen."""
        rec = self.mints.get(mint)
        if rec is None or "whales" not in rec:
            return None
        return {"whales_in": rec["whales"],
                "net": rec.get("state", "holding")}

    def _record_history(self, mint: str, state: str, whales: int,
                        symbol: str, held: bool, now: float):
        """Durable observation log: every state/whale change lands, an
        unchanged reading at most once per HISTORY_MIN_GAP_S per mint.
        Never raises — history never blocks the warden's safety pass."""
        if not self.history_path:
            return
        last = self._hist_last.get(mint)
        if last and last[1] == state and last[2] == whales \
                and now - last[0] < HISTORY_MIN_GAP_S:
            return
        self._hist_last[mint] = (now, state, whales)
        try:
            self._roll_history(now)
            with open(self.history_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t": round(now, 1), "mint": mint,
                                     "symbol": symbol, "state": state,
                                     "whales": whales,
                                     "held": bool(held)}) + "\n")
        except OSError:
            pass

    def _roll_history(self, now: float):
        """Month boundary: gzip the finished month next to the live file."""
        month = time.strftime("%Y%m", time.gmtime(now))
        if self._hist_month is None:
            # adopt the month of the existing file's last write, if any
            try:
                self._hist_month = time.strftime(
                    "%Y%m", time.gmtime(os.path.getmtime(self.history_path)))
            except OSError:
                self._hist_month = month
        if month == self._hist_month:
            return
        prev = self._hist_month
        self._hist_month = month
        if not os.path.exists(self.history_path):
            return
        rolled = self.history_path.replace(
            ".jsonl", f"-{prev}.jsonl.gz")
        with open(self.history_path, "rb") as src, \
                gzip.open(rolled, "ab") as dst:
            dst.write(src.read())
        os.truncate(self.history_path, 0)

    def transitioned_to_alert(self, mint: str, prev_state: str,
                              new_state: str) -> bool:
        """True when a mint just crossed INTO an alert-worthy state from a
        benign one — so the daemon alerts on the edge, not every pass."""
        return (new_state in ALERT_STATES and prev_state not in ALERT_STATES)

    def state(self, mint: str) -> str:
        rec = self.mints.get(mint)
        return rec.get("state", "holding") if rec else "holding"

    def detail(self, mint: str) -> dict:
        rec = self.mints.get(mint)
        return rec.get("detail", {}) if rec else {}
