"""Per-UTC-day call meter for Jupiter (prices, quotes, swaps).

COUNTING ONLY. Nothing here can refuse, delay, throttle or reorder a Jupiter
call. ``record()`` swallows every exception it can raise, so a full disk, a
corrupt state file or a read-only ``data/`` degrades to "no numbers" — never
to "no call". There is deliberately no budget and no cap in this module.

Why it exists: Jupiter is the price feed that marks every position, the
canonical SOL price, the route-stop's per-position re-quote (whole stack,
every 60s — grows linearly with open positions) and the live swap path, yet
it was the only vital provider with no ``data/*-spent.json`` at all. Nobody
could say how many calls/day it took, or notice the route-stop load creeping
up as the book widened.

State shape (``data/jupiter-spent.json``), following the house
``data/<name>-spent.json`` convention (``{"day": <utc yday>, ...}``):

    {"day": 216,
     "calls": 4210,                       # HTTP requests attempted today
     "outcomes": {"ok": 4180, "failed": 30},
     "purposes": {"price": {"calls": 3800, "ok": 3790, "failed": 10},
                  "quote": {"calls": 410, "ok": 390, "failed": 20},
                  "swap":  {"calls": 0,   "ok": 0,   "failed": 0}},
     "updated": "2026-08-04T07:12:44Z"}

Invariant: ``calls == sum(outcomes.values())``. A "call" is one
``HTTP.get_json``/``post_json`` invocation at our layer; the transport's
internal retries are not multiplied in (same layer the GMGN meter counts at).
"failed" means the transport gave up (returned None) after its own retries.

``day`` is the UTC day-of-year; every counter resets when it changes, and the
file is re-read on the first record of a new process so a restart mid-day
does not zero the day's total.

Hot-path notes (same doctrine as gmgn_meter):
  * No locks — the call sites are single-threaded asyncio; worst case of that
    ever changing is a slightly low count, preferable to a lock on the price
    path that marks positions.
  * Disk writes are throttled to at most one per FLUSH_MIN_INTERVAL_S, never
    one per call.
"""
from __future__ import annotations

import json
import os
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = (os.environ.get("MEMEHOUND_JUPITER_METER_PATH")
              or os.path.join(_ROOT, "data", "jupiter-spent.json"))

FLUSH_MIN_INTERVAL_S = 20.0
OUTCOMES = ("ok", "failed")
PURPOSES = ("price", "quote", "swap", "other")

_state: dict | None = None
_last_flush = 0.0
_dirty = False


def _purpose_key(purpose) -> str:
    """A fixed vocabulary: anything unrecognised lands in "other" rather than
    growing the file or writing caller-supplied text verbatim."""
    return purpose if purpose in PURPOSES else "other"


def _blank(day: int) -> dict:
    return {"day": day, "calls": 0,
            "outcomes": {k: 0 for k in OUTCOMES},
            "purposes": {p: {"calls": 0, **{k: 0 for k in OUTCOMES}}
                         for p in PURPOSES}}


def _load(day: int) -> dict:
    """Today's totals from disk (restart-survivor), or a fresh zeroed day."""
    st = _blank(day)
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            prev = json.load(fh)
    except Exception:
        return st
    if not isinstance(prev, dict) or int(prev.get("day", -1)) != day:
        return st          # different UTC day (or junk) -> roll over
    try:
        st["calls"] = max(0, int(prev.get("calls") or 0))
        for k, v in (prev.get("outcomes") or {}).items():
            if k in OUTCOMES:
                st["outcomes"][k] = max(0, int(v or 0))
        for p, row in (prev.get("purposes") or {}).items():
            if p not in PURPOSES or not isinstance(row, dict):
                continue        # re-validated: never trust the file's keys
            st["purposes"][p]["calls"] = max(0, int(row.get("calls") or 0))
            for k in OUTCOMES:
                st["purposes"][p][k] = max(0, int(row.get(k) or 0))
    except Exception:
        return _blank(day)
    return st


def _write(st: dict) -> None:
    snap = {"day": st["day"], "calls": st["calls"],
            "outcomes": dict(st["outcomes"]),
            "purposes": {p: dict(v) for p, v in st["purposes"].items()},
            "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def _maybe_flush(force: bool = False) -> None:
    global _last_flush, _dirty
    if _state is None or not _dirty:
        return
    now = time.monotonic()
    if not force and (now - _last_flush) < FLUSH_MIN_INTERVAL_S:
        return
    # Clear the flags BEFORE writing: a persistently failing write must cost
    # one attempt per interval, not one per call.
    _last_flush = now
    _dirty = False
    _write(_state)


def _record(purpose, outcome: str) -> None:
    global _state, _dirty
    day = time.gmtime().tm_yday
    st = _state
    if st is None or st.get("day") != day:
        st = _state = _load(day)
    if outcome not in OUTCOMES:
        outcome = "failed"
    p = _purpose_key(purpose)
    st["calls"] += 1
    st["outcomes"][outcome] += 1
    row = st["purposes"][p]
    row["calls"] += 1
    row[outcome] += 1
    _dirty = True
    _maybe_flush()


def record(purpose, outcome: str = "ok") -> None:
    """Count one Jupiter HTTP call. Never raises, never blocks a call.

    `purpose` is one of PURPOSES ("price" / "quote" / "swap"); anything else
    counts under "other". `outcome` is "ok" or "failed" (transport returned
    None after its own retries).
    """
    try:
        _record(purpose, outcome)
    except Exception:
        pass


def snapshot() -> dict:
    """Today's counters, loading from disk if this process has not recorded
    yet. Returns a zeroed day rather than raising."""
    try:
        day = time.gmtime().tm_yday
        st = _state if (_state and _state.get("day") == day) else _load(day)
        return {"day": st["day"], "calls": st["calls"],
                "outcomes": dict(st["outcomes"]),
                "purposes": {p: dict(v) for p, v in st["purposes"].items()}}
    except Exception:
        return _blank(time.gmtime().tm_yday)


def flush() -> None:
    """Best-effort immediate persist (shutdown / tests). Never raises."""
    try:
        _maybe_flush(force=True)
    except Exception:
        pass
