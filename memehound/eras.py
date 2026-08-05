"""Pricing-era split for every P&L display (ui / pulse / brief).

The 2026-08-05 honest-pricing cut (commit d99b6fb): entries now book the
routed Jupiter price they always fetched, exits refresh at close time, and
every ledger row written since carries `"pricing_era": 2`. Rows WITHOUT the
stamp predate the cut — their entries were booked at stale aggregator feed
prints that ran 7-13% rich on fresh thin coins, so their P&L is inflated
(research/audit-2026-08-03/pricing-truth-verification.md). History is never
rewritten; it is labeled by the stamp's absence.

Doctrine for the surfaces (owner's final ruling): screens show ONE pnl
number — the era-2 running total — and the pre-cut total is never hidden,
only demoted to page 6's single `prior book` line. This module is the one
place that reads the split, so the surfaces can't drift apart.

Reads the same ledger generations as trader._ledger_paths (live file +
numeric-suffix rotations only — the data/ directory holds .bak trap files
that must never be summed, 2026-07-28 lesson). Per-file (mtime, size)
cache: dashboards call this every frame.
"""
from __future__ import annotations

import json
import os

HONEST_ERA = 2
# first pricing_era:2 row landed 2026-08-05 01:39 UTC. Owner display ruling
# (final, 2026-08-05): "a terminal, not a timeline" — screens show ONE pnl
# number, the era-2 running total, labeled simply `pnl`. The pre-cut total
# surfaces in exactly ONE place (page-6 `prior book` line, no date, no
# explanation). No since/before date-split phrasing anywhere on screen;
# the story lives in CHANGELOG/research.
PNL_LABEL = "pnl"
PRIOR_LABEL = "prior book"

_LEDGER = "ledger.jsonl"

# path -> (stat key, honest_usd, honest_n, pre_usd, pre_n)
_CACHE: dict[str, tuple] = {}


def ledger_paths(data_dir: str) -> list[str]:
    """Live ledger + rotated generations (numeric suffixes ONLY — mirrors
    trader._ledger_paths; order irrelevant here, sums only)."""
    out = [os.path.join(data_dir, _LEDGER)]
    prefix = _LEDGER + "."
    try:
        for name in os.listdir(data_dir):
            if name.startswith(prefix) and name[len(prefix):].isdigit():
                out.append(os.path.join(data_dir, name))
    except OSError:
        pass
    return out


def _file_split(path: str) -> tuple[float, int, float, int]:
    honest_usd = pre_usd = 0.0
    honest_n = pre_n = 0
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if '"close"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(row, dict) or row.get("kind") != "close":
                    continue
                try:
                    pnl = float(row.get("pnl_usd"))
                except (TypeError, ValueError):
                    continue
                try:
                    era = int(row.get("pricing_era") or 0)
                except (TypeError, ValueError):
                    era = 0
                if era >= HONEST_ERA:
                    honest_usd += pnl
                    honest_n += 1
                else:
                    pre_usd += pnl
                    pre_n += 1
    except OSError:
        pass
    return honest_usd, honest_n, pre_usd, pre_n


def realized_split(data_dir: str) -> dict | None:
    """{'honest_usd', 'honest_closes', 'pre_usd', 'pre_closes'} across all
    ledger generations, or None when no ledger exists at all (fresh box /
    unit tests hand a bare trader) — callers fall back to their old
    single-number display then."""
    if not data_dir:
        return None
    found = False
    honest_usd = pre_usd = 0.0
    honest_n = pre_n = 0
    for path in ledger_paths(data_dir):
        try:
            stt = os.stat(path)
        except OSError:
            continue
        found = True
        key = (stt.st_mtime, stt.st_size)
        hit = _CACHE.get(path)
        if hit is None or hit[0] != key:
            hit = (key, *_file_split(path))
            _CACHE[path] = hit
        honest_usd += hit[1]
        honest_n += hit[2]
        pre_usd += hit[3]
        pre_n += hit[4]
    if not found:
        return None
    return {"honest_usd": round(honest_usd, 2), "honest_closes": honest_n,
            "pre_usd": round(pre_usd, 2), "pre_closes": pre_n}
