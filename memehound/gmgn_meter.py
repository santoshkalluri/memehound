"""Per-UTC-day call meter for the GMGN CLI provider.

COUNTING ONLY. Nothing here can refuse, delay, throttle or reorder a GMGN call.
`record()` swallows every exception it can raise, so a full disk, a corrupt
state file or a read-only ``data/`` degrades to "no numbers" — never to
"no call". There is deliberately no budget and no cap in this module.

Why it exists: GMGN was the only provider in the bot with no meter at all —
no ``data/gmgn-*-spent.json`` and zero ``stage='api'`` rows naming it — so
nobody could say how many calls/day it made.

State shape (``data/gmgn-spent.json``), following the house
``data/<name>-spent.json`` convention (``{"day": <utc yday>, "calls": N}``)
extended with the breakdown a flat total cannot give:

    {"day": 214,
     "calls": 412,          # subprocess launches attempted today
     "weight": 690,         # sum of _gmgn_weight(args); routes cost 1-5
     "outcomes": {"ok": 400, "failed": 8, "rate_limited": 2,
                  "timeout": 2, "error": 0},
     "cmds": {"market signal": {"calls": 96, "weight": 288}, ...},
     "skipped_backoff": 17, # suppressed before launch; NOT counted in `calls`
     "updated": "2026-08-02T11:04:19Z"}

Invariant: ``calls == sum(outcomes.values())``. ``skipped_backoff`` and
``skipped_budget`` (a call gmgn_budget's fleet ceiling refused) are kept
outside that sum because a suppressed call is not a call.

``day`` is the UTC day-of-year; every counter resets when it changes, and the
file is re-read on the first record of a new process so a restart mid-day does
not zero the day's total.

Hot-path notes:
  * No locks. The bot's GMGN path is single-threaded asyncio, so increments are
    already serialised; if that ever stops being true the worst case is a
    slightly low count, which is preferable to any lock near ``_gmgn_cli_sem``.
  * Disk writes are throttled to at most one per FLUSH_MIN_INTERVAL_S, never
    one per call (the ``_budgeted_url`` pattern in rpc.py, time-based rather
    than every-200-calls because GMGN's volume is hundreds/day, not tens of
    thousands, and a 200-call stride would leave the file stale for hours).
"""
from __future__ import annotations

import json
import os
import re
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = (os.environ.get("MEMEHOUND_GMGN_METER_PATH")
              or os.path.join(_ROOT, "data", "gmgn-spent.json"))

# cold attack F-2 shape (2026-09-21, item 11): this meter loads the file
# once and then rewrites the WHOLE file from its own snapshot at every
# flush — no lock, no merge (walletminer got its own file for that reason).
# A passive command beside the daemon (`run.py check`) therefore rolled the
# daemon's count back. The App marks the file it must never write here;
# compared by PATH, so a mark left for another file never silences this one.
READ_ONLY_PATH: str | None = None

FLUSH_MIN_INTERVAL_S = 20.0
MAX_CMD_KEYS = 200
OUTCOMES = ("ok", "failed", "rate_limited", "timeout", "error")

# A GMGN subcommand is always lowercase kebab ("token", "traders", "smartmoney",
# "hot-searches", "follow-token-groups"). Anything else is dropped rather than
# written, so a value that could carry a secret can never reach the state file.
_SUBCOMMAND = re.compile(r"^[a-z][a-z0-9-]{0,23}$")

_state: dict | None = None
_last_flush = 0.0
_dirty = False


def command_key(args) -> str:
    """The first two argv tokens, e.g. "token traders" / "market signal".

    Only plain subcommand-looking tokens survive; flags, mints, URLs and
    anything key-shaped are dropped. Never returns attacker- or config-supplied
    text verbatim.
    """
    try:
        toks = [str(a) for a in (args or [])][:2]
    except Exception:
        return "other"
    kept = [t for t in toks if _SUBCOMMAND.match(t)]
    return " ".join(kept) if kept else "other"


def _blank(day: int) -> dict:
    return {"day": day, "calls": 0, "weight": 0,
            "outcomes": {k: 0 for k in OUTCOMES}, "cmds": {},
            "skipped_backoff": 0, "skipped_budget": 0,
            "last_attempt": 0.0, "last_ok": 0.0,
            # attempt/success/invalid separation (category 1C): last_invalid
            # stamps a call that COMPLETED but whose output failed to parse
            # into the expected success shape; such calls count into
            # outcomes["failed"] so `calls == sum(outcomes.values())` and the
            # historical vocabulary both hold.
            "last_invalid": 0.0, "consecutive_failures": 0,
            "last_outcome": ""}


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
        st["weight"] = max(0, int(prev.get("weight") or 0))
        st["skipped_backoff"] = max(0, int(prev.get("skipped_backoff") or 0))
        st["last_attempt"] = max(0.0, float(prev.get("last_attempt") or 0))
        st["last_ok"] = max(0.0, float(prev.get("last_ok") or 0))
        st["last_invalid"] = max(0.0, float(prev.get("last_invalid") or 0))
        st["consecutive_failures"] = max(
            0, int(prev.get("consecutive_failures") or 0))
        last_outcome = str(prev.get("last_outcome") or "")
        st["last_outcome"] = (last_outcome if last_outcome in
                              (*OUTCOMES, "invalid") else "")
        for k, v in (prev.get("outcomes") or {}).items():
            if k in OUTCOMES:
                st["outcomes"][k] = max(0, int(v or 0))
        for k, v in (prev.get("cmds") or {}).items():
            if not isinstance(v, dict) or command_key(str(k).split(" ")) != k:
                continue        # re-validated: never trust the file's keys
            st["cmds"][k] = {"calls": max(0, int(v.get("calls") or 0)),
                             "weight": max(0, int(v.get("weight") or 0))}
        st["skipped_budget"] = max(0, int(prev.get("skipped_budget") or 0))
    except Exception:
        return _blank(day)
    return st


def _write(st: dict) -> None:
    snap = {"day": st["day"], "calls": st["calls"], "weight": st["weight"],
            "outcomes": dict(st["outcomes"]),
            "cmds": {k: dict(v) for k, v in st["cmds"].items()},
            "skipped_backoff": st["skipped_backoff"],
            "skipped_budget": st.get("skipped_budget", 0),
            "last_attempt": st.get("last_attempt", 0.0),
            "last_ok": st.get("last_ok", 0.0),
            "last_invalid": st.get("last_invalid", 0.0),
            "consecutive_failures": st.get("consecutive_failures", 0),
            "last_outcome": st.get("last_outcome", ""),
            "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(snap, fh, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def _maybe_flush(force: bool = False) -> None:
    global _last_flush, _dirty
    if _state is None or not _dirty:
        return
    if READ_ONLY_PATH and READ_ONLY_PATH == STATE_PATH:
        return          # passive process: count in RAM, never write (item 11)
    now = time.monotonic()
    if not force and (now - _last_flush) < FLUSH_MIN_INTERVAL_S:
        return
    # Clear the flags BEFORE writing: a persistently failing write must cost one
    # attempt per interval, not one per call.
    _last_flush = now
    _dirty = False
    _write(_state)


def _record(args, outcome: str, weight, may_flush: bool) -> None:
    global _state, _dirty
    day = time.gmtime().tm_yday
    st = _state
    if st is None or st.get("day") != day:
        st = _state = _load(day)
    if outcome in ("skipped_backoff", "skipped_budget"):
        st[outcome] = st.get(outcome, 0) + 1
    else:
        now = time.time()
        st["last_attempt"] = now
        # "invalid" = the call COMPLETED but its output failed to parse into
        # the expected success shape (exit-0 garbage, error envelope, wrong
        # top-level type). It counts as "failed" so the historical outcome
        # vocabulary and the calls==sum(outcomes) invariant hold, while the
        # separate stamp keeps attempt/success/invalid distinguishable.
        invalid = outcome == "invalid"
        if invalid:
            st["last_invalid"] = now
        st["last_outcome"] = outcome if (invalid or outcome in OUTCOMES) \
            else "failed"
        if outcome not in OUTCOMES:
            outcome = "failed"
        if outcome == "ok":
            st["last_ok"] = now
            st["consecutive_failures"] = 0
        else:
            st["consecutive_failures"] = st.get("consecutive_failures",
                                                0) + 1
        w = max(0, int(weight or 0))
        st["outcomes"][outcome] += 1
        st["calls"] += 1
        st["weight"] += w
        key = command_key(args)
        row = st["cmds"].get(key)
        if row is None:
            if len(st["cmds"]) >= MAX_CMD_KEYS:
                key = "other"
                row = st["cmds"].get(key)
            if row is None:
                row = st["cmds"][key] = {"calls": 0, "weight": 0}
        row["calls"] += 1
        row["weight"] += w
    _dirty = True
    if may_flush:
        _maybe_flush()


def record(args, outcome: str, weight=None, may_flush: bool = True) -> None:
    """Count one GMGN CLI invocation. Never raises, never blocks a call.

    `outcome` is one of OUTCOMES, "invalid" (counted as "failed" but stamped
    separately — completed call, unparseable/unexpected output), or
    "skipped_backoff" for a call the existing backoff suppressed before
    launch. `may_flush=False` keeps the disk write out of a section that
    holds `_gmgn_cli_sem`.
    """
    try:
        _record(args, outcome, weight, may_flush)
    except Exception:
        pass


def snapshot() -> dict:
    """Today's counters, loading from disk if this process has not recorded
    yet. Returns a zeroed day rather than raising."""
    try:
        day = time.gmtime().tm_yday
        st = _state if (_state and _state.get("day") == day) else _load(day)
        return {"day": st["day"], "calls": st["calls"], "weight": st["weight"],
                "outcomes": dict(st["outcomes"]),
                "cmds": {k: dict(v) for k, v in st["cmds"].items()},
                "skipped_backoff": st["skipped_backoff"],
                "skipped_budget": st.get("skipped_budget", 0),
                "last_attempt": st.get("last_attempt", 0.0),
                "last_ok": st.get("last_ok", 0.0),
                "last_invalid": st.get("last_invalid", 0.0),
                "consecutive_failures": st.get("consecutive_failures", 0),
                "last_outcome": st.get("last_outcome", "")}
    except Exception:
        return _blank(time.gmtime().tm_yday)


def flush() -> None:
    """Best-effort immediate persist (shutdown / tests). Never raises."""
    try:
        _maybe_flush(force=True)
    except Exception:
        pass
