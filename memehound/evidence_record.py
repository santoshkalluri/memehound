"""Category 2G: the one record evidence assembly hands Category 3.

Shape only — no assembly, no scoring, no I/O. Category 2 will produce
exactly one of these per mint per generation; Category 3 consumes it and
decides reject / watch / attempt entry. Snapshot sections stay Mappings
on purpose: their keys are governed by the 2A matrix
(source_contract.FIELD_CONTRACTS), not re-declared here where they could
drift. EvidenceShadow produces these records; strategy consumption is separate.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


def _plain(value):
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, Mapping):
        return dict(value)
    return value


@dataclass(frozen=True)
class EvidenceRecord:
    mint: str
    market: Mapping          # canonical market snapshot
    security: Mapping        # authorities / rugcheck / gmgn security
    sellability: Mapping     # route truth: roundtrip, executable marks
    flow: Mapping            # transaction-flow evidence (tape/gecko)
    social: Mapping          # wallet/KOL/X/AG context
    conflicts: tuple         # retained source conflicts, bounded upstream
    freshness: Mapping       # field -> state/age at assembly time
    score: float
    verdict: str
    rank: int
    reasons: tuple
    generation: int
    provenance: Mapping = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "mint": self.mint,
            "market": dict(self.market),
            "security": dict(self.security),
            "sellability": dict(self.sellability),
            "flow": dict(self.flow),
            "social": dict(self.social),
            "conflicts": [_plain(conflict) for conflict in self.conflicts],
            "freshness": dict(self.freshness),
            "score": self.score,
            "verdict": self.verdict,
            "rank": self.rank,
            "reasons": list(self.reasons),
            "generation": self.generation,
            "provenance": dict(self.provenance),
        }
