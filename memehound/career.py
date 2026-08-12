"""Career memory (plan-grader-overhaul-2026-08-11 item 2): zero-API proof
that a wallet has a real track record, computed entirely from disk.

A CAREER wallet is one whose STORED history shows net ≥ +10 SOL over
≥ 30 closed trades lifetime (knobs scout.career_min_net_sol /
scout.career_min_closes). Rule: a career wallet failing any re-grade goes
to the BENCH tagged veteran=true — never dropped, deleted, or anything
harsher. One bad 30-day window is a regime, not a verdict, when the disk
already proves years of skill.

Evidence, in cheap-first order (all local, zero API calls):
  1. graded-history.jsonl (persisted since 2026-08-04): any single stored
     grade window that meets BOTH bars proves the wallet did those numbers;
  2. the same file's DISJOINT-window sum — grade windows are trailing 30
     days, so rows spaced ≥30d apart measure disjoint periods and their
     nets/closes add. Greedy earliest-first, a lower bound, never an
     overcount (overlapping windows are skipped, not double-counted);
  3. data/wallet-events.db — a full no-window grade() over every cached
     event. The cache prunes at 45 days, so this is the freshest-45d
     lifetime, useful for wallets whose history rows predate 08-04.
Generous by construction and safe to be: the ONLY effect of the tag is a
kinder fate (bench + brief visibility), never a promotion.

TODO(gmgn-migration): once research/plan-move-watch-tier-to-gmgn-2026-08-11.md
ships its verified feed ingestion, career wallets additionally join the
free GMGN follow list so their trades stay observable at zero Helius cost.
Until that transport exists they are bench-only (no tracking) — do NOT
wire any follow-list write here before that plan's verified ship.
"""
from __future__ import annotations

import json
import os
import time

# duplicated literal (scout.GRADED_HISTORY_FILE): scout imports this module,
# so importing scout here would be circular
HISTORY_FILE = "graded-history.jsonl"
WINDOW_S = 30 * 86400          # every stored grade is a trailing-30d window
REFRESH_FLOOR_S = 900          # re-scan the growing history file at most
                               # this often per process (veteran tagging
                               # tolerates 15-min staleness; full scans on
                               # every bench fail would not tolerate the
                               # file's ~1-2 MB/day growth)

# per-history-file aggregate cache: path -> {"size", "built", "agg"}
_cache: dict[str, dict] = {}


def _aggregate(path: str) -> dict[str, dict]:
    """One streaming pass over graded-history.jsonl.

    Per wallet: `peaks` — the Pareto frontier of single windows (no kept
    row is dominated on BOTH net and closes by another; the frontier is
    tiny, so arbitrary knob values can be checked later), and
    `sum_net`/`sum_closes` — the greedy earliest-first disjoint-window
    totals."""
    agg: dict[str, dict] = {}
    try:
        fh = open(path, encoding="utf-8")
    except OSError:
        return agg
    with fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            w = r.get("wallet")
            if not w:
                continue
            try:
                t = float(r.get("t") or 0.0)
                net = float(r.get("net_sol") or 0.0)
                closes = int(r.get("closed_trades") or 0)
            except (TypeError, ValueError):
                continue
            a = agg.setdefault(w, {"peaks": [], "sum_net": 0.0,
                                   "sum_closes": 0, "last_t": None})
            # Pareto frontier of single windows
            if not any(pn >= net and pc >= closes for pn, pc in a["peaks"]):
                a["peaks"] = [(pn, pc) for pn, pc in a["peaks"]
                              if not (net >= pn and closes >= pc)]
                a["peaks"].append((net, closes))
            # disjoint-window sum: the file is append-ordered, so greedy
            # earliest-first needs no sort; overlapping rows are skipped
            if a["last_t"] is None or t - a["last_t"] >= WINDOW_S:
                a["sum_net"] += net
                a["sum_closes"] += closes
                a["last_t"] = t
    return agg


def _history_agg(path: str, now: float | None = None) -> dict[str, dict]:
    now = time.time() if now is None else now
    try:
        size = os.path.getsize(path)
    except OSError:
        size = -1
    c = _cache.get(path)
    if c is not None and (c["size"] == size
                          or now - c["built"] < REFRESH_FLOOR_S):
        return c["agg"]
    agg = _aggregate(path)
    _cache[path] = {"size": size, "built": now, "agg": agg}
    return agg


def is_career(cfg, wallet: str, cache=None) -> bool:
    """Does the stored history prove a career? Disk only, never a fetch."""
    scfg = getattr(cfg, "scout", None)
    min_net = float(getattr(scfg, "career_min_net_sol", 10.0) or 10.0)
    min_closes = int(getattr(scfg, "career_min_closes", 30) or 30)
    path = os.path.join(getattr(cfg, "data_dir", "data"), HISTORY_FILE)
    a = _history_agg(path).get(wallet)
    if a is not None:
        if any(net >= min_net and closes >= min_closes
               for net, closes in a["peaks"]):
            return True
        if a["sum_net"] >= min_net and a["sum_closes"] >= min_closes:
            return True
    if cache is not None:
        # freshest-45d lifetime from the wallet-events cache; grade() is
        # imported lazily (scout imports this module — no import cycle)
        from .scout import grade
        try:
            events = cache.read_events(wallet, since_ts=0.0,
                                       max_swaps=200_000)
        except Exception:
            return False
        if events:
            g = grade(events, wallet)
            return g.net_sol >= min_net and g.closed_trades >= min_closes
    return False
