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

State shape (``data/jupiter-spent-v2.json``), following the house
``data/<name>-spent.json`` convention (``{"day": <utc yday>, ...}``):

    {"day": 216,
     "calls": 4210,                       # HTTP requests attempted today
     "outcomes": {"ok": 4180, "failed": 30, "error": 0},
     "purposes": {"price": {"calls": 3800, "ok": 3790, "failed": 10, ...},
                  "quote": {"calls": 410, "ok": 390, "failed": 20, ...},
                  "swap":  {"calls": 0,   "ok": 0,   "failed": 0, ...}},
     "updated": "2026-08-04T07:12:44Z"}

Invariant: ``calls == sum(outcomes.values())``. A "call" is one
``HTTP.get_json``/``post_json`` invocation at our layer; the transport's
internal retries are not multiplied in (same layer the GMGN meter counts at).
"failed" means the transport gave up (returned None) after its own retries;
"error" means it did NOT give up — a response arrived and carried a failure
inside it. Anything that answers 200-with-an-error must use "error", or the
failure is invisible in exactly the way the swap builder's was.

``day`` is the UTC day-of-year; every counter resets when it changes, and the
file is re-read on the first record of a new process so a restart mid-day
does not zero the day's total.

Hot-path notes (same doctrine as gmgn_meter):
  * Each process keeps only its unflushed delta. Flushes briefly lock a stable
    sidecar, reload the shared total, add that delta once and atomically replace
    the JSON. Routine hot-path flushes never wait for that lock; a busy lock
    leaves the delta pending for the next interval. Long-lived processes
    therefore cannot replace one another's totals with stale private snapshots.
  * Disk writes are throttled to at most one per FLUSH_MIN_INTERVAL_S, never
    one per call.
"""
from __future__ import annotations

import fcntl
import json
import os
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# v2 is deliberately a new file. Pre-v2 processes replace the whole legacy
# file without taking our lock, so no locking change inside this module can
# make a rolling old/new deployment safe. A versioned path isolates the new
# merge protocol even if one forgotten old process keeps running.
DEFAULT_STATE_PATH = os.path.join(_ROOT, "data", "jupiter-spent-v2.json")
STATE_PATH = (os.environ.get("MEMEHOUND_JUPITER_METER_PATH")
              or DEFAULT_STATE_PATH)
# cold attack F3.1(d) (2026-09-21, round 4): the path above is repo-root
# relative and ignored cfg.data_dir, so a process pointed at another data
# dir still merged its deltas into the daemon's meter. App.configure()
# puts the file under the configured data dir; READ_ONLY keeps a passive
# process's delta in RAM (snapshot() still shows disk + delta).
READ_ONLY = False


def configure(data_dir: str, read_only: bool = False) -> str:
    """Point the meter at ``<data_dir>/jupiter-spent-v2.json`` (the
    MEMEHOUND_JUPITER_METER_PATH override still wins) and set whether
    this process may flush. Returns the path in force."""
    global STATE_PATH, READ_ONLY
    if not os.environ.get("MEMEHOUND_JUPITER_METER_PATH"):
        STATE_PATH = os.path.join(str(data_dir), "jupiter-spent-v2.json")
    READ_ONLY = bool(read_only)
    return STATE_PATH

FLUSH_MIN_INTERVAL_S = 20.0
# "error" (2026-08-11): the server answered, and the answer was a failure.
# Jupiter reports a failed swap build in the BODY of an HTTP 200, so with a
# two-word vocabulary ("ok", "failed") the meter was structurally incapable
# of showing it: 30 consecutive broken fee simulations all counted as "ok"
# and `swap: {"failed": 0, "ok": 8}` was the only thing anyone could see.
OUTCOMES = ("ok", "failed", "error")
PURPOSES = ("price", "quote", "swap", "other")

_state: dict | None = None
_last_flush = 0.0
_dirty = False
_owner_pid = os.getpid()


def _ensure_owner() -> None:
    """A forked child must never flush a delta inherited from its parent."""
    global _state, _last_flush, _dirty, _owner_pid
    pid = os.getpid()
    if pid != _owner_pid:
        _owner_pid = pid
        _state = None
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
    try:
        if not isinstance(prev, dict) or int(prev.get("day", -1)) != day:
            return st      # different UTC day (or junk) -> roll over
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


def _merge(base: dict, delta: dict) -> dict:
    """Add one process's unflushed delta to a persisted daily total."""
    day = int(delta["day"])
    out = _blank(day)
    if isinstance(base, dict) and int(base.get("day", -1)) == day:
        out["calls"] = int(base.get("calls") or 0)
        for k in OUTCOMES:
            out["outcomes"][k] = int((base.get("outcomes") or {}).get(k) or 0)
        for p in PURPOSES:
            row = (base.get("purposes") or {}).get(p) or {}
            out["purposes"][p]["calls"] = int(row.get("calls") or 0)
            for k in OUTCOMES:
                out["purposes"][p][k] = int(row.get(k) or 0)
    out["calls"] += int(delta.get("calls") or 0)
    for k in OUTCOMES:
        out["outcomes"][k] += int((delta.get("outcomes") or {}).get(k) or 0)
    for p in PURPOSES:
        row = (delta.get("purposes") or {}).get(p) or {}
        out["purposes"][p]["calls"] += int(row.get("calls") or 0)
        for k in OUTCOMES:
            out["purposes"][p][k] += int(row.get(k) or 0)
    return out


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
    global _state, _last_flush, _dirty
    _ensure_owner()
    if _state is None or not _dirty or READ_ONLY:
        return
    now = time.monotonic()
    if not force and (now - _last_flush) < FLUSH_MIN_INTERVAL_S:
        return
    # Advance the attempt clock before I/O: a persistently failing disk costs
    # one attempt per interval, while the pending delta remains retryable.
    _last_flush = now
    pending = _state
    lock_path = STATE_PATH + ".lock"
    with open(lock_path, "a+b") as lock:
        operation = fcntl.LOCK_EX if force else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock.fileno(), operation)
        today = time.gmtime().tm_yday
        if int(pending["day"]) != today:
            # The one-file format intentionally exposes only the current UTC
            # day. A delayed old-day flush must never roll that file backward.
            _state = _blank(today)
            _dirty = False
            return
        merged = _merge(_load(int(pending["day"])), pending)
        _write(merged)
    _state = _blank(int(pending["day"]))
    _dirty = False


def _record(purpose, outcome: str) -> None:
    global _state, _dirty
    _ensure_owner()
    day = time.gmtime().tm_yday
    st = _state
    if st is None or st.get("day") != day:
        # Local memory is an unflushed delta, never a private copy of the
        # shared total. The latter is what caused multi-process lost updates.
        st = _state = _blank(day)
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
    counts under "other". `outcome` is "ok", "failed" (transport returned
    None after its own retries) or "error" (a response arrived carrying a
    body-level failure). An unrecognised outcome counts as "failed" — it is
    never silently dropped.
    """
    try:
        _record(purpose, outcome)
    except Exception:
        pass


def snapshot() -> dict:
    """Today's counters, loading from disk if this process has not recorded
    yet. Returns a zeroed day rather than raising."""
    try:
        _ensure_owner()
        day = time.gmtime().tm_yday
        pending = (_state if (_state and _state.get("day") == day)
                   else _blank(day))
        st = _merge(_load(day), pending)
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
