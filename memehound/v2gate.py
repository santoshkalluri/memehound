"""Seam #1 of the v2 integration: the token-level blocked gate (EVA fix).

Reads the small {mint: reason} map the v2 bridge exports and answers one
question at entry time: is this mint blocked by rug lineage? OFF by default —
enable with `v2: {blocked_gate: true}` in config.yaml. Never raises, never
blocks the loop: a missing/broken file simply means "no blocks".

Rollback: flag off (see v2/CHANGELOG.md).
"""
from __future__ import annotations

import json
import os
import time

RECHECK_S = 30.0


class BlockedGate:
    def __init__(self, cfg):
        v2 = getattr(cfg, "v2", None)
        self.enabled = bool(getattr(v2, "blocked_gate", False)) if v2 else False
        data_dir = getattr(cfg, "data_dir", "data")
        self.path = os.path.join(data_dir, "v2", "blocked.json")
        self._map: dict = {}
        self._mtime = 0.0
        self._checked = 0.0

    def _refresh(self) -> None:
        now = time.time()
        if now - self._checked < RECHECK_S:
            return
        self._checked = now
        try:
            mtime = os.stat(self.path).st_mtime
            if mtime == self._mtime:
                return
            with open(self.path, encoding="utf-8") as fh:
                self._map = json.load(fh) or {}
            self._mtime = mtime
        except Exception:
            self._map = {}   # unreadable/missing => no blocks, never an error

    def reason(self, mint: str) -> str | None:
        """Why this mint must not be bought, or None. Cheap: RAM dict hit,
        file re-read at most every 30s and only when it changed."""
        if not self.enabled or not mint:
            return None
        self._refresh()
        return self._map.get(mint)


class OwnWsRoster:
    """Seam §5 (transport tiers): the Wallet Book's own-WS tier export as
    v1 watch-only sensors. The book chooses ≤45 wallets worth realtime
    bandwidth; v1 subscribes the ones it doesn't already track at sensor
    priority — copy rights stay earned through the scout bar. OFF unless
    v2.own_ws_sensors."""

    def __init__(self, cfg):
        v2 = getattr(cfg, "v2", None)
        self.enabled = bool(getattr(v2, "own_ws_sensors", False)) if v2 else False
        data_dir = getattr(cfg, "data_dir", "data")
        self.path = os.path.join(data_dir, "v2", "own-ws-wallets.txt")
        self._set: set = set()
        self._mtime = 0.0
        self._checked = 0.0

    def wallets(self) -> set:
        """The book's current own-WS picks (empty when disabled/missing)."""
        if not self.enabled:
            return set()
        now = time.time()
        if now - self._checked >= RECHECK_S:
            self._checked = now
            try:
                mtime = os.stat(self.path).st_mtime
                if mtime != self._mtime:
                    with open(self.path, encoding="utf-8") as fh:
                        self._set = {ln.strip() for ln in fh
                                     if ln.strip() and len(ln.strip()) > 30}
                    self._mtime = mtime
            except OSError:
                self._set = set()
        return self._set


class HotFeed:
    """Seam #2: the Token Book's hot tier as a radar discovery source.
    Re-promoted tokens (CTO, KOL, FDV surge, source overlap...) re-enter
    scanning instead of staying invisible to v1. OFF unless v2.book_radar."""

    # strongest re-promotion evidence first; paid DexScreener promotions are
    # the broadest/weakest class, so they only fill leftover cap space
    REASON_RANK = ("kol_buy", "cto_signal", "smart_buy", "fdv_surge",
                   "whale_print", "source-overlap")

    def __init__(self, cfg):
        v2 = getattr(cfg, "v2", None)
        self.enabled = bool(getattr(v2, "book_radar", False)) if v2 else False
        self.cap = int(getattr(v2, "book_radar_max", 150) or 150) if v2 else 150
        data_dir = getattr(cfg, "data_dir", "data")
        self.path = os.path.join(data_dir, "v2", "hot.json")
        self._map: dict = {}
        self._mtime = 0.0
        self._checked = 0.0

    def _rank(self, reason: str) -> int:
        for i, frag in enumerate(self.REASON_RANK):
            if frag in (reason or ""):
                return i
        return len(self.REASON_RANK)

    def mints(self) -> dict:
        """{mint: ignition reason} currently hot in the Token Book, capped to
        the strongest `book_radar_max` rows so a 4k-mint hot tier can't flood
        the scan's market-data budget."""
        if not self.enabled:
            return {}
        now = time.time()
        if now - self._checked >= RECHECK_S:
            self._checked = now
            try:
                mtime = os.stat(self.path).st_mtime
                if mtime != self._mtime:
                    with open(self.path, encoding="utf-8") as fh:
                        raw = json.load(fh) or {}
                    ranked = sorted(raw.items(),
                                    key=lambda kv: self._rank(kv[1]))
                    self._map = dict(ranked[:self.cap])
                    self._mtime = mtime
            except Exception:
                self._map = {}
        return self._map
