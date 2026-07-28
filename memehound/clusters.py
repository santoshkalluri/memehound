"""Wallet-cluster detection: catch coordinated wallets masquerading as
independent smart money.

The scam we're defending against (watched it live on day one): N wallets run
by one entity all buy the same token minutes apart. To a naive copy-trader
that looks like "convergence" — the strongest buy signal. Here, wallets that
co-buy the same mint within a tight window on several distinct mints get
unioned into one cluster, and convergence only counts *independent* clusters.

The failure mode we're ALSO defending against (EPIK, 2026-07-27): our tracked
universe is *selected* for buying the same trending coins fast, so a loose
co-buy rule chains the whole roster into one blob (measured: 584 of 640
wallets fused, 13 independent EPIK buyers counted as 2, pile-in could never
fire). Hence: bundle-tight window, more repeat evidence, and a hard cluster
size cap — no real single operator runs half the graded universe.
"""
from __future__ import annotations

import json
import os
import time

CO_BUY_WINDOW_S = 10       # buys this close together count as co-buys
CLUSTER_AFTER_MINTS = 3    # co-buying this many distinct mints = one entity
MAX_CLUSTER_WALLETS = 15   # unions that would exceed this are refused
SAVE_EVERY_S = 30
_FORMAT_V = 2              # evidence gathered under the old loose rule is void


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
                    raw = json.load(f)
                if isinstance(raw, dict) and raw.get("_v") == _FORMAT_V:
                    self.pair_mints = raw.get("pairs", {})
                # legacy format (bare pair map): evidence was gathered under
                # the 180s/2-mint rule that fused the roster — discard it,
                # real farms re-link within hours under the tight rule.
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

    def _cluster_size(self, w: str) -> int:
        root = self._find(w)
        # roots never appear as parent-map keys — count them explicitly
        return len({x for x in self.parent
                    if self._find(x) == root} | {root, w})

    def _union(self, a: str, b: str) -> bool:
        ra, rb = self._find(a), self._find(b)
        if ra == rb:
            return False
        if self._cluster_size(a) + self._cluster_size(b) > MAX_CLUSTER_WALLETS:
            return False        # a "cluster" that big is herding, not one hand
        self.parent[rb] = ra
        return True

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
                if (len(mints) >= CLUSTER_AFTER_MINTS
                        and not self.same(w, wallet)
                        and self._union(w, wallet)):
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
                json.dump({"_v": _FORMAT_V, "pairs": self.pair_mints}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    _maybe_save = save        # internal call sites use the throttled default
