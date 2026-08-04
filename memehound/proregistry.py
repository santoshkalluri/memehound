"""pro-registry — the named lists of professional unfair players.

The unfair-players study (research/audit-2026-08-03/unfair-players-study.md)
found the inversion worth recording: how a coin was BUILT (bundled/sniped
at birth) is bearish, but which PROFESSIONALS choose to show up in the
first half hour is bullish — 6+ known bundlers among early buyers = 5.6%
vs 1.2% up1.5 (n=808, tape cohort). The registry is that list of knowns:
wallets the GMGN miner tagged on >= MIN_COINS distinct coins, plus our
own graded insider tells. Record-only: the `pro_buyers_30m` stamp grows
the sample for two weeks before the signal may earn any role.

Build (deterministic, re-runnable):  python -m memehound.proregistry
reads data/coin-winners.jsonl (miner corpus, ~1M rows) + data/graded.json
(insider-screen verdicts) and writes data/pro-registry.json.

Live lookup: ProRegistry loads the file lazily (mtime-cached) and
intersects a coin's observed early buyers. Missing file = {} = no stamp
(unknown-never-fake).
"""
from __future__ import annotations

import json
import os
import time

MIN_COINS = 2                    # a tag on one coin is luck; two is a trade
REGISTRY_FILE = "pro-registry.json"

# miner tag -> registry category (the study's exact sets)
TAG_CATEGORIES = {
    "bundler": "bundler",
    "sniper": "sniper",
    "dev_team": "dev_team",
    "sandwich_bot": "sandwich",
    "rat_trader": "rat_trader",
    "smart_degen": "smart_degen",
}
# graded.json insider-screen verdicts fold in as our own tells
VERDICT_CATEGORIES = {
    "insider-ring": "insider_ring",
    "sniper-profile": "sniper",
}


def build(data_dir: str) -> dict:
    """Regenerate the registry from the miner corpus + graded tells."""
    per_cat: dict[str, dict[str, set]] = {c: {} for c in
                                          set(TAG_CATEGORIES.values())}
    corpus = os.path.join(data_dir, "coin-winners.jsonl")
    if os.path.exists(corpus):
        with open(corpus, encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if '"tags"' not in line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                w, m = r.get("wallet"), r.get("mint")
                if not w or not m:
                    continue
                for tag in r.get("tags") or ():
                    cat = TAG_CATEGORIES.get(tag)
                    if cat:
                        per_cat[cat].setdefault(w, set()).add(m)
    cats = {cat: sorted(w for w, mints in wallets.items()
                        if len(mints) >= MIN_COINS)
            for cat, wallets in per_cat.items()}

    ring: set[str] = set()
    snip: set[str] = set()
    graded = os.path.join(data_dir, "graded.json")
    if os.path.exists(graded):
        try:
            with open(graded, encoding="utf-8") as fh:
                for w, v in json.load(fh).items():
                    ins = v.get("insider") if isinstance(v, dict) else None
                    cat = (VERDICT_CATEGORIES.get(ins.get("verdict"))
                           if isinstance(ins, dict) else None)
                    (ring if cat == "insider_ring" else
                     snip if cat == "sniper" else set()).add(w)
        except (OSError, ValueError):
            pass
    cats["insider_ring"] = sorted(ring)
    if snip:
        cats["sniper"] = sorted(set(cats.get("sniper", ())) | snip)

    out = {"built_at": time.time(), "min_coins": MIN_COINS,
           "categories": cats}
    path = os.path.join(data_dir, REGISTRY_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(out, fh)
    os.replace(tmp, path)
    return out


class ProRegistry:
    """Lazy, mtime-cached lookup over the built registry file."""

    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, REGISTRY_FILE)
        self._mtime = 0.0
        self._sets: dict[str, frozenset] = {}

    def _load(self):
        try:
            mt = os.path.getmtime(self.path)
        except OSError:
            self._sets = {}
            return
        if mt == self._mtime and self._sets:
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            self._sets = {c: frozenset(ws) for c, ws in
                          (data.get("categories") or {}).items()}
            self._mtime = mt
        except (OSError, ValueError):
            self._sets = {}

    def counts(self, wallets) -> dict:
        """Intersect observed wallets with each category. {} when the
        registry file is absent/unreadable (no stamp); with a registry,
        zeros are REAL zeros ('observed, no pros showed') and `total`
        is always present so the two never blur."""
        self._load()
        if not self._sets:
            return {}
        ws = set(wallets or ())
        if not ws:
            return {}
        out = {"total": 0}
        for cat, members in self._sets.items():
            n = len(ws & members)
            if n:
                out[cat] = n
                out["total"] += n
        return out


if __name__ == "__main__":
    base = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "data")
    res = build(base)
    for cat, ws in sorted(res["categories"].items()):
        print(f"{cat:14s} {len(ws)}")
    print("->", os.path.join(base, REGISTRY_FILE))
