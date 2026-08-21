"""The spine event contract: one normalized shape for every ear.

Fields carry provenance so a stale or low-trust source can never silently
overwrite a fresher, more trusted one (the WYNN rule, architecture §3).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field as dc_field

# Baseline trust per source. Chain truth > indexed APIs > parsed alert text.
# Tune with ledger evidence, not vibes.
SOURCE_CONFIDENCE = {
    "chain": 1.0,
    "own_ws": 1.0,
    "helius_tape": 0.95,
    "pumpportal": 0.9,
    "jupiter": 0.9,
    "dexscreener": 0.8,
    "gecko": 0.8,
    "rugcheck": 0.7,
    "birdeye": 0.65,
    "gmgn_cli": 0.6,
    "cielo": 0.5,
    "gmgn_tg": 0.4,
    "x_bridge": 0.35,
}
DEFAULT_CONFIDENCE = 0.3

# A lower-trust value may replace a higher-trust incumbent only when the
# incumbent is at least this much staler than the challenger.
STALE_AFTER_S = 300.0


@dataclass
class Field:
    """One provenance-tagged field value."""
    value: object
    source: str
    seen_at: float
    confidence: float | None = None

    def __post_init__(self):
        if self.confidence is None:
            self.confidence = SOURCE_CONFIDENCE.get(self.source, DEFAULT_CONFIDENCE)

    def to_dict(self) -> dict:
        return {"value": self.value, "source": self.source,
                "seen_at": self.seen_at, "confidence": self.confidence}

    @classmethod
    def from_dict(cls, d: dict) -> "Field":
        return cls(value=d.get("value"), source=d.get("source", "?"),
                   seen_at=float(d.get("seen_at", 0.0)),
                   confidence=d.get("confidence"))


def merge_field(cur: Field | None, new: Field | None) -> Field | None:
    """Provenance merge (§3): higher confidence wins; ties go to the fresher
    observation; a lower-confidence challenger wins only over an incumbent
    stale by more than STALE_AFTER_S."""
    if cur is None:
        return new
    if new is None:
        return cur
    if new.confidence > cur.confidence:
        return new
    if new.confidence == cur.confidence:
        return new if new.seen_at >= cur.seen_at else cur
    if new.seen_at - cur.seen_at > STALE_AFTER_S:
        return new
    return cur


@dataclass
class Event:
    """One normalized observation from any ear."""
    kind: str
    source: str
    observed_at: float
    source_time: float | None = None   # upstream's own timestamp when known
    mint: str | None = None
    wallet: str | None = None
    sig: str | None = None
    fields: dict = dc_field(default_factory=dict)   # name -> Field
    payload: dict = dc_field(default_factory=dict)  # raw extras, replay only

    # -- identity ---------------------------------------------------------
    @property
    def subject(self) -> str:
        return self.sig or self.mint or self.wallet or "?"

    def dedup_key(self, bucket_s: float = 2.0) -> tuple:
        """Same real-world happening seen by two ears must collide. A sig is
        globally unique; without one we bucket time so near-simultaneous
        reports of the same (kind, subject) coalesce."""
        if self.sig:
            # One transaction may contain activity for two independently
            # watched wallets. Collapse cross-feed replays of the same wallet,
            # but preserve the two wallet votes.
            return ((self.kind, self.sig, self.wallet) if self.wallet
                    else (self.kind, self.sig))
        t = self.source_time if self.source_time is not None else self.observed_at
        return (self.kind, self.subject, int(t / bucket_s))

    @property
    def lag_s(self) -> float | None:
        """How far behind its upstream event this observation arrived."""
        if self.source_time is None:
            return None
        return max(0.0, self.observed_at - self.source_time)

    # -- (de)serialization -------------------------------------------------
    def to_json(self) -> str:
        d = {"kind": self.kind, "source": self.source,
             "observed_at": self.observed_at, "source_time": self.source_time,
             "mint": self.mint, "wallet": self.wallet, "sig": self.sig,
             "fields": {k: f.to_dict() for k, f in self.fields.items()},
             "payload": self.payload}
        return json.dumps(d, separators=(",", ":"), default=str)

    @classmethod
    def from_json(cls, line: str) -> "Event":
        d = json.loads(line)
        return cls(kind=d["kind"], source=d["source"],
                   observed_at=float(d["observed_at"]),
                   source_time=d.get("source_time"),
                   mint=d.get("mint"), wallet=d.get("wallet"), sig=d.get("sig"),
                   fields={k: Field.from_dict(v)
                           for k, v in (d.get("fields") or {}).items()},
                   payload=d.get("payload") or {})


def make_fields(source: str, seen_at: float | None = None, **values) -> dict:
    """Convenience: build a provenance-tagged fields dict from plain values."""
    ts = time.time() if seen_at is None else seen_at
    return {k: Field(value=v, source=source, seen_at=ts)
            for k, v in values.items() if v is not None}
