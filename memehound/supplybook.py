"""Per-mint token supply from data already on disk — zero chain calls.

The grader's entry-mcap math assumed pump.fun's fixed 1e9 supply for EVERY
mint. Measured (research/accounting-audit-2026-08-10-grading.md §2): 50.7%
of cached wallet events are on non-pump mints whose real supplies run from
998M (WIF) to 88.9T (BONK) — the constant fabricated "typical entry mcap"
numbers up to $58.8B and, unlike the uniform price error, destroys rank
order. This book keeps the real supply per mint where the repo already
knows it:

  - harvested from radar.json snapshots the daemon writes every scan
    (price_usd + fdv → total supply), persisted so a mint stays known
    after it scrolls off the radar;
  - pump.fun-family mints (…pump suffix) default to the family's fixed
    1e9 — the ONLY place that constant is still assumed;
  - everything else is unknown → None. Unknown is never fabricated.
"""
from __future__ import annotations

import json
import os
import time

PUMP_SUPPLY = 1_000_000_000.0   # pump.fun family fixed supply (the default
                                # applies ONLY to …pump mints)
SUPPLY_FILE = "mint-supply.json"
MAX_MINTS = 50_000              # newest-learned wins; ~4 MB on disk

_books: dict[str, "SupplyBook"] = {}
# cold attack F3.1 (round 4): a passive App flips this — the book is read
# and learned in RAM, never saved over the daemon's mint-supply.json
READ_ONLY = False


def for_dir(data_dir: str) -> "SupplyBook":
    """One shared book per data dir (same pattern as walletcache)."""
    book = _books.get(data_dir)
    if book is None:
        book = _books[data_dir] = SupplyBook(data_dir)
    return book


class SupplyBook:
    def __init__(self, data_dir: str):
        self.path = os.path.join(data_dir, SUPPLY_FILE)
        self.mints: dict[str, dict] = {}
        if os.path.exists(self.path):
            try:
                with open(self.path, encoding="utf-8") as f:
                    blob = json.load(f)
                if isinstance(blob, dict):
                    self.mints = {m: r for m, r in blob.items()
                                  if isinstance(r, dict)}
            except (OSError, ValueError):
                pass

    def real_supply(self, mint: str) -> float | None:
        """A recorded real supply, or None. No defaults here."""
        row = self.mints.get(mint)
        if row:
            try:
                sup = float(row.get("supply") or 0.0)
            except (TypeError, ValueError):
                return None
            if sup > 0:
                return sup
        return None

    def supply_for(self, mint: str) -> float | None:
        """Real supply where known; the pump.fun 1e9 for …pump mints;
        None for everything else — unknown, never fabricated."""
        sup = self.real_supply(mint)
        if sup is not None:
            return sup
        if mint.endswith("pump"):
            return PUMP_SUPPLY
        return None

    def learn(self, mint: str, supply: float, src: str = "radar") -> None:
        try:
            supply = float(supply)
        except (TypeError, ValueError):
            return
        if not mint or supply <= 0:
            return
        self.mints[mint] = {"supply": supply, "src": src,
                            "at": round(time.time(), 1)}

    def harvest_radar(self, radar_path: str) -> int:
        """Record supply for every radar row carrying price + fdv.

        fdv = price × total supply, so supply = fdv / price — real market
        data the daemon already fetched; no new API spend."""
        try:
            with open(radar_path, encoding="utf-8") as f:
                blob = json.load(f)
        except (OSError, ValueError):
            return 0
        n = 0
        for row in (blob.get("rows") if isinstance(blob, dict) else None) or []:
            if not isinstance(row, dict):
                continue
            mint = row.get("mint")
            try:
                px = float(row.get("price_usd") or 0.0)
                fdv = float(row.get("fdv") or 0.0)
            except (TypeError, ValueError):
                continue
            if mint and px > 0 and fdv > 0:
                self.learn(mint, fdv / px, "radar")
                n += 1
        return n

    def save(self) -> None:
        """Atomic write, newest MAX_MINTS kept. Never raises — grading must
        not depend on this cache being writable."""
        if READ_ONLY:
            return
        try:
            if len(self.mints) > MAX_MINTS:
                keep = sorted(self.mints.items(),
                              key=lambda kv: kv[1].get("at", 0))[-MAX_MINTS:]
                self.mints = dict(keep)
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.mints, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        except (OSError, ValueError, TypeError):
            pass
