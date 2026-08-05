"""Seam #1 of the v2 integration: the token-level blocked gate (EVA fix).

Reads the small {mint: reason} map the v2 bridge exports and answers one
question at entry time: is this mint blocked by rug lineage? OFF by default —
enable with `v2: {blocked_gate: true}` in config.yaml. Never raises, never
blocks the loop: a missing/broken file simply means "no blocks".

2026-08-04 hardening (research/audit-2026-08-03/v2-decision-path-trace.md):
fail-open stays — a degraded gate never refuses anything extra — but the
absence of the veto is no longer silent. A file older than
`v2.gate_max_age_s` marks the gate DEGRADED (the last map still serves;
new rug lineage is unseen); missing/corrupt files mark it MISSING/CORRUPT
(no vetoes at all). Every non-OK state logs loudly, rate-limited to one
line per state per hour, and `status()` feeds the pulse row.

Rollback: flag off (see v2/CHANGELOG.md).
"""
from __future__ import annotations

import json
import os
import time

RECHECK_S = 30.0
MAX_AGE_S_DEFAULT = 600.0        # bridge snapshots every 60s; 10x = stale
LOG_EVERY_S = 3600.0             # 1 loud line per state per hour


class _GateHealth:
    """Shared visibility plumbing for the file-fed gates: state tracking,
    rate-limited loud logging, and the pulse-facing status() dict. The
    trading behavior of the owner class must never depend on state — that
    is the fail-open contract."""

    def _health_init(self, v2, log) -> None:
        self.max_age_s = (float(getattr(v2, "gate_max_age_s",
                                        MAX_AGE_S_DEFAULT)
                                or MAX_AGE_S_DEFAULT)
                          if v2 else MAX_AGE_S_DEFAULT)
        self.log = log                  # callable or None (None = silent)
        self.state = "OK"               # OK | DEGRADED | MISSING | CORRUPT
        self.state_detail = ""
        self._log_at: dict[str, float] = {}

    def _note(self, state: str, now: float, detail: str = "",
              consequence: str = "") -> None:
        prev = self.state
        self.state, self.state_detail = state, detail
        if self.log is None:
            return
        if state == "OK":
            if prev != "OK" and self._log_at:
                self.log(f"v2 {self.name}: OK again — "
                         f"{os.path.basename(self.path)} fresh")
            return
        if now - self._log_at.get(state, 0.0) < LOG_EVERY_S:
            return
        self._log_at[state] = now
        self.log(f"⚠️ v2 {self.name} {state} — {detail}; {consequence} "
                 "(fail-open: nothing extra refused)")

    def _n(self) -> int:
        return len(self._map)

    def status(self) -> dict:
        """Pulse-facing health: state, row count, file age. Refreshes on
        the same 30s cadence as the serving path."""
        if not self.enabled:
            return {"state": "OFF", "n": 0, "age_s": None, "detail": ""}
        self._refresh()
        age = (time.time() - self._mtime) if self._mtime else None
        return {"state": self.state, "n": self._n(), "age_s": age,
                "detail": self.state_detail}


class BlockedGate(_GateHealth):
    name = "blocked-gate"

    def __init__(self, cfg, log=None):
        v2 = getattr(cfg, "v2", None)
        self.enabled = bool(getattr(v2, "blocked_gate", False)) if v2 else False
        data_dir = getattr(cfg, "data_dir", "data")
        self.path = os.path.join(data_dir, "v2", "blocked.json")
        self._map: dict = {}
        self._mtime = 0.0
        self._checked = 0.0
        self._health_init(v2, log)

    def _refresh(self) -> None:
        now = time.time()
        if now - self._checked < RECHECK_S:
            return
        self._checked = now
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError:
            self._map, self._mtime = {}, 0.0   # missing => no blocks
            self._note("MISSING", now, "blocked.json missing",
                       "ALL lineage vetoes inactive")
            return
        if mtime != self._mtime:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    self._map = json.load(fh) or {}
                self._mtime = mtime
            except Exception:
                self._map, self._mtime = {}, 0.0   # unreadable => no blocks
                self._note("CORRUPT", now, "blocked.json unreadable",
                           "ALL lineage vetoes inactive")
                return
        age = now - mtime
        if self.max_age_s > 0 and age > self.max_age_s:
            self._note("DEGRADED", now, f"file stale {age / 60:.0f}m",
                       f"bound {self.max_age_s:.0f}s — last map still "
                       "serves, new rug lineage unseen")
        else:
            self._note("OK", now)

    def reason(self, mint: str) -> str | None:
        """Why this mint must not be bought, or None. Cheap: RAM dict hit,
        file re-read at most every 30s and only when it changed. State
        (DEGRADED/MISSING/CORRUPT) never changes the answer — fail-open."""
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


class HotFeed(_GateHealth):
    """Seam #2: the Token Book's hot tier as a radar discovery source.
    Re-promoted tokens (CTO, KOL, FDV surge, source overlap...) re-enter
    scanning instead of staying invisible to v1. OFF unless v2.book_radar."""

    name = "hot-feed"

    # strongest re-promotion evidence first; paid DexScreener promotions are
    # the broadest/weakest class, so they only fill leftover cap space
    REASON_RANK = ("kol_buy", "cto_signal", "smart_buy", "fdv_surge",
                   "whale_print", "source-overlap")

    def __init__(self, cfg, log=None):
        v2 = getattr(cfg, "v2", None)
        self.enabled = bool(getattr(v2, "book_radar", False)) if v2 else False
        self.cap = int(getattr(v2, "book_radar_max", 150) or 150) if v2 else 150
        data_dir = getattr(cfg, "data_dir", "data")
        self.path = os.path.join(data_dir, "v2", "hot.json")
        self._map: dict = {}
        self._mtime = 0.0
        self._checked = 0.0
        self._health_init(v2, log)

    def _rank(self, reason: str) -> int:
        for i, frag in enumerate(self.REASON_RANK):
            if frag in (reason or ""):
                return i
        return len(self.REASON_RANK)

    def _refresh(self) -> None:
        now = time.time()
        if now - self._checked < RECHECK_S:
            return
        self._checked = now
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError:
            self._map, self._mtime = {}, 0.0
            self._note("MISSING", now, "hot.json missing",
                       "no book re-promotions")
            return
        if mtime != self._mtime:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    raw = json.load(fh) or {}
            except Exception:
                self._map, self._mtime = {}, 0.0
                self._note("CORRUPT", now, "hot.json unreadable",
                           "no book re-promotions")
                return
            ranked = sorted(raw.items(), key=lambda kv: self._rank(kv[1]))
            self._map = dict(ranked[:self.cap])
            self._mtime = mtime
        age = now - mtime
        if self.max_age_s > 0 and age > self.max_age_s:
            self._note("DEGRADED", now, f"file stale {age / 60:.0f}m",
                       f"bound {self.max_age_s:.0f}s — stale nominations "
                       "still serve until gates reject them")
        else:
            self._note("OK", now)

    def mints(self) -> dict:
        """{mint: ignition reason} currently hot in the Token Book, capped to
        the strongest `book_radar_max` rows so a 4k-mint hot tier can't flood
        the scan's market-data budget."""
        if not self.enabled:
            return {}
        self._refresh()
        return self._map
