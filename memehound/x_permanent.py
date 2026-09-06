"""Permanent CA-tweet store — the CATE-gap fix (retention package, 2026-08-04).

Every CA-bearing tweet row that enters the events db also lands here,
compressed, forever. The raw feed keeps only 7 days and the events db caps
the gmgn_x stage at ~3 days of rows (each archived-then-pruned on its own
clock) — so "was the noise early?" died at day 8 for any coin older than a
week (the CATE case, research/audit-2026-08-03/retention-inventory.md #1).
This store is the analysis-grade record that never expires, at the measured
~14%-of-volume CA rate ≈ 0.5–0.8 GB/month.

Mechanics: monthly files data/x-permanent/YYYYMM.jsonl.gz, one gzip member
appended per batch (concatenated members are a single valid gzip stream, so
plain `gzip.open(path).read()` gets everything back). Rows keep only the
analysis fields. All chains are kept with their `token_chain` tag — storage
never filters; analysis joins by CA (the EVM ticker-twin lesson).

Fail-open everywhere: a store failure must never block the live bridge path.
"""
from __future__ import annotations

import gzip
import json
import os
import time
from typing import Any, Mapping

# what analysis actually joins/reads: time, CA, chain, author, text, timing
FIELDS = (
    "t", "mint", "token_chain", "symbol", "tw_type",
    "screen_name", "source_screen_name",
    "content_text", "source_content_text",
    "tweet_id", "x_created_at_ms", "gmgn_tw_timestamp_ms",
    "token_market_cap", "mode",
    "enrich_src",   # 2026-09-05: where chain/CA/mcap came from
                    # (dex | prefix | none); absent on pre-enrichment rows
)


def _slim(row: Mapping[str, Any]) -> dict[str, Any]:
    return {k: row[k] for k in FIELDS if row.get(k) not in (None, "")}


class XPermanentStore:
    """Append-only monthly gzip store of CA-bearing tweet rows."""

    def __init__(self, root: str):
        self.root = root
        self.appended = 0
        self.errors = 0

    def _path(self, t: float) -> str:
        return os.path.join(
            self.root, time.strftime("%Y%m", time.gmtime(t)) + ".jsonl.gz")

    def append(self, rows: list[Mapping[str, Any]]) -> int:
        """Persist the CA-bearing rows of a batch. Never raises."""
        kept = [_slim(r) for r in rows if r.get("mint")]
        if not kept:
            return 0
        # group by month so a batch straddling a month edge lands correctly
        by_path: dict[str, list[dict]] = {}
        for r in kept:
            by_path.setdefault(self._path(float(r.get("t") or 0.0)), []).append(r)
        written = 0
        for path, chunk in by_path.items():
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                payload = "".join(
                    json.dumps(r, separators=(",", ":"), default=str) + "\n"
                    for r in chunk)
                with gzip.open(path, "ab") as f:
                    f.write(payload.encode("utf-8"))
                written += len(chunk)
            except (OSError, ValueError, TypeError):
                self.errors += 1
        self.appended += written
        return written
