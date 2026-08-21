#!/usr/bin/env python3
"""Rebuild data/mooner-handles.json — the curated X-handle list for the
mooner flag (research 2026-07-22; time anchor repaired per accounting
audit 2026-08-10 D9).

Method: for every X handle in the gmgn_x audit rows, take its FIRST tweet
naming each coin, and measure what the coin did AFTER that tweet: anchor
price = the first shadow point at/after the tweet (within
ANCHOR_MAX_LAG_S, else we never really saw the call), peak = the best
shadow point inside [tweet, tweet + 72h]. A handle is credited only when
the tweet came BEFORE the move — the old build measured every outcome
from OUR first mark, which post-dated the tweet on 75.9% of pairs and
credited handles for coins that had already mooned (real lift was 1.10x,
not the ">=50% each" the artifact claimed). Keep handles with >=
MIN_COINS scorable coins and >= MIN_HIT hit rate. Run weekly (or after
big regime shifts); the flag module hot-reloads on mtime.

Read-only against live data; writes only the output json.
"""
import collections
import json
import os
import sqlite3
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from memehound.shadow_store import unique_export_row  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..", "data")
MIN_COINS = 5
MIN_HIT = 0.50
MOON_X = 5.0
HORIZON_S = 72 * 3600
ANCHOR_MAX_LAG_S = 3600      # first price point must land within an hour
                             # of the tweet, or the pair is unscorable —
                             # an anchor days later prices a different coin


def price_series():
    series = collections.defaultdict(list)
    seen_ids = set()
    with open(os.path.join(ROOT, "shadow-scored.jsonl"), encoding="utf-8") as f:
        for line in f:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if not unique_export_row(m, seen_ids):
                continue
            mint, t0 = m.get("mint"), m.get("t0")
            if not mint or not t0:
                continue
            for dt, key in ((0, "p0"), (900, "p15"), (3600, "p60"),
                            (14400, "p240")):
                p = m.get(key)
                if p and p > 0:
                    series[mint].append((t0 + dt, p))
    return series


def first_calls(con):
    """(handle, mint) -> earliest tweet time we saw. The tweet's own t is
    the anchor for everything downstream — the old build bound t in this
    loop and never used it (audit D9), so post-run tweets got credit."""
    calls = {}
    for t, payload in con.execute(
            "select t, payload_json from events where stage='gmgn_x' "
            "and mint is not null"):
        try:
            row = json.loads(payload)
        except (TypeError, ValueError):
            continue
        mint = row.get("token_address") or ""
        handle = (row.get("screen_name") or "").strip().lstrip("@").lower()
        if not handle or not mint:
            continue
        key = (handle, mint)
        t = float(t)
        if key not in calls or t < calls[key]:
            calls[key] = t
    return calls


def score_call(pts, tweet_t):
    """Outcome measured FROM the tweet. pts = sorted (t, price) shadow
    points for the mint. Returns True/False (>=MOON_X within HORIZON_S of
    the tweet) or None when the pair is unscorable: no point at/after the
    tweet inside ANCHOR_MAX_LAG_S, or no forward point after the anchor
    (a peak needs somewhere to happen). Only tweets BEFORE the run can
    ever score a hit."""
    after = [(t, p) for t, p in pts if t >= tweet_t]
    if not after:
        return None                     # tweet post-dates all price truth
    t_a, p_a = after[0]
    if t_a - tweet_t > ANCHOR_MAX_LAG_S or p_a <= 0:
        return None                     # we never priced the call itself
    window = [p for t, p in after if t <= tweet_t + HORIZON_S]
    if len(window) < 2:
        return None                     # anchor only: no forward outcome
    return max(window) / p_a >= MOON_X


def main():
    series = price_series()
    for pts in series.values():
        pts.sort()
    con = sqlite3.connect(
        f"file:{os.path.join(ROOT, 'memehound.db')}?mode=ro", uri=True)
    calls = first_calls(con)
    per_handle = collections.defaultdict(lambda: [0, 0])   # [scored, hits]
    scorable = hits_all = 0
    for (handle, mint), tweet_t in calls.items():
        pts = series.get(mint)
        if not pts:
            continue
        hit = score_call(pts, tweet_t)
        if hit is None:
            continue
        scorable += 1
        hits_all += bool(hit)
        per_handle[handle][0] += 1
        per_handle[handle][1] += bool(hit)
    base = (hits_all / scorable) if scorable else 0.0
    rows = []
    for handle, (n, hits) in per_handle.items():
        if n < MIN_COINS:
            continue
        if hits / n >= MIN_HIT:
            rows.append({"handle": handle, "coins": n, "hits": hits,
                         "hit_rate": round(hits / n, 3)})
    rows.sort(key=lambda r: (-r["hit_rate"], -r["coins"]))
    out = {"generated_at": time.time(),
           "method": f">={MIN_COINS} coins with the tweet BEFORE the move "
                     f"(anchor <=60min after tweet), >={MIN_HIT:.0%} went "
                     f">={MOON_X:.0f}x within 72h of the TWEET, bounded "
                     "by shadow coverage",
           "scorable_pairs": scorable,
           "base_hit": round(base, 4),
           "handles": [r["handle"] for r in rows],
           "table": rows}
    path = os.path.join(ROOT, "mooner-handles.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    os.replace(tmp, path)
    print(f"{len(rows)} handles kept of {len(per_handle)} scored "
          f"({scorable} scorable pairs, base {base:.1%}); "
          f"top: {[r['handle'] for r in rows[:8]]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
