"""Jito tip-floor poller: landed-tip percentiles for live-fill planning.

Free endpoint (verified https://docs.jito.wtf/lowlatencytxnsend/, see
docs/data-source-research-2026-07-11.md): tip_floor returns the 25/50/75/
95/99th percentiles of recently LANDED bundle tips plus an EMA, in SOL.
We poll every 5 minutes, append one small row to data/jito-tips.jsonl
(rotated at a visible size cap), and keep the latest row in memory for
the diagnostics page — measured tip inputs for the day live fills start
paying real tips. Read-only; nothing trades on it yet.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

TIP_FLOOR_URL = "https://bundles.jito.wtf/api/v1/bundles/tip_floor"
TIPS_FILE = "jito-tips.jsonl"

_PCTS = (("p25", "landed_tips_25th_percentile"),
         ("p50", "landed_tips_50th_percentile"),
         ("p75", "landed_tips_75th_percentile"),
         ("p95", "landed_tips_95th_percentile"),
         ("p99", "landed_tips_99th_percentile"),
         ("ema_p50", "ema_landed_tips_50th_percentile"))


def normalize_tip_floor(res) -> dict | None:
    """One tip_floor payload -> {p25..p99, ema_p50} in SOL, or None."""
    row = res[0] if isinstance(res, list) and res else res
    if not isinstance(row, dict):
        return None
    out = {}
    for key, src in _PCTS:
        try:
            out[key] = float(row[src])
        except (KeyError, TypeError, ValueError):
            pass
    return out or None


class JitoTipFloor:
    name = "jito-tips"

    def __init__(self, data_dir: str, say, poll_s: float = 300.0,
                 file_max_mb: float = 5.0):
        self.path = os.path.join(data_dir, TIPS_FILE)
        self.say = say
        self.poll_s = max(30.0, float(poll_s))
        self.file_max_mb = max(0.5, float(file_max_mb))
        self.latest: dict | None = None
        self.latest_at = 0.0
        self.polls = 0
        self.errors = 0

    def _record(self, tips: dict, now: float | None = None):
        now = time.time() if now is None else now
        self.latest = tips
        self.latest_at = now
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            try:  # rotation is a visible bound, not a silent cap (§11)
                if os.path.getsize(self.path) > self.file_max_mb * 2 ** 20:
                    os.replace(self.path, self.path + ".old")
                    self.say(f"🗜 jito-tips.jsonl rotated at "
                             f"{self.file_max_mb:.0f} MB")
            except OSError:
                pass
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t": round(now, 1), **tips},
                                    separators=(",", ":")) + "\n")
        except OSError:
            pass                       # a disk hiccup never kills the poller

    def stats(self) -> dict:
        return {"source": self.name, "polls": self.polls,
                "errors": self.errors, "latest": self.latest,
                "age_s": (round(time.time() - self.latest_at, 1)
                          if self.latest_at else None)}

    async def run(self, stop: asyncio.Event):
        from .http import HTTP
        self.say(f"💸 jito tip-floor poller on — every {self.poll_s:.0f}s "
                 f"to {self.path}")
        while not stop.is_set():
            try:
                tips = normalize_tip_floor(
                    await HTTP.get_json(TIP_FLOOR_URL, tries=2))
                if tips:
                    self.polls += 1
                    self._record(tips)
                else:
                    self.errors += 1
            except Exception:
                self.errors += 1
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_s)
                return
            except asyncio.TimeoutError:
                pass
