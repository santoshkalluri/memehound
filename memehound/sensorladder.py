"""Overflow ladder: sensor-tier getTransaction reads on idle free keys.

STANDBY since 2026-07-31: the sensor cap revert (6k -> 100k on the paid
key) means overflow normally never reaches this ladder — it activates
again only if sensor demand outruns tracker.sensor_tx_per_day.

The watch-only tier (priority >= 50) demands ~70-110k tx fetches/day but
the paid key's ration (tracker.sensor_tx_per_day) serves 6k — after
~15:00 the feed starved (5,000/hr -> ~400/hr measured 2026-07-29:
74,974 sensor-cap drops by 17:40 UTC). Instead of spending more on the
paid key or dropping, overflow rides the measured-idle free fleet:

    rung order = tracker.sensor_ladder (yaml), alchemy idles first,
    then qn, then the san Helius free key's leftover headroom.

Doctrine (2026-07-07 burn incident): no unmetered spender. Every rung
carries its own restart-proof day governor with the shared hourly
pro-rata ration shape. A rung that answers errors (quota-dead key: qn's
-32003 never trips the Rpc 429 breaker) is benched after 3 consecutive
misses so a dead key cannot black-hole the overflow. Rungs never cascade
to the public node (fallback_url="") — when the whole ladder is spent
the caller falls back to today's drop-with-counter behavior.

Roster/copy tiers (priority < 50) never touch this ladder: their reads
keep absolute priority on the main paid path.
"""
from __future__ import annotations

import json
import os
import time

from .rpc import Rpc

MISS_MAX = 3          # consecutive fetch misses before the rung is benched
MISS_BENCH_S = 600    # bench length — one failed probe per 10 min, not 60k


class LadderRung:
    def __init__(self, name: str, url: str, tx_per_day: int,
                 data_dir: str, say=None):
        self.name = name
        self.per_day = int(tx_per_day or 0)
        # fallback_url="": a capped rung must not silently hammer the
        # starved public node — the router owns failover, not the Rpc
        self.rpc = Rpc(url, fallback_url="", say=say)
        self.spent_path = os.path.join(
            data_dir, f"sensor-ladder-{name}-spent.json")
        self._day: int | None = None
        self.count = 0
        self._persisted = 0.0
        self._miss = 0
        self._down_until = 0.0

    # ---- day governor (the sensor-cap ration shape: hourly pro-rata
    # with a one-hour headstart, spend survives restarts, never refunded)

    def allowance(self, now: float) -> float:
        g = time.gmtime(now)
        utc_s = g.tm_hour * 3600 + g.tm_min * 60 + g.tm_sec
        return self.per_day * min(1.0, (utc_s + 3600) / 86400.0)

    def _roll_day(self, now: float):
        day = time.gmtime(now).tm_yday
        if day == self._day:
            return
        self._day = day
        self.count = 0
        try:                        # restart carry: never refund the day
            with open(self.spent_path, encoding="utf-8") as fh:
                row = json.load(fh)
            if int(row.get("day", -1)) == day:
                self.count = int(row.get("calls", 0) or 0)
        except (OSError, ValueError, KeyError):
            pass

    def ready(self, now: float) -> bool:
        if self.per_day <= 0 or now < self._down_until:
            return False
        if self.rpc.unavailable("getTransaction"):
            return False            # 429-breaker tripped on this key
        self._roll_day(now)
        return self.count < self.allowance(now)

    def charge(self, now: float):
        self._roll_day(now)
        self.count += 1
        if now - self._persisted >= 30:
            self._persisted = now
            try:
                tmp = self.spent_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"day": self._day, "calls": self.count}, fh)
                os.replace(tmp, self.spent_path)
            except OSError:
                pass

    def note_result(self, ok: bool):
        """Router feedback: bench a key that eats charges and returns
        nothing (daily-limited providers answer errors the Rpc breaker
        never sees, e.g. QuickNode -32003)."""
        if ok:
            self._miss = 0
            return
        self._miss += 1
        if self._miss >= MISS_MAX:
            self._miss = 0
            self._down_until = time.time() + MISS_BENCH_S


class SensorLadder:
    """First-ready-rung router over tracker.sensor_ladder ([] = off)."""

    def __init__(self, cfg, say=None):
        data_dir = getattr(cfg, "data_dir", "data")
        rows = getattr(getattr(cfg, "tracker", None), "sensor_ladder", None)
        self.rungs: list[LadderRung] = []
        for i, row in enumerate(rows or []):
            if not isinstance(row, dict) or not row.get("rpc_url"):
                continue
            self.rungs.append(LadderRung(
                str(row.get("name") or f"rung{i}"),
                str(row["rpc_url"]),
                int(row.get("tx_per_day", 0) or 0),
                data_dir, say=say))

    @property
    def enabled(self) -> bool:
        return bool(self.rungs)

    def pick(self, now: float | None = None) -> LadderRung | None:
        """Charge and return the first rung with ration left; None when
        the whole ladder is spent/benched (caller drops, legacy path)."""
        now = time.time() if now is None else now
        for rung in self.rungs:
            if rung.ready(now):
                rung.charge(now)
                return rung
        return None
