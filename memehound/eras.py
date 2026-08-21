"""Pricing-era split for every P&L display (ui / pulse / brief).

The 2026-08-05 honest-pricing cut (commit d99b6fb) introduced era 2: entries
booked routed Jupiter marks and exits refreshed at close time. Era 3 records
exact-size route quotes at entry and exit. Rows WITHOUT either stamp predate
the cut — their entries were booked at stale aggregator feed prints that ran
7-13% rich on fresh thin coins. History is never rewritten; every total is
selected by its existing stamp.

Doctrine for the surfaces (owner's final ruling): screens show ONE pnl
number — the post-cut running total — and the pre-cut total is never hidden,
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
EXACT_ROUTE_ERA = 3
# first pricing_era:2 row landed 2026-08-05 01:39 UTC. Owner display ruling
# (final, 2026-08-05): "a terminal, not a timeline" — screens show ONE pnl
# number, the post-cut running total, labeled simply `pnl`. Era-2 and
# exact-route era-3 components remain separate in the returned data. Pre-cut
# surfaces in exactly ONE place (page-6 `prior book` line, no date, no
# explanation). No since/before date-split phrasing anywhere on screen;
# the story lives in CHANGELOG/research.
PNL_LABEL = "pnl"
PRIOR_LABEL = "prior book"

_LEDGER = "ledger.jsonl"

# path -> (stat key, era2_usd, era2_n, exact_usd, exact_n, pre_usd, pre_n)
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


def close_paid_a_fee(row: dict) -> bool:
    """Did THIS close actually pay a chain fee?

    `pricing_era == 3` was being used for this and is 86% wrong: era 3
    opened 2026-08-11 03:29 and paper network fees at 14:36, so 119 of the
    first 139 era-3 closes never paid one. The row answers for itself — the
    exit quote's fee block carries the amount, and a close with no routed
    exit (dead coin, caller-priced era-2 mark) paid nothing by definition.
    """
    quote = row.get("exit_quote")
    if not isinstance(quote, dict):
        return False
    fee = quote.get("network_fee")
    if not isinstance(fee, dict):
        return False
    try:
        return int(fee.get("total_fee_lamports") or 0) > 0
    except (TypeError, ValueError):
        return False


def _file_split(path: str) -> tuple:
    era2_usd = exact_usd = pre_usd = 0.0
    era2_n = exact_n = pre_n = 0
    fee_usd = fee_free_usd = 0.0
    fee_n = fee_free_n = 0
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
                if era == HONEST_ERA:
                    era2_usd += pnl
                    era2_n += 1
                elif era == EXACT_ROUTE_ERA:
                    exact_usd += pnl
                    exact_n += 1
                else:
                    pre_usd += pnl
                    pre_n += 1
                # Second, INDEPENDENT axis. Fees cut across the pricing eras
                # rather than lining up with them, so a study that compares
                # era-3 totals is comparing fee-bearing and fee-free rows
                # unless it splits here.
                if close_paid_a_fee(row):
                    fee_usd += pnl
                    fee_n += 1
                else:
                    fee_free_usd += pnl
                    fee_free_n += 1
    except OSError:
        pass
    return (era2_usd, era2_n, exact_usd, exact_n, pre_usd, pre_n,
            fee_usd, fee_n, fee_free_usd, fee_free_n)


def realized_split(data_dir: str) -> dict | None:
    """Post-cut aggregate plus distinct era-2/exact-route-era-3/prior totals.

    Returns None when no ledger exists at all (fresh box / unit tests hand a
    bare trader), so callers can fall back to their old single-number display.
    """
    if not data_dir:
        return None
    found = False
    era2_usd = exact_usd = pre_usd = 0.0
    era2_n = exact_n = pre_n = 0
    fee_usd = fee_free_usd = 0.0
    fee_n = fee_free_n = 0
    for path in ledger_paths(data_dir):
        try:
            stt = os.stat(path)
        except OSError:
            continue
        found = True
        key = (stt.st_mtime, stt.st_size)
        hit = _CACHE.get(path)
        if hit is None or hit[0] != key or len(hit) != 11:
            hit = (key, *_file_split(path))
            _CACHE[path] = hit
        era2_usd += hit[1]
        era2_n += hit[2]
        exact_usd += hit[3]
        exact_n += hit[4]
        pre_usd += hit[5]
        pre_n += hit[6]
        fee_usd += hit[7]
        fee_n += hit[8]
        fee_free_usd += hit[9]
        fee_free_n += hit[10]
    if not found:
        return None
    return {
        # Compatibility aggregate for one-number dashboard consumers. The
        # component totals below prevent either ruler being mislabeled era 2.
        "honest_usd": round(era2_usd + exact_usd, 2),
        "honest_closes": era2_n + exact_n,
        "era2_usd": round(era2_usd, 2), "era2_closes": era2_n,
        "exact_route_usd": round(exact_usd, 2),
        "exact_route_closes": exact_n,
        "pre_usd": round(pre_usd, 2), "pre_closes": pre_n,
        # Fee axis — crosses the era axis, does not nest inside it.
        "fee_usd": round(fee_usd, 2), "fee_closes": fee_n,
        "fee_free_usd": round(fee_free_usd, 2), "fee_free_closes": fee_free_n,
    }
