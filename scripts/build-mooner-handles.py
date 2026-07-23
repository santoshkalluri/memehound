#!/usr/bin/env python3
"""Rebuild data/mooner-handles.json — the curated X-handle list for the
mooner flag (research 2026-07-22).

Method: for every X handle in the gmgn_x audit rows, count the distinct
coins it named whose CA-tweet we saw, and how many of those went >=5x
within 72h of OUR first shadow mark (price truth = shadow-scored.jsonl).
Keep handles with >= MIN_COINS coins and >= MIN_HIT hit rate. Run weekly
(or after big regime shifts); the flag module hot-reloads on mtime.

Read-only against live data; writes only the output json.
"""
import collections
import json
import os
import sqlite3
import sys
import time

ROOT = os.path.join(os.path.dirname(__file__), "..", "data")
MIN_COINS = 5
MIN_HIT = 0.50
MOON_X = 5.0
HORIZON_S = 72 * 3600


def price_series():
    series = collections.defaultdict(list)
    with open(os.path.join(ROOT, "shadow-scored.jsonl"), encoding="utf-8") as f:
        for line in f:
            try:
                m = json.loads(line)
            except ValueError:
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


def labels(series):
    out = {}
    for mint, pts in series.items():
        if len(pts) < 3:
            continue
        pts.sort()
        t0, p0 = pts[0]
        if not p0:
            continue
        peak = max(p for t, p in pts if t <= t0 + HORIZON_S)
        out[mint] = peak / p0 >= MOON_X
    return out


def main():
    series = price_series()
    lab = labels(series)
    con = sqlite3.connect(
        f"file:{os.path.join(ROOT, 'memehound.db')}?mode=ro", uri=True)
    per_handle = collections.defaultdict(set)
    for t, payload in con.execute(
            "select t, payload_json from events where stage='gmgn_x' "
            "and mint is not null"):
        try:
            row = json.loads(payload)
        except (TypeError, ValueError):
            continue
        mint = row.get("token_address") or ""
        handle = (row.get("screen_name") or "").strip().lstrip("@").lower()
        if handle and mint in lab:
            per_handle[handle].add(mint)
    rows = []
    for handle, mints in per_handle.items():
        n = len(mints)
        if n < MIN_COINS:
            continue
        hits = sum(1 for m in mints if lab[m])
        if hits / n >= MIN_HIT:
            rows.append({"handle": handle, "coins": n, "hits": hits,
                         "hit_rate": round(hits / n, 3)})
    rows.sort(key=lambda r: (-r["hit_rate"], -r["coins"]))
    out = {"generated_at": time.time(),
           "method": f">={MIN_COINS} labeled coins, >={MIN_HIT:.0%} went "
                     f">={MOON_X:.0f}x within 72h of our first mark",
           "labeled_coins": len(lab),
           "handles": [r["handle"] for r in rows],
           "table": rows}
    path = os.path.join(ROOT, "mooner-handles.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    os.replace(tmp, path)
    print(f"{len(rows)} handles kept of {len(per_handle)} seen; "
          f"top: {[r['handle'] for r in rows[:8]]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
