"""Master grading governor: ONE daily call budget over EVERY grading line.

Phase C1 of research/plan-grader-overhaul-2026-08-11.md (§7, owner-set):
the grading consumers — roster revalidation, the bench sweep, watch
re-ranks, the dune/gmgn/import batch grading, the hunt (winner channel)
and the miner drip — share a single HARD budget of 100,000 calls/day.
Before this, each line carried at best its own meter and nothing bounded
the sum (the July burn incidents: every new spender ships a governor,
not a meter — house rule, written in blood).

Shape (the tape/rpc governor pattern):
  * the counter PERSISTS across restarts (data/grading-spent.json) — a
    restart never refunds the day;
  * the allowance accrues hourly pro-rata through the UTC day with a
    one-hour headstart, so bursts shed instead of the tail hours going
    dark (feeds.TapeGovernor / tracker._sensor_allowance ration shape);
  * PRIORITY SHED ORDER (plan §7): when the budget tightens, lines stop
    in reverse priority — miner first, always; roster re-checks last.
    Mechanically each line owns a graduated cutoff FRACTION of the
    accrued allowance: a line may spend only while total spend sits
    under its cutoff, so as spend climbs the low-priority lines go
    quiet one by one and the head of the queue keeps breathing.

Charging is WALK-granular with per-line call estimates taken from the
plan's own budget table (warm cache-served re-checks ≈ 5 calls/wallet,
cold discovery walks ≈ 30 — the same doctrine as revalpool's
CALLS_PER_RECHECK_EST): exact per-call attribution is impossible with
spare-key rungs shared across concurrent lines, and the estimates
reproduce the table's 100k total. Every spend is persisted per line so
the brief/pulse can show where the day went (plan verification #2).

Flag: scout.master_grading_governor (code default False = today's
behavior exactly: no shared cap, each line under its own governor only).
Budget knob: scout.grading_day_call_budget (default 100,000).
"""
from __future__ import annotations

import json
import os
import time

SPENT_FILE = "grading-spent.json"

# priority order, sheds LAST -> FIRST (plan §7: roster re-checks > bench >
# watch re-ranks > dune/gmgn lists > hunt > miner — miner sheds first, always)
PRIORITY = ("roster", "bench", "watch", "lists", "hunt", "miner")

# graduated shed cutoffs: a line spends only while TOTAL day spend sits under
# cutoff x the accrued allowance. Equal 5-point steps off the top; the miner
# gets a deeper step (0.70) because it is the one line the plan sizes at ~70%
# of the whole day — it must go quiet with real headroom left for the rest.
CUTOFF = {"roster": 1.00, "bench": 0.95, "watch": 0.90,
          "lists": 0.85, "hunt": 0.80, "miner": 0.70}

# calls charged per wallet walk, from the plan §7 table: warm lines (cache-
# served re-checks: ~4-8k calls / 1,200-1,600 wallets) ≈ 5; cold discovery
# walks (dune ~8k/260, miner ~65-75k/2,000-2,500) ≈ 30.
EST_CALLS = {"roster": 5, "bench": 5, "watch": 5,
             "lists": 30, "hunt": 30, "miner": 30}

_instances: dict[str, "GradeGovernor"] = {}
# cold attack F3.1 (round 4): a passive App flips this — the day book is
# read from disk once, then kept in RAM: a viewer's grades never spend
# the daemon's ration and its unlocked read-modify-write never lands
READ_ONLY = False


def for_cfg(cfg) -> "GradeGovernor | None":
    """Singleton per data_dir; None while scout.master_grading_governor is
    off — every caller degrades to today's ungoverned behavior on None."""
    scfg = getattr(cfg, "scout", None)
    if not bool(getattr(scfg, "master_grading_governor", False)):
        return None
    data_dir = getattr(cfg, "data_dir", "data")
    if data_dir not in _instances:
        budget = int(getattr(scfg, "grading_day_call_budget", 100_000)
                     or 100_000)
        # C3(a): the hunt's share of the master day shrinks ~50% -> 15%
        # (plan §5); the share cap rides this governor because the governor
        # IS where the day is divided.
        share = float(getattr(scfg, "hunt_day_share", 0.15) or 0.15)
        _instances[data_dir] = GradeGovernor(data_dir, budget,
                                             shares={"hunt": share})
    return _instances[data_dir]


class GradeGovernor:
    def __init__(self, data_dir: str, day_budget: int,
                 shares: dict[str, float] | None = None):
        self.data_dir = data_dir
        self.spent_path = os.path.join(data_dir, SPENT_FILE)
        self.day_budget = int(day_budget)
        # per-line ceilings as a fraction of the DAY budget (on top of the
        # shed cutoffs): {"hunt": 0.15} caps the winner channel at 15% of
        # the day even while the total still has headroom.
        self.shares = dict(shares or {})
        self._ram_book: dict | None = None      # READ_ONLY: the viewer's copy

    # ------------------------------------------------------------ persistence

    @staticmethod
    def _day_key(now: float) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(now))

    def _read(self, now: float) -> dict:
        """Today's book, straight from disk — the counter must survive
        restarts (governor, not meter). Any other day on disk reads as a
        fresh zero book; the day is never refunded by a crash."""
        ram = self._ram_book
        if READ_ONLY and ram is not None and ram.get("day") == self._day_key(now):
            return {"day": ram["day"], "total": ram["total"],
                    "lines": dict(ram["lines"])}
        try:
            with open(self.spent_path, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict) and d.get("day") == self._day_key(now):
                lines = d.get("lines")
                return {"day": d["day"],
                        "total": max(0, int(d.get("total") or 0)),
                        "lines": {str(k): max(0, int(v or 0))
                                  for k, v in (lines or {}).items()}}
        except (OSError, ValueError, TypeError):
            pass
        return {"day": self._day_key(now), "total": 0, "lines": {}}

    def _write(self, book: dict) -> None:
        if READ_ONLY:
            self._ram_book = book
            return
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.spent_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(book, fh)
        os.replace(tmp, self.spent_path)

    # ------------------------------------------------------------ the ration

    def allowed(self, now: float | None = None) -> float:
        """Calls spendable so far today: hourly pro-rata through the UTC day
        with a one-hour headstart (the governors' shared ration shape)."""
        now = time.time() if now is None else now
        g = time.gmtime(now)
        utc_s = g.tm_hour * 3600 + g.tm_min * 60 + g.tm_sec
        return self.day_budget * min(1.0, (utc_s + 3600) / 86400.0)

    def spent_today(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return self._read(now)["total"]

    def line_spent(self, line: str, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return self._read(now)["lines"].get(line, 0)

    def allow(self, line: str, now: float | None = None) -> bool:
        """May `line` start one more wallet walk right now?

        False the moment total spend crosses the line's shed cutoff of the
        accrued allowance (miner quiets first, roster last), or the line's
        own day-share ceiling (the hunt's 15%). Unknown lines shed with the
        lowest priority — a new spender is never accidentally privileged."""
        now = time.time() if now is None else now
        book = self._read(now)
        est = EST_CALLS.get(line, max(EST_CALLS.values()))
        cutoff = CUTOFF.get(line, min(CUTOFF.values()))
        if book["total"] + est > self.allowed(now) * cutoff:
            return False
        share = self.shares.get(line)
        if share is not None and \
                book["lines"].get(line, 0) + est > share * self.day_budget:
            return False
        return True

    def spend(self, line: str, n: int | None = None,
              now: float | None = None) -> None:
        """Charge one walk (or n explicit calls) to `line`; persisted
        immediately, BEFORE the verdict lands (bench doctrine)."""
        now = time.time() if now is None else now
        n = EST_CALLS.get(line, max(EST_CALLS.values())) if n is None \
            else max(0, int(n))
        book = self._read(now)
        book["total"] += n
        book["lines"][line] = book["lines"].get(line, 0) + n
        self._write(book)

    # ------------------------------------------------------------ visibility

    def stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        book = self._read(now)
        return {"day_budget": self.day_budget,
                "allowed": round(self.allowed(now), 1),
                "spent": book["total"],
                "lines": {ln: book["lines"].get(ln, 0) for ln in PRIORITY
                          if book["lines"].get(ln, 0)
                          or ln in ("roster", "miner")},
                "shedding": [ln for ln in PRIORITY
                             if not self.allow(ln, now)]}
