from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class WalletSeed:
    address: str
    source: str
    label: str = ""
    score: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TransferEdge:
    sig: str
    slot: int | None
    block_time: int | None
    instruction_path: str
    edge_type: str
    src: str
    dst: str
    asset: str
    amount: float
    raw_amount: int | float | str | None
    source: str
    src_account: str | None = None
    dst_account: str | None = None
    confidence: float = 1.0
    is_relationship: bool = True
    relationship_reason: str = "direct-transfer"

    def as_dict(self) -> dict[str, Any]:
        return {
            "sig": self.sig,
            "slot": self.slot,
            "block_time": self.block_time,
            "instruction_path": self.instruction_path,
            "edge_type": self.edge_type,
            "src": self.src,
            "dst": self.dst,
            "asset": self.asset,
            "amount": self.amount,
            "raw_amount": self.raw_amount,
            "source": self.source,
            "src_account": self.src_account,
            "dst_account": self.dst_account,
            "confidence": self.confidence,
            "is_relationship": self.is_relationship,
            "relationship_reason": self.relationship_reason,
        }
