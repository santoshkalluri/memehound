"""Experiment 3 (record-only, verdict 2026-08-11): AG attention + heat stamps.

The combo study (research/audit-2026-08-03/ag-combo-study.md) found the
week's convergence profit lived where AG had called the coin first —
+$301 with a prior call vs −$267 without, and the split is body-level
(ex-top-3 +$83 vs −$774). Freshness was the lever: entries ≤60 min after
the call made +$335; later entries made nothing. AG-hot hours were the
expensive hours (−$217 top-quartile vs +$578 colder, same win rate).

4.3 days is too short to wire sizing, so this module only RECORDS: every
entry's evidence and every convergence mark gets (was the coin AG-called,
how long ago, how many calls) plus the current AG calls/hour percentile.
If the split holds for a week on fresh stamps, "AG called ≤60 min ago"
graduates to a crowd-in sizing input — never a gate, never a lane.

Design rules:
- stamps must never block, delay or refuse an entry: every public method
  is fail-open and returns in microseconds off an in-RAM index;
- the 486MB alerts file is never scanned per candidate: one bounded seed
  at app startup (marks tail + alerts tail, source_key-deduped so the
  two seeds and the live tail never double-count an edit re-capture),
  then incremental live tailing of only-new bytes;
- unknown never reads as "not called": a dead/absent feed stamps
  called=None, only a flowing feed may say False;
- call unit matches the study: GRADE_TYPES kinds (agbook.classify), so
  the stamped numbers join 1:1 against the study's cohort tables.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .agbook import B58, Tail, classify

# seed depths: marks (finalize-time writes) cover calls up to ~4h ago;
# a ~7h alerts tail overlaps that hole so the recent-call horizon has no
# gap. Beyond the horizon a coin reads "not called recently", which is
# exactly the semantics the ≤60min lever needs.
SEED_ALERT_BYTES = 32 * 1024 * 1024
SEED_MARK_BYTES = 16 * 1024 * 1024
ATTENTION_TTL_S = 48 * 3600     # a 2-day-old call is history, not attention
MAX_MINTS = 50_000
MAX_SEEN = 200_000              # source_key dedupe memory
HEAT_DAYS = 7
MIN_HOURS_FOR_PCTILE = 24       # fewer completed hours -> pctile unknown
DRAIN_MIN_INTERVAL_S = 5.0
KINDS_KEPT = 4                  # per-mint kind sample, bounded


class AgStamps:
    """In-RAM AG call index answering two questions per entry:
    attention(mint) and heat(). Record-only; consumers stamp, never act."""

    def __init__(self, data_dir: str):
        data = Path(data_dir)
        self.alerts_path = data / "ag-alerts.jsonl"
        self.marks_path = data / "ag-marks.jsonl"
        self.started_path = data / "ag-stamps-started.json"
        self.tail = Tail(self.alerts_path)
        self.mints: dict[str, list] = {}    # mint -> [first_t, count, kinds]
        self.seen: dict[str, int] = {}      # source_key insertion-ordered
        self.minutes: dict[int, int] = {}   # minute-epoch -> call count
        self.ok = False                     # any AG data ever absorbed
        self._seeded = False
        self._last_drain = 0.0

    # ------------------------------------------------------------ seeding

    def seed(self) -> None:
        """One bounded read at startup; every failure leaves an empty,
        honest (called=None) index rather than a crashed app."""
        if self._seeded:
            return
        self._seeded = True
        try:
            self._seed_marks()
        except Exception:
            pass
        try:
            self._seed_alerts()
        except Exception:
            pass
        try:
            if self.ok and not self.started_path.exists():
                tmp = self.started_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(
                    {"started_at": time.time(),
                     "experiment": "ag-stamps", "verdict_days": 7}))
                tmp.replace(self.started_path)
        except OSError:
            pass

    def _seed_marks(self) -> None:
        size = os.path.getsize(self.marks_path)
        with open(self.marks_path, "r", encoding="utf-8",
                  errors="replace") as f:
            if size > SEED_MARK_BYTES:
                f.seek(size - SEED_MARK_BYTES)
                f.readline()                       # drop the partial line
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                t0 = r.get("t0")
                mint = r.get("mint") or ""
                if not t0 or not B58.match(mint):
                    continue
                kind = str(r.get("kind") or "").removeprefix("ag:")
                self._absorb(float(t0), mint, kind,
                             r.get("source_key") or "")

    def _seed_alerts(self) -> None:
        size = os.path.getsize(self.alerts_path)
        self.tail.offset = max(0, size - SEED_ALERT_BYTES)
        if self.tail.offset:
            # align to the next full line
            with open(self.alerts_path, "rb") as f:
                f.seek(self.tail.offset)
                self.tail.offset += len(f.readline())
        self.tail.inode = os.stat(self.alerts_path).st_ino
        self._drain(force=True)

    # ------------------------------------------------------------ absorb

    def _absorb(self, t: float, mint: str, kind: str,
                source_key: str) -> None:
        if source_key:
            if source_key in self.seen:
                return                      # edit re-capture, not a new call
            self.seen[source_key] = 1
            if len(self.seen) > MAX_SEEN:
                for k in list(self.seen)[:MAX_SEEN // 10]:
                    del self.seen[k]
        self.ok = True
        rec = self.mints.get(mint)
        if rec is None:
            self.mints[mint] = [t, 1, {kind}]
            if len(self.mints) > MAX_MINTS:
                self._prune(time.time())
        else:
            rec[0] = min(rec[0], t)
            rec[1] += 1
            if len(rec[2]) < KINDS_KEPT:
                rec[2].add(kind)
        minute = int(t // 60) * 60
        self.minutes[minute] = self.minutes.get(minute, 0) + 1
        if len(self.minutes) > HEAT_DAYS * 1440 + 120:
            cutoff = time.time() - HEAT_DAYS * 86400
            self.minutes = {m: c for m, c in self.minutes.items()
                            if m >= cutoff}

    def _prune(self, now: float) -> None:
        cutoff = now - ATTENTION_TTL_S
        self.mints = {m: rec for m, rec in self.mints.items()
                      if rec[0] >= cutoff}
        if len(self.mints) > MAX_MINTS:    # still full of live calls: keep
            newest = sorted(self.mints.items(),   # the freshest
                            key=lambda kv: kv[1][0])[-MAX_MINTS:]
            self.mints = dict(newest)

    def _drain(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_drain < DRAIN_MIN_INTERVAL_S:
            return
        self._last_drain = now
        try:
            for row in self.tail.read():
                kind = classify(row)
                if kind is None:
                    continue
                mint = row.get("mint") or ""
                if not B58.match(mint):
                    continue
                t = float(row.get("t") or now)
                self._absorb(t, mint, kind, row.get("source_key") or "")
        except Exception:
            pass                            # a torn read never costs an entry

    # ------------------------------------------------------------ answers

    def attention(self, mint: str) -> dict:
        """{"called": True/False/None, "first_call_min_ago", "calls",
        "kinds"} — None means the AG feed itself is dark (unknown), False
        means a flowing feed has no call for this mint in the horizon."""
        try:
            self._drain()
            rec = self.mints.get(mint)
            if rec is None:
                return {"called": (False if self.ok else None)}
            now = time.time()
            if now - rec[0] > ATTENTION_TTL_S:
                return {"called": False}
            return {"called": True,
                    "first_call_min_ago": round((now - rec[0]) / 60, 1),
                    "calls": rec[1],
                    "kinds": sorted(rec[2])}
        except Exception:
            return {"called": None}

    def heat(self) -> dict:
        """{"calls_hr": rolling last-60min call count, "pctile": rank vs
        the trailing week's completed hours} — pctile None until at least
        MIN_HOURS_FOR_PCTILE completed hours exist (unknown-never-fake)."""
        try:
            self._drain()
            now = time.time()
            cur = sum(c for m, c in self.minutes.items() if m >= now - 3600)
            hours: dict[int, int] = {}
            this_hour = int(now // 3600)
            for m, c in self.minutes.items():
                h = int(m // 3600)
                if h != this_hour:
                    hours[h] = hours.get(h, 0) + c
            done = sorted(hours.values())
            if len(done) < MIN_HOURS_FOR_PCTILE:
                return {"calls_hr": cur, "pctile": None}
            rank = sum(1 for v in done if v <= cur) / len(done)
            return {"calls_hr": cur, "pctile": round(rank, 2)}
        except Exception:
            return {"calls_hr": None, "pctile": None}
