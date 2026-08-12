"""C5 COHORT TAGGING: every copy row knows which world its leader came
from — the plan's pre-registered verdict instrument.

Plan research/plan-grader-overhaul-2026-08-11.md, success metric (amended
08-11 after external review): the naive before/after is underpowered and
straddles the 08-11 fee + era-3 pricing changes, so the overhaul is
judged by a SAME-PERIOD cohort comparison — per-copy $ from PLAN-SOURCED
leaders (bench comebacks, miner finds, newly-seated near-missers) vs
per-copy $ from INCUMBENT roster leaders, over the same weeks. Checkpoint
deploy+14d (direction only), verdict deploy+28d. That only works if every
ledger open/close row carries its leader's cohort, stamped at write time
— archaeology four weeks later is exactly what this module exists to
avoid.

Cohorts:
  "incumbent" — the leader was seated (fast or slow roster) BEFORE the
                overhaul deployed: it appears in the deploy marker's
                roster snapshot.
  "plan"      — seated after the deploy through one of the plan's own
                doors: a bench comeback, a miner find, or a near-misser
                that came through the watch candidate pool.
  "other"     — seated after the deploy through a legacy pipe (dune/
                import/ear/hunt discovery). NOT plan-sourced and NOT
                incumbent — the plan's definition names only the first
                two, so the third bucket keeps both columns clean instead
                of polluting one of them (reported in the Phase C notes).

Mechanics (correct-by-construction, two layers):
  1. data/plan-deploy-marker.json — written ONCE, on the first armed
     startup: {deployed_at, incumbents: [every wallet then seated in
     tracked.json or slow-tracked.json]}. Never rewritten.
  2. Seat-time provenance — with the flag armed, Store.add / the slow
     adoption stamp `seated_at` + `seat_origin` ("miner" | "bench" |
     "near" | "other") on the roster row, using facts only available at
     that moment (the bench row it popped, the via/first_via channel, the
     sticky `was_near` breadcrumb record() keeps when a near-miss later
     passes). cohort_for() then reads snapshot -> stamp -> via fallback.

Flag: scout.cohort_tagging (code default False = no marker, no stamps,
byte-identical ledger rows).
"""
from __future__ import annotations

import json
import os
import time

MARKER_FILE = "plan-deploy-marker.json"
PLAN_ORIGINS = ("miner", "bench", "near")


def enabled(cfg) -> bool:
    return bool(getattr(getattr(cfg, "scout", None), "cohort_tagging",
                        False))


def _marker_path(cfg) -> str:
    return os.path.join(getattr(cfg, "data_dir", "data"), MARKER_FILE)


def read_marker(cfg) -> dict | None:
    """The deploy marker, or None while the overhaul hasn't deployed.
    Read from disk every time — it is tiny, written once, and the brief
    runs out-of-process."""
    try:
        with open(_marker_path(cfg), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or "incumbents" not in d:
        return None
    return d


def ensure_marker(cfg, store) -> dict | None:
    """Write the deploy-timestamp marker on the FIRST armed startup:
    deployed_at + the incumbent snapshot (every wallet seated in the fast
    or slow roster right now — the leaders that predate the overhaul).
    An existing marker is NEVER rewritten: the deploy moment happens
    once, and the verdict clock runs from it."""
    if not enabled(cfg):
        return None
    existing = read_marker(cfg)
    if existing is not None:
        return existing
    marker = {
        "deployed_at": time.time(),
        "incumbents": sorted(set(getattr(store, "wallets", {}) or {})
                             | set(getattr(store, "slow", {}) or {})),
    }
    path = _marker_path(cfg)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(marker, fh, indent=1)
    os.replace(tmp, path)
    return marker


def seat_origin(via, first_via, was_benched: bool,
                was_near: bool) -> str:
    """Provenance of ONE seating, from facts available at seat time.
    Priority is cosmetic (all three map to "plan"); "other" is the only
    consequential boundary."""
    if "miner" in (via, first_via):
        return "miner"
    if was_benched or "bench" in (via, first_via):
        return "bench"
    if was_near:
        return "near"
    return "other"


def cohort_for(cfg, wallet: str, store) -> str | None:
    """The wallet's leader-cohort right now, or None while the overhaul
    is not armed/deployed (no stamp gets written then)."""
    if not wallet:
        return None
    marker = read_marker(cfg) if enabled(cfg) else None
    if marker is None:
        return None
    if wallet in set(marker.get("incumbents") or ()):
        return "incumbent"
    row = ((getattr(store, "wallets", {}) or {}).get(wallet)
           or (getattr(store, "slow", {}) or {}).get(wallet)
           or (getattr(store, "graded", {}) or {}).get(wallet))
    if not isinstance(row, dict):
        return "other"          # post-deploy leader with no book at all
    origin = row.get("seat_origin")
    if origin in PLAN_ORIGINS:
        return "plan"
    if origin:
        return "other"
    # no seat stamp (e.g. only the graded row survived a demotion):
    # fall back to the same provenance facts the stamp would have used
    if seat_origin(row.get("via"), row.get("first_via"), False,
                   bool(row.get("was_near"))) in PLAN_ORIGINS:
        return "plan"
    return "other"
