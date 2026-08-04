"""Shared daily GMGN ceiling across every process that calls the CLI.

The bot daemon and the walletminer are separate processes, each with its own
in-process leaky bucket (sources._gmgn_wait_for_budget) and its own meter file
(gmgn_meter, split per process exactly so two writers can't clobber one
JSON). Nothing ever added their spend together, so "polite" was only ever
per-process — GMGN sees the sum.

This module is the adder. It READS the meter files (it owns no counter of its
own — the meters stay the single source of truth) and answers one question
before a call launches: has the fleet already spent today's allowance?

Priority is expressed as two ceilings on the same combined number:

    miner_weight_ceiling  <  day_weight_ceiling
    miner refuses first        bot refuses last, and only into its cache

so mining always starves before a safety lookup does, and the bot itself is
never throttled below the ceiling — pacing stays the leaky bucket's job.

FAIL-OPEN: a missing/corrupt/unreadable meter file counts as zero spend, and
any exception in here answers "not over". The limiter must never be the thing
that blocks a safety lookup. Ceilings of 0 mean OFF (house legacy-default
convention); deployed values live in config.yaml.

Weight, not calls: GMGN's own bucket is weight-based (routes cost 1-5,
sources._gmgn_weight), so a call-count ceiling would under-charge the miner's
weight-5 "token traders" sweeps — the exact caller that must yield first.
"""
from __future__ import annotations

import json
import os
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Every meter file that records GMGN spend. The bot's file and the miner's
# (systemd/memehound-walletminer.service pins MEMEHOUND_GMGN_METER_PATH).
# A process's OWN file is read through gmgn_meter's in-memory state anyway;
# reading it again from disk only ever under-counts by one flush interval.
METER_PATHS: list[str] = [
    os.path.join(_ROOT, "data", "gmgn-spent.json"),
    os.path.join(_ROOT, "data", "gmgn-walletminer-spent.json"),
]

ROLE = "bot"                    # walletminer.wire_sources() sets "miner"
DAY_WEIGHT_CEILING = 0          # 0 = off; config gmgn.day_weight_ceiling
MINER_WEIGHT_CEILING = 0        # 0 = off; config gmgn.miner_weight_ceiling

_READ_TTL_S = 5.0               # stat+parse at most this often per file
_cache: dict[str, tuple[float, float, int]] = {}   # path -> (at, mtime, weight)


def configure(day_ceiling, miner_ceiling, role: str | None = None) -> None:
    """Set ceilings (and optionally the caller's role) from config. 0 = off."""
    global DAY_WEIGHT_CEILING, MINER_WEIGHT_CEILING, ROLE
    try:
        DAY_WEIGHT_CEILING = max(0, int(day_ceiling or 0))
        MINER_WEIGHT_CEILING = max(0, int(miner_ceiling or 0))
    except (TypeError, ValueError):
        DAY_WEIGHT_CEILING = MINER_WEIGHT_CEILING = 0
    if role is not None:
        ROLE = role


def _file_weight(path: str, day: int, now: float) -> int:
    """Today's weight from one meter file; 0 on any problem (fail-open)."""
    at, seen_mtime, weight = _cache.get(path, (0.0, -1.0, 0))
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        return 0
    if now - at < _READ_TTL_S and mtime == seen_mtime:
        return weight
    try:
        with open(path, encoding="utf-8") as fh:
            st = json.load(fh)
        weight = (max(0, int(st.get("weight") or 0))
                  if isinstance(st, dict) and int(st.get("day", -1)) == day
                  else 0)
    except Exception:
        weight = 0
    _cache[path] = (now, mtime, weight)
    return weight


def combined_weight() -> int:
    """Today's GMGN weight summed across every metered process."""
    try:
        day = time.gmtime().tm_yday
        now = time.monotonic()
        return sum(_file_weight(p, day, now) for p in METER_PATHS)
    except Exception:
        return 0


def should_refuse() -> bool:
    """True when this process's ceiling says: do not launch this call.

    Miner refuses at the (lower) miner ceiling; the bot refuses only at the
    day ceiling — at which point safety lookups degrade to gmgn_cache rather
    than hammering a provider that is already at the polite limit.
    """
    try:
        ceiling = (MINER_WEIGHT_CEILING if ROLE == "miner"
                   else DAY_WEIGHT_CEILING)
        if ceiling <= 0:
            return False
        return combined_weight() >= ceiling
    except Exception:
        return False
