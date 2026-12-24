"""The bench: rejected + demoted wallets keep a scheduled re-test.

Demotion used to be a one-way door — a wallet that failed grading or lost
its tier seat was dropped and never looked at again, so the roster could
only LOSE proven wallets to transient bad windows and never win them back
except by cold rediscovery (the one idea worth keeping from the retired
shadow grader: research/wallet-grader-rehabilitation-lane.md). Plan
research/plan-grader-overhaul-2026-08-11.md item 1: one list for every
grading reject and every tier demotion (roster/slow/sensors/watch), each
wallet re-tested every 3-4 days on its OWN jittered clock, nothing ever
deleted.

Rules (owner-locked):
  * cadence 3-4 days, JITTERED per wallet — the jitter is a deterministic
    hash of the address, so a batch of 500 rejects spreads itself across
    the window instead of forming one giant sweep;
  * 10 consecutive failed re-tests -> monthly cadence (still checked,
    never deleted);
  * ANY pass fully re-enters: the row leaves the bench and the strike
    count dies with it — a later demotion starts a fresh count;
  * benched wallets get NO tracking, NO streaming, NO votes (app.py
    excludes them from watch-tier seats; they sit in no tier file).

Persistence: data/bench.json (wallets + recent comebacks for the brief)
and data/bench-spent.json — the sweep's own daily ration counter, which
SURVIVES restarts (house rule, July burn incidents: every new spender
ships a governor, not a meter).

This module is state only — the sweep that spends grading calls lives in
scout.bench_sweep (reval-pool spare keys, never the paid key).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import date

BENCH_FILE = "bench.json"
SPENT_FILE = "bench-spent.json"
CADENCE_LO_D = 3.0             # re-test window: every 3-4 days…
CADENCE_HI_D = 4.0             # …jittered per wallet inside the band
MONTHLY_D = 30.0               # cold-storage cadence after the strike limit
STRIKES_TO_MONTHLY = 10        # consecutive fails before monthly cadence
COMEBACK_KEEP_D = 35.0         # brief shows a week; keep a month of margin
COMEBACK_KEEP_N = 500          # hard row cap on the comeback log

_instances: dict[str, "Bench"] = {}


def for_cfg(cfg) -> "Bench | None":
    """Singleton per data_dir; None when scout.bench_enabled is off — every
    caller degrades to today's drop-and-forget behavior on None."""
    scfg = getattr(cfg, "scout", None)
    if not bool(getattr(scfg, "bench_enabled", False)):
        return None
    data_dir = getattr(cfg, "data_dir", "data")
    if data_dir not in _instances:
        _instances[data_dir] = Bench(data_dir)
    return _instances[data_dir]


def cadence_days(wallet: str) -> float:
    """Deterministic per-wallet cadence in [3, 4) days.

    A hash, not random(): the same wallet always re-tests on the same
    rhythm (no clumping when the file is rewritten), and distinct wallets
    land uniformly across the band — the load-spreading the plan demands
    without any scheduler state."""
    h = int(hashlib.sha256(wallet.encode("utf-8")).hexdigest()[:8], 16)
    return CADENCE_LO_D + (h / 2**32) * (CADENCE_HI_D - CADENCE_LO_D)


class Bench:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, BENCH_FILE)
        self.spent_path = os.path.join(data_dir, SPENT_FILE)
        d = self._read(self.path)
        self.wallets: dict[str, dict] = dict(d.get("wallets") or {})
        self.comebacks: list[dict] = list(d.get("comebacks") or [])
        self._dirty = False

    @staticmethod
    def _read(path: str) -> dict:
        try:
            with open(path, encoding="utf-8") as f:
                out = json.load(f)
            return out if isinstance(out, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, force: bool = False) -> None:
        """Write only when something changed: the mutators run inside hot
        paths (Store.save evictions, per-grade routing) and the file grows
        with every reject ever — batch, don't thrash."""
        if not (self._dirty or force):
            return
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps({"wallets": self.wallets,
                                "comebacks": self.comebacks},
                               separators=(",", ":")))
        os.replace(tmp, self.path)
        self._dirty = False

    # ------------------------------------------------------------ members

    def __contains__(self, wallet: str) -> bool:
        return wallet in self.wallets

    def add(self, wallet: str, source: str, veteran: bool = False,
            now: float | None = None, next_due: float | None = None) -> None:
        """A grading reject or a tier demotion joins the bench.

        Idempotent: a wallet already benched keeps its row (since, strikes,
        clock) — repeated demotion signals must not reset a monthly-cadence
        wallet back to the fast lane. The veteran tag only ever ratchets
        on (career memory, plan item 2). `next_due` (Category 3 part 2):
        a governor drop is parked here to be retried NEXT DAY, so an
        explicit clock earlier than the row's pulls the re-test in; it
        never pushes one out."""
        now = time.time() if now is None else now
        row = self.wallets.get(wallet)
        if row is None:
            self.wallets[wallet] = {
                "since": now,
                "fails_in_a_row": 0,
                "last_check": 0.0,
                "cadence": "normal",
                "from": source,
                "veteran": bool(veteran),
                "next_due": (float(next_due) if next_due is not None
                             else now + cadence_days(wallet) * 86400.0),
            }
        else:
            changed = False
            if veteran and not row.get("veteran"):
                row["veteran"] = True
                changed = True
            if (next_due is not None
                    and float(next_due) < float(row.get("next_due") or 0.0)):
                row["next_due"] = float(next_due)
                changed = True
            if not changed:
                return
        self._dirty = True

    def tag_veteran(self, wallet: str) -> None:
        row = self.wallets.get(wallet)
        if row is not None and not row.get("veteran"):
            row["veteran"] = True
            self._dirty = True

    def due(self, now: float | None = None, limit: int = 25) -> list[str]:
        """Wallets whose jittered clock has run out, most overdue first."""
        now = time.time() if now is None else now
        ready = sorted((w for w, r in self.wallets.items()
                        if float(r.get("next_due") or 0.0) <= now),
                       key=lambda w: float(
                           self.wallets[w].get("next_due") or 0.0))
        return ready[: max(0, int(limit))]

    def fail(self, wallet: str, now: float | None = None) -> None:
        """A failed re-test: strike, re-arm the wallet's own clock; the
        10th consecutive strike drops it to monthly cadence. Never deletes."""
        now = time.time() if now is None else now
        row = self.wallets.get(wallet)
        if row is None:
            return
        row["fails_in_a_row"] = int(row.get("fails_in_a_row") or 0) + 1
        row["last_check"] = now
        if row["fails_in_a_row"] >= STRIKES_TO_MONTHLY:
            row["cadence"] = "monthly"
            row["next_due"] = now + MONTHLY_D * 86400.0
        else:
            row["cadence"] = "normal"
            row["next_due"] = now + cadence_days(wallet) * 86400.0
        self._dirty = True

    def promote(self, wallet: str, to: str,
                now: float | None = None) -> bool:
        """Any pass fully re-enters: off the bench, strikes gone with the
        row. `to` names the landing ("roster" for a full pass riding the
        adoption path, "watch" for a near-miss entering the candidate
        pool, "sensor" when a live grade seats it watch-only). No-op for
        wallets that aren't benched — safe to call on every pass."""
        now = time.time() if now is None else now
        row = self.wallets.pop(wallet, None)
        if row is None:
            return False
        self.comebacks.append({"w": wallet, "t": now, "to": to,
                               "vet": bool(row.get("veteran"))})
        cut = now - COMEBACK_KEEP_D * 86400.0
        self.comebacks = [c for c in self.comebacks
                          if float(c.get("t") or 0.0) >= cut
                          ][-COMEBACK_KEEP_N:]
        self._dirty = True
        return True

    # ------------------------------------- daily ration (governor, house rule)

    def _spent(self) -> dict:
        d = self._read(self.spent_path)
        return d if isinstance(d, dict) else {}

    def spent_today(self, now: float | None = None) -> int:
        """Re-tests already spent today — read from disk so the count
        SURVIVES restarts (governor, not meter)."""
        now = time.time() if now is None else now
        d = self._spent()
        if d.get("day") != date.fromtimestamp(now).isoformat():
            return 0
        try:
            return max(0, int(d.get("graded") or 0))
        except (TypeError, ValueError):
            return 0

    def spend(self, n: int = 1, now: float | None = None) -> None:
        now = time.time() if now is None else now
        total = self.spent_today(now) + max(0, int(n))
        tmp = self.spent_path + ".tmp"
        os.makedirs(self.data_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"day": date.fromtimestamp(now).isoformat(),
                       "graded": total}, f)
        os.replace(tmp, self.spent_path)

    def ration_left(self, per_day: int, now: float | None = None) -> int:
        return max(0, int(per_day) - self.spent_today(now))

    # ------------------------------------------------------------ brief

    def stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        week = now - 7 * 86400.0
        return {
            "benched": len(self.wallets),
            "veterans": sum(1 for r in self.wallets.values()
                            if r.get("veteran")),
            "comebacks_7d": sum(1 for c in self.comebacks
                                if float(c.get("t") or 0.0) >= week
                                and c.get("to") in ("roster", "watch")),
            "due_24h": sum(1 for r in self.wallets.values()
                           if float(r.get("next_due") or 0.0) <= now + 86400.0),
        }
