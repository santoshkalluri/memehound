"""Token Book: every mint ever seen, tiered, provenance-merged, never deleted.

Kills the 24h-prune amnesia (§4). Carries the token-level `blocked` map that
every buy path must consult — the EVA fix. RAM dict + atomic snapshot; the
spine journal is the replay source.
"""
from __future__ import annotations

import json
import os
import time

from .contract import Event, Field, merge_field

HOT, WARM, COLD, ARCHIVE = "hot", "warm", "cold", "archive"
TIER_ORDER = {HOT: 0, WARM: 1, COLD: 2, ARCHIVE: 3}

# Event kinds that re-promote a token toward the radar (§4).
REPROMOTE_KINDS = {
    "smart_buy", "kol_buy", "whale_print", "cto_signal", "fdv_surge",
    "fresh_cluster", "paid_dex_update", "meta_wave", "volume_accel",
}
# Distinct sources sighting a token inside the window = ignition evidence.
OVERLAP_PROMOTE = 3
OVERLAP_WINDOW_S = 600.0

# Inactivity demotion clocks (seconds).
HOT_IDLE_S = 6 * 3600
WARM_IDLE_S = 24 * 3600
COLD_IDLE_S = 7 * 24 * 3600


class TokenBook:
    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.promotions = 0
        self.demotions = 0

    # -- row shape ----------------------------------------------------------
    @staticmethod
    def _new_row(mint: str, now: float) -> dict:
        return {"mint": mint, "tier": WARM, "first_seen": now,
                "last_activity": now, "fields": {}, "sources": [],
                "sightings": 0, "blocked": None,
                "recent_sources": []}  # [(source, ts)] inside overlap window

    def get(self, mint: str) -> dict | None:
        return self.rows.get(mint)

    # -- ingest (subscribe this to the spine) --------------------------------
    def on_event(self, ev: Event) -> None:
        if not ev.mint:
            return
        now = ev.observed_at
        row = self.rows.get(ev.mint)
        if row is None:
            row = self.rows[ev.mint] = self._new_row(ev.mint, now)
        row["last_activity"] = max(row["last_activity"], now)
        row["sightings"] += 1
        if ev.source not in row["sources"]:
            row["sources"].append(ev.source)

        # provenance merge, field by field (§3)
        fields = row["fields"]
        for name, new in ev.fields.items():
            fields[name] = merge_field(fields.get(name), new)

        # re-promotion triggers (§4)
        if ev.kind in REPROMOTE_KINDS:
            self.promote(ev.mint, HOT, reason=ev.kind, now=now)
        self._note_overlap(row, ev.source, now)

    def _note_overlap(self, row: dict, source: str, now: float) -> None:
        rs = [(s, t) for s, t in row["recent_sources"]
              if now - t <= OVERLAP_WINDOW_S]
        rs.append((source, now))
        row["recent_sources"] = rs[-16:]
        if len({s for s, _ in rs}) >= OVERLAP_PROMOTE:
            self.promote(row["mint"], HOT, reason="source-overlap", now=now)

    # -- tiers ----------------------------------------------------------------
    def promote(self, mint: str, tier: str, reason: str = "",
                now: float | None = None) -> bool:
        row = self.rows.get(mint)
        if row is None:
            return False
        if TIER_ORDER[tier] < TIER_ORDER[row["tier"]]:
            row["tier"] = tier
            row["last_activity"] = now or time.time()
            row["promoted_reason"] = reason
            self.promotions += 1
            return True
        return False

    def tick(self, now: float | None = None) -> int:
        """Age tiers by inactivity. Rows demote; they NEVER delete (§0/§4)."""
        now = now or time.time()
        demoted = 0
        for row in self.rows.values():
            idle = now - row["last_activity"]
            # target tier from idle time directly, so one tick after a long
            # outage converges instead of stepping once per call
            if idle > COLD_IDLE_S:
                target = ARCHIVE
            elif idle > WARM_IDLE_S:
                target = COLD
            elif idle > HOT_IDLE_S:
                target = WARM
            else:
                continue
            if TIER_ORDER[target] > TIER_ORDER[row["tier"]]:
                row["tier"] = target
                demoted += 1
        self.demotions += demoted
        return demoted

    def by_tier(self, tier: str) -> list[str]:
        return [m for m, r in self.rows.items() if r["tier"] == tier]

    # -- token-level blocks (the EVA fix, §4) ----------------------------------
    def block(self, mint: str, reason: str, now: float | None = None) -> None:
        row = self.rows.get(mint)
        if row is None:
            row = self.rows[mint] = self._new_row(mint, now or time.time())
        row["blocked"] = {"reason": reason, "at": now or time.time()}

    def is_blocked(self, mint: str) -> str | None:
        row = self.rows.get(mint)
        if row and row["blocked"]:
            return row["blocked"]["reason"]
        return None

    # -- reads for the brain ----------------------------------------------------
    def field(self, mint: str, name: str):
        row = self.rows.get(mint)
        if not row:
            return None
        f = row["fields"].get(name)
        return f.value if f else None

    def staleness(self, mint: str, name: str, now: float | None = None):
        """Seconds since this field was observed — staleness is explicit,
        never a stall (§7)."""
        row = self.rows.get(mint)
        f = row["fields"].get(name) if row else None
        if f is None:
            return None
        return (now or time.time()) - f.seen_at

    def rich_fields(self, mint: str, now: float | None = None) -> dict:
        """Latest merged value per field with provenance and staleness — the
        read path for "latest rich fields for mint X". RECORD-ONLY consumers:
        nothing may gate or size on these until the ledger judges them."""
        row = self.rows.get(mint)
        if not row:
            return {}
        now = now or time.time()
        return {name: {"value": f.value, "source": f.source,
                       "seen_at": f.seen_at, "staleness_s": now - f.seen_at}
                for name, f in row["fields"].items()}

    # -- persistence (atomic snapshot; §6) ---------------------------------------
    def save(self, path: str) -> None:
        tmp = path + ".tmp"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            for row in self.rows.values():
                d = dict(row)
                d["fields"] = {k: f.to_dict() for k, f in row["fields"].items()}
                fh.write(json.dumps(d, separators=(",", ":"), default=str) + "\n")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str) -> "TokenBook":
        book = cls()
        if not os.path.exists(path):
            return book
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue  # torn tail — snapshot is advisory, journal is truth
                d["fields"] = {k: Field.from_dict(v)
                               for k, v in (d.get("fields") or {}).items()}
                d["recent_sources"] = [tuple(x) for x in
                                       d.get("recent_sources") or []]
                book.rows[d["mint"]] = d
        return book

    def stats(self) -> dict:
        tiers = {HOT: 0, WARM: 0, COLD: 0, ARCHIVE: 0}
        blocked = 0
        for r in self.rows.values():
            tiers[r["tier"]] += 1
            blocked += 1 if r["blocked"] else 0
        return {"mints": len(self.rows), "tiers": tiers, "blocked": blocked,
                "promotions": self.promotions, "demotions": self.demotions}
