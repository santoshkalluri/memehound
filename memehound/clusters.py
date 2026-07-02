"""Wallet-cluster detection: catch coordinated wallets masquerading as
independent smart money.

The scam we're defending against (watched it live on day one): N wallets run
by one entity all buy the same token minutes apart. To a naive copy-trader
that looks like "convergence" — the strongest buy signal. Here, wallets that
co-buy the same mint within a tight window on ≥2 distinct mints get unioned
into one cluster, and convergence only counts *independent* clusters.
"""
from __future__ import annotations

import json
import os
import time

CO_BUY_WINDOW_S = 180      # buys this close together count as co-buys
CLUSTER_AFTER_MINTS = 2    # co-buying this many distinct mints = one entity
SAVE_EVERY_S = 30


class Clusters:
    def __init__(self, path: str):
        self.path = path
        self.pair_mints: dict[str, list[str]] = {}   # "a|b" (sorted) -> mints
        self.parent: dict[str, str] = {}
        self.recent: dict[str, list[tuple[str, float]]] = {}  # mint -> (wallet, ts)
        self._last_save = 0.0
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.pair_mints = json.load(f)
            except (OSError, ValueError):
                self.pair_mints = {}
        for key, mints in self.pair_mints.items():
            if len(mints) >= CLUSTER_AFTER_MINTS:
                a, b = key.split("|", 1)
                self._union(a, b)

    # ---- union-find

    def _find(self, w: str) -> str:
        root = w
        while self.parent.get(root, root) != root:
            root = self.parent[root]
        while self.parent.get(w, w) != root:       # path compression
            self.parent[w], w = root, self.parent[w]
        return root

    def _union(self, a: str, b: str):
        ra, rb = self._find(a), self._find(b)
        if ra != rb:
            self.parent[rb] = ra

    # ---- intake

    def add_buy(self, wallet: str, mint: str, ts: float | None = None) -> str | None:
        """Record a buy; returns the other wallet if this created a new union."""
        ts = ts or time.time()
        rows = self.recent.setdefault(mint, [])
        rows[:] = [(w, t) for w, t in rows if ts - t <= CO_BUY_WINDOW_S]
        newly_linked = None
        for w, _ in rows:
            if w == wallet:
                continue
            key = "|".join(sorted((w, wallet)))
            mints = self.pair_mints.setdefault(key, [])
            if mint not in mints:
                mints.append(mint)
                if len(mints) == CLUSTER_AFTER_MINTS and not self.same(w, wallet):
                    self._union(w, wallet)
                    newly_linked = w
        rows.append((wallet, ts))
        if len(self.recent) > 300:      # GC dead mints on multi-day runs
            for m in [m for m, r in self.recent.items()
                      if not r or ts - r[-1][1] > CO_BUY_WINDOW_S]:
                if m != mint:
                    del self.recent[m]
        self._maybe_save()
        return newly_linked

    # ---- queries

    def same(self, a: str, b: str) -> bool:
        return self._find(a) == self._find(b)

    def independent_count(self, wallets) -> int:
        """Distinct clusters among these wallets — real convergence width."""
        return len({self._find(w) for w in wallets})

    def cluster_of(self, wallet: str) -> list[str]:
        root = self._find(wallet)
        return [w for w in set(self.parent) | {wallet}
                if self._find(w) == root]

    def save(self, force: bool = False):
        now = time.time()
        if not force and now - self._last_save < SAVE_EVERY_S:
            return
        self._last_save = now
        if len(self.pair_mints) > 8000:
            # keep every established link; single co-buy pairs are re-learnable
            linked = {k: v for k, v in self.pair_mints.items()
                      if len(v) >= CLUSTER_AFTER_MINTS}
            singles = {k: v for k, v in self.pair_mints.items()
                       if len(v) < CLUSTER_AFTER_MINTS}
            self.pair_mints = {**dict(list(singles.items())[-4000:]), **linked}
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.pair_mints, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    _maybe_save = save        # internal call sites use the throttled default
