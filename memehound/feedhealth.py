"""Data-source health from published files — nothing else.

Every feed that matters leaves a heartbeat on disk: the daemon tails
watch.log, the scan rewrites radar.json, the launch lane appends
launches.jsonl, each ear service touches its own state/checkpoint, the
Codex collector grows its JSONL. Freshness of those files IS the
up/down truth, and reading mtimes costs nothing — so the pulse page can
answer "are my data sources running?" without constructing the engine,
opening SQLite, or shelling out to systemctl (pulse doctrine, H3/H4).

Each source carries its own cadence: ok_s is the longest silence that
is still normal for that feed, warn_s the point where silence means
trouble. Cielo alerts are bursty (long quiets are healthy); the scan
loop writing nothing for two minutes is not.
"""
from __future__ import annotations

import json
import os
import time

_FEEDS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "private_feeds") + os.sep

# (label, relative path or absolute, ok_s, warn_s)
# launches.jsonl is written at OUTCOME time (a watched launch resolving),
# so after a restart it is honestly quiet for a full watch window — its
# clock is lax by design; the live launch tape is judged from the 🚀
# lines instead (see _launch_tape_age).
_FILE_SOURCES = (
    ("daemon", "watch.log", 120, 600),
    ("scan", "radar.json", 180, 600),
    ("outcomes", "launches.jsonl", 2700, 7200),
    ("gmgn-x", os.path.join("gmgn_x_bridge", "checkpoint.json"), 120, 600),
    ("gmgn-tg", "gmgn_telegram_adapter.db-wal", 600, 3600),
    # heartbeat = message OR successful 30-min label refresh (a real TG
    # round trip) — alert lulls are organic (2026-07-09: 3h quiet was
    # wallets napping, not an outage) and must not read as down
    ("cielo", "cielo-listener-heartbeat.json", 2700, 2 * 3600),
    ("gmgn-wal", "gmgn-wallet-bridge-state.json", 300, 1800),
    ("collect", _FEEDS + "gmgn_wallet_trades_prod.jsonl", 120, 600),
    # the X collector's own output (the bridge checkpoint above stays
    # fresh even when THIS feed is dead — the bridge scans other sources
    # too). 2026-07-28: a collector crash-looped through 91 restarts with
    # nobody told; this row is the tell. 2026-08-04: repointed from the
    # RETIRED CDP/emulator mirror (gmgn_x_collect_prod.jsonl, dead 3 days
    # while the row read 'down') to the live gmgn-x-direct REST collector.
    # Lax ok_s: rate-limit blocks legitimately quiet it for ~2min.
    ("x-direct", _FEEDS + "gmgn_x_direct_prod.jsonl", 300, 1800),
    ("v2-brdg", os.path.join("v2", "tokenbook.jsonl"), 120, 600),
)

STATES = ("off", "ok", "stale", "down")
LAUNCH_OK_S, LAUNCH_WARN_S = 120, 600
GMGN_OK_S, GMGN_WARN_S = 180, 600
# K7 (2026-09-10): a heartbeat stamped further than this in the FUTURE
# is clock skew, never "fresh" — the same number as pulsecheck.clock_skew_s
# (a future mtime used to clamp to age 0 and read ok).
CLOCK_SKEW_S = 60.0


def _launch_tape_age(data_dir: str, now: float) -> float | None:
    """Age of the last 🚀 line in the watch.log tail (the launch feed's
    true arrival heartbeat). Lines carry local HH:MM:SS only, so the
    DATE is reconstructed (P7, 2026-09-10 — the age used to wrap modulo
    24 h: a 24.1 h-old line read 400 s): the last stamped line was
    written no later than the file's mtime, which anchors its calendar
    day (one day earlier when its clock reading leads the mtime's by
    more than the skew tolerance); walking back, every line whose clock
    reading leads its successor's by more than an hour belongs to the
    previous day. A file whose mtime lies in the future is unknowable
    (None, reported down), never fresh."""
    path = os.path.join(data_dir, "watch.log")
    try:
        stat = os.stat(path)
        size, mtime = stat.st_size, stat.st_mtime
        with open(path, "rb") as fh:
            fh.seek(max(0, size - 64 * 1024))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    if mtime - now > CLOCK_SKEW_S:
        return None
    lt = time.localtime(mtime)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0,
                            0, 0, -1))
    day_offset = 0
    successor: float | None = None          # clock reading of the later line
    for line in reversed(lines):
        if len(line) < 8:
            continue
        try:
            h, m, s = (int(x) for x in line[:8].split(":"))
        except ValueError:
            continue
        if not (0 <= h < 24 and 0 <= m < 60 and 0 <= s < 60):
            continue
        reading = h * 3600 + m * 60 + s
        if successor is None:
            if reading > (mtime - midnight) + CLOCK_SKEW_S:
                day_offset -= 1             # written before the mtime's day
        elif reading > successor + 3600:
            day_offset -= 1                 # a midnight lies between them
        successor = reading
        if "🚀" in line:
            stamp = midnight + day_offset * 86400 + reading
            return max(0.0, now - stamp)
    return None


def age_fmt(s: float | None) -> str:
    if s is None:
        return "—"
    if s < 90:
        return f"{s:.0f}s"
    if s < 5400:
        return f"{s / 60:.0f}m"
    return f"{s / 3600:.1f}h"


def gmgn_direct_row(data_dir: str, *, enabled: bool,
                    now: float | None = None) -> dict:
    """Direct daemon GMGN health, based on its last successful provider call.

    The state verdict keys off last SUCCESS alone — an attempt is not
    health. The row also carries the attempt/success/invalid split
    (category 1C): ``last_attempt_age_s`` / ``last_success_age_s`` /
    ``last_invalid_age_s``, the failure streak, the last outcome,
    ``attempting`` (fresh attempts landing while success stays old — trying
    but failing, never to be read as merely quiet), and ``due_age_s`` (how
    overdue the next ATTEMPT is against the feed's normal cadence; 0 while
    on schedule, None when never attempted).
    """
    if not enabled:
        # a disabled feed carries no health claims at all — the exact
        # three-key shape is pinned (worst_state must read it as harmless)
        return {"name": "gmgn-dir", "age_s": None, "state": "off"}
    now = now or time.time()

    def _age(stamp) -> float | None:
        try:
            stamp = float(stamp or 0.0)
        except (TypeError, ValueError):
            return None
        if stamp - now > CLOCK_SKEW_S:
            return None                # K7: a future stamp is age-unknown
        return max(0.0, now - stamp) if stamp > 0 else None

    age = attempt_age = invalid_age = None
    failures = 0
    last_outcome = ""
    try:
        with open(os.path.join(data_dir, "gmgn-spent.json"),
                  encoding="utf-8") as fh:
            payload = json.load(fh)
        age = _age(payload.get("last_ok"))
        attempt_age = _age(payload.get("last_attempt"))
        invalid_age = _age(payload.get("last_invalid"))
        failures = max(0, int(payload.get("consecutive_failures") or 0))
        last_outcome = str(payload.get("last_outcome") or "")
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        pass
    state = ("down" if age is None or age > GMGN_WARN_S
             else "stale" if age > GMGN_OK_S else "ok")
    attempting = (state != "ok" and attempt_age is not None
                  and attempt_age <= GMGN_OK_S)
    due_age = (None if attempt_age is None
               else max(0.0, attempt_age - GMGN_OK_S))
    return {"name": "gmgn-dir", "age_s": age, "state": state,
            "last_attempt_age_s": attempt_age, "last_success_age_s": age,
            "last_invalid_age_s": invalid_age,
            "consecutive_failures": failures, "last_outcome": last_outcome,
            "attempting": attempting, "due_age_s": due_age}


def source_rows(data_dir: str, now: float | None = None, *,
                gmgn_enabled: bool = True,
                clock_skew_s: float = CLOCK_SKEW_S) -> list[dict]:
    """One row per source: name, age_s (None = missing), state. A file
    whose mtime leads ``now`` by more than ``clock_skew_s`` is reported
    down with ``skew_s`` (K7): its age is unknowable, not zero."""
    now = now or time.time()
    rows = []

    def state_of(age, ok_s, warn_s):
        return ("down" if age is None or age > warn_s
                else "stale" if age > ok_s else "ok")

    age = _launch_tape_age(data_dir, now)
    rows.append({"name": "launch", "age_s": age,
                 "state": state_of(age, LAUNCH_OK_S, LAUNCH_WARN_S)})
    rows.append(gmgn_direct_row(data_dir, enabled=gmgn_enabled, now=now))
    for name, path, ok_s, warn_s in _FILE_SOURCES:
        full = path if os.path.isabs(path) else os.path.join(data_dir, path)
        try:
            mtime = os.stat(full).st_mtime
        except OSError:
            mtime = None
        if mtime is not None and mtime - now > clock_skew_s:
            rows.append({"name": name, "age_s": None, "state": "down",
                         "skew_s": mtime - now})
            continue
        age = None if mtime is None else max(0.0, now - mtime)
        rows.append({"name": name, "age_s": age,
                     "state": state_of(age, ok_s, warn_s)})
    return rows


def worst_state(rows: list[dict]) -> str:
    order = {s: i for i, s in enumerate(STATES)}
    return max((r["state"] for r in rows), key=order.get, default="ok")


def snapshot(data_dir: str, now: float | None = None) -> dict:
    """Machine-readable health, for anything beyond the pulse page."""
    rows = source_rows(data_dir, now)
    return {"t": now or time.time(), "worst": worst_state(rows),
            "sources": rows}


def main() -> int:                     # python -m memehound.feedhealth
    print(json.dumps(snapshot("data"), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
