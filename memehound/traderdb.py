"""The trader database: every wallet ever graded, tiered by proven record.

The scout grades hundreds of wallets a day hunting the copy roster; almost
all of that evidence used to be write-only. This turns graded.json into a
live index so the radar can ask, for any token's tape: are PROVEN traders
buying this right now — or proven LOSERS, whose arrival is exit liquidity
showing up (distribution, not accumulation)?

Tiers are re-derived from the same chain-proven stats the scout bar uses —
nothing here trusts an external label.
"""
from __future__ import annotations

import time

REBUILD_S = 60
PROVEN, PROMISING, LOSER = "proven", "promising", "loser"


class TraderDB:
    def __init__(self, graded: dict):
        self._graded = graded          # live reference to Store.graded
        self._at = 0.0
        self._tier: dict[str, str] = {}

    def _rebuild(self):
        tiers: dict[str, str] = {}
        for w, r in self._graded.items():
            closed = r.get("closed_trades", 0)
            wr = r.get("win_rate", 0.0)
            net = r.get("net_sol", 0.0)
            farmed = closed >= 4 and wr >= 0.9 and 0 < r.get(
                "median_hold_min", 0) < 2.0
            if farmed:
                continue                 # wash-farmed bait never tiers
            if r.get("passed") or (closed >= 4 and wr >= 0.55 and net >= 0.5):
                tiers[w] = PROVEN
            elif closed >= 2 and net > 0 and wr >= 0.5:
                tiers[w] = PROMISING
            elif closed >= 3 and net < 0 and wr <= 0.4:
                tiers[w] = LOSER
        self._tier = tiers
        self._at = time.time()

    def tier(self, wallet: str) -> str | None:
        if time.time() - self._at > REBUILD_S:
            self._rebuild()
        return self._tier.get(wallet)

    def counts(self) -> dict:
        if time.time() - self._at > REBUILD_S:
            self._rebuild()
        out = {PROVEN: 0, PROMISING: 0, LOSER: 0}
        for t in self._tier.values():
            out[t] += 1
        out["graded"] = len(self._graded)
        return out

    def inflow(self, trades: list[dict]) -> dict:
        """Cross a token's recent tape buys against the database.

        Returns {"proven": {wallet: usd_bought}, "promising": n, "dumb": n,
        "usd": total_proven_usd} for the tape window.
        """
        proven: dict[str, float] = {}
        promising: set[str] = set()
        dumb: set[str] = set()
        for t in trades:
            w = t.get("wallet")
            if t.get("side") != "buy" or not w:
                continue
            tier = self.tier(w)
            if tier == PROVEN:
                proven[w] = proven.get(w, 0.0) + (t.get("usd") or 0.0)
            elif tier == PROMISING:
                promising.add(w)
            elif tier == LOSER:
                dumb.add(w)
        return {"proven": proven, "promising": len(promising),
                "dumb": len(dumb), "usd": round(sum(proven.values()), 2)}
