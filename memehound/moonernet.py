"""Mooner-net census, leak counters, and grading ROI — the registered hypothesis.

2026-08-04, pre-registered: the see->act delay study found we bought only 44%
of the >=5x coins we SAW, and 97% of the total misses were two capacity
artifacts (witness-not-roster, quorum-no-leader), not judgment.  The same-day
expansion (roster 80->1000, watch 600, collector repoint) should raise the
buy-rate toward 70-80% within two weeks and collapse both leak counters
toward zero.  These lines are the measuring stick; if the numbers don't move,
the hypothesis is wrong and the hunt continues.

Grading ROI (owner, same day): per wallet-supply channel, what did the
grading spend buy us?  Dune's ~33% pass rate vs discovery's ~1.7% suggests
the bot's own discovery lane may not earn its calls — two weeks of this line
decides kill-or-keep with receipts.

Everything here is read-only over stores other subsystems already write:
shadow-scored.jsonl (mark-resolution outcomes, the studies' ruler),
the events db (refusal rows), the ledger (opens/closes), and
graded-history.jsonl (per-grade provenance).  Cached; never raises into the
brief — a broken census renders as absence, not a crash.

2026-08-14 re-baseline (secondbooks audit finding #5): the old line called any
open anywhere in the 7-day window a "catch" — a buy 4.9 days after the mooner
counted, inflating ~21.5% honest to ~42%.  A catch is now our FIRST buy within
moonernet.catch_window_min minutes (default 15) of the first mark that put the
coin over the mooner bar; later buys render separately as "late" and never
inflate the headline rate.
"""
from __future__ import annotations

import json
import os
from .shadow_store import unique_export_row
import sqlite3
import time

X_CAP = 50.0                    # corrupt-print guard, same as every study
MOON_X = 5.0                    # ">=5x" defines a mooner throughout
SCORED_TAIL_BYTES = 48_000_000  # bounded read of shadow-scored.jsonl
CACHE_TTL_S = 6 * 3600
CALLS_PER_GRADE_EST = 30        # same estimate revalpool documents
CATCH_WINDOW_MIN = 15.0         # honest act window (minutes) — knob
                                # moonernet.catch_window_min

LEAK_SQL = {
    "roster": ("select count(distinct mint) from events "
               "where t > ? and decision='skip' "
               "and reason='sensor-watch-only' and mint in ({ph})"),
    "quorum": ("select count(distinct mint) from events "
               "where t > ? and action='convergence-sensor-only' "
               "and mint in ({ph})"),
}

_cache: dict = {}


def _scored_mooners(scored_path: str, since: float) -> dict[str, tuple]:
    """mint -> (best capped mark-multiple, anchor t) for the window.

    The anchor is the t0 of the FIRST mark that put the coin over MOON_X —
    the qualifying moment the secondbooks study measured see->act lag from.
    """
    best: dict[str, float] = {}
    anchor: dict[str, float] = {}
    seen_ids = set()
    try:
        size = os.path.getsize(scored_path)
        with open(scored_path, "rb") as fh:
            if size > SCORED_TAIL_BYTES:
                fh.seek(size - SCORED_TAIL_BYTES)
                fh.readline()                        # drop the partial line
            for raw in fh:
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if not unique_export_row(r, seen_ids):
                    continue
                t0 = float(r.get("t0") or 0.0)
                p0 = float(r.get("p0") or 0.0)
                if t0 < since or p0 <= 0:
                    continue
                px = max(float(r.get(k) or 0.0)
                         for k in ("p15", "p60", "p240"))
                if px <= 0:
                    continue
                x = px / p0
                if x > X_CAP:                        # corrupt print
                    continue
                m = r.get("mint")
                if not m:
                    continue
                if x > best.get(m, 0.0):
                    best[m] = x
                if x >= MOON_X and (m not in anchor or t0 < anchor[m]):
                    anchor[m] = t0
    except OSError:
        return {}
    return {m: (x, anchor[m]) for m, x in best.items() if x >= MOON_X}


def _ledger_paths(ledger_path: str) -> list[str]:
    """The app's own convention: base file + numeric-suffix rotations only."""
    base = ledger_path
    out = []
    d = os.path.dirname(base) or "."
    name = os.path.basename(base)
    try:
        for fn in os.listdir(d):
            if fn == name or (fn.startswith(name + ".")
                              and fn[len(name) + 1:].isdigit()):
                out.append(os.path.join(d, fn))
    except OSError:
        return [base]
    return sorted(out)


def _first_buys(ledger_path: str, since: float) -> dict[str, float]:
    """mint -> t of our FIRST buy (ledger open) at/after `since`."""
    out: dict[str, float] = {}
    for path in _ledger_paths(ledger_path):
        try:
            fh = open(path, encoding="utf-8")
        except OSError:
            continue
        with fh:
            for line in fh:
                if '"open"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("kind") == "open" and float(r.get("t") or 0) >= since:
                    m = r.get("mint")
                    t = float(r.get("t") or 0)
                    if m and (m not in out or t < out[m]):
                        out[m] = t
    return out


def _catch_window_min(cfg) -> float:
    """The act window in minutes; knob moonernet.catch_window_min."""
    try:
        v = float(getattr(getattr(cfg, "moonernet", None),
                          "catch_window_min", CATCH_WINDOW_MIN))
    except (TypeError, ValueError):
        return CATCH_WINDOW_MIN
    return v if v > 0 else CATCH_WINDOW_MIN


def _leaks(db_path: str, since: float, mints: set[str]) -> dict[str, int]:
    out = {"roster": 0, "quorum": 0}
    if not mints:
        return out
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        con.execute("pragma query_only=1")
        batch = list(mints)[:900]                    # sqlite param ceiling
        ph = ",".join("?" for _ in batch)
        for name, sql in LEAK_SQL.items():
            row = con.execute(sql.format(ph=ph),
                              (since, *batch)).fetchone()
            out[name] = int(row[0] or 0)
        con.close()
    except sqlite3.Error:
        pass
    return out


def _source_family(row: dict) -> str:
    via = str(row.get("first_via") or row.get("via") or "?")
    if via.startswith("dune-"):
        return "dune"
    if via.startswith("miner-"):
        return "miner"
    if via in ("import", "tg-ear"):
        return "import"
    if via in ("winner", "seller", "scout"):
        return "discovery"
    return via[:12] or "?"


def _grading_roi(data_dir: str, ledger_path: str,
                 since: float, leader_pnl_7d: dict) -> list[dict]:
    """Per source family: graded, passed, passers' 7d copy P&L, $/100 calls."""
    hist = os.path.join(data_dir, "graded-history.jsonl")
    fams: dict[str, dict] = {}
    try:
        with open(hist, encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if float(r.get("t") or r.get("at") or 0) < since:
                    continue
                fam = fams.setdefault(_source_family(r), {
                    "graded": 0, "passed": 0, "wallets": set()})
                fam["graded"] += 1
                if r.get("passed"):
                    fam["passed"] += 1
                    fam["wallets"].add(r.get("wallet") or "")
    except OSError:
        return []
    rows = []
    for name, f in sorted(fams.items(), key=lambda kv: -kv[1]["graded"]):
        pnl = 0.0
        for short, s in leader_pnl_7d.items():
            if any(w.startswith(short) for w in f["wallets"] if w):
                pnl += float(s.get("pnl_7d") or 0.0)
        calls = f["graded"] * CALLS_PER_GRADE_EST
        rows.append({"src": name, "graded": f["graded"],
                     "passed": f["passed"], "pnl_7d": round(pnl, 2),
                     "per_100_calls": round(pnl / calls * 100, 2)
                     if calls else 0.0})
    return rows


def census(cfg, days: int = 7) -> dict:
    """The whole picture, cached CACHE_TTL_S.  Never raises."""
    window_min = _catch_window_min(cfg)
    key = ("census", days, window_min)
    hit = _cache.get(key)
    now = time.time()
    if hit and now - hit["at"] < CACHE_TTL_S:
        return hit["val"]
    try:
        data_dir = getattr(cfg, "data_dir", "data")
        since = now - days * 86400
        window_s = window_min * 60.0
        ledger = os.path.join(data_dir, "ledger.jsonl")
        mooners = _scored_mooners(
            os.path.join(data_dir, "shadow-scored.jsonl"), since)
        buys = _first_buys(ledger, since)
        caught = sorted(m for m, (_x, at) in mooners.items()
                        if m in buys and 0 <= buys[m] - at <= window_s)
        late = sum(1 for m, (_x, at) in mooners.items()
                   if m in buys and buys[m] - at > window_s)
        leaks = _leaks(os.path.join(data_dir, "memehound.db"),
                       since, set(mooners) - set(buys))
        from .brief import leader_pnl
        roi = _grading_roi(data_dir, ledger, since, leader_pnl(ledger))
        val = {"days": days, "seen": len(mooners), "bought": len(caught),
               "late": late, "window_min": window_min,
               "rate": (len(caught) / len(mooners)) if mooners else None,
               "leaks": leaks, "roi": roi}
    except Exception:
        val = {}
    _cache[key] = {"at": now, "val": val}
    return val


def brief_lines(cfg) -> list[str]:
    c = census(cfg)
    if not c or not c.get("seen"):
        return []
    rate = f"{c['rate']:.0%}" if c.get("rate") is not None else "—"
    late = f" (+{c['late']} late)" if c.get("late") else ""
    lines = [f"**Mooner net ({c['days']}d)**: caught {c['bought']}/"
             f"{c['seen']} seen-mooners ({rate}) within "
             f"{c['window_min']:g}m of the mark{late} · leaks: "
             f"roster {c['leaks']['roster']}, quorum {c['leaks']['quorum']}"
             f" — hypothesis: 44%→70-80% by 2026-08-18"]
    if c.get("roi"):
        parts = [f"{r['src']} {r['graded']}→{r['passed']}p "
                 f"{r['pnl_7d']:+.2f}$ ({r['per_100_calls']:+.2f}/100c)"
                 for r in c["roi"][:5]]
        lines.append("**Grading ROI (7d, copy-lane)**: " + " · ".join(parts))
    return lines
