"""Priority-fee calibration: Helius getPriorityFeeEstimate on paper fills.

Live fills will one day pay a real priority fee; recording the RECOMMENDED
fee on every paper open/close builds the calibration series now, for free
(1 credit/call on the existing paid key, verified
https://www.helius.dev/docs/priority-fee-api — see
docs/data-source-research-2026-07-11.md). A 30s cache means a burst of
fills costs one credit, and a probe failure is a None in the ledger row,
never a stalled fill.
"""
from __future__ import annotations

import time

# fills route through Jupiter; the recommended fee for accounts writing
# through the aggregator is what a live fill would actually bid
JUPITER_V6_PROGRAM = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"


class PriorityFees:
    """30s-cached getPriorityFeeEstimate (recommended level, micro-lamports
    per compute unit). Failures are cached too — a dead endpoint must not
    add a probe to every fill."""

    def __init__(self, rpc, ttl_s: float = 30.0,
                 account: str = JUPITER_V6_PROGRAM):
        self.rpc = rpc
        self.ttl_s = max(1.0, float(ttl_s))
        self.account = account
        self.calls = 0
        self._at = 0.0
        self._value: float | None = None

    async def recommended(self, now: float | None = None) -> float | None:
        now = time.time() if now is None else now
        if now - self._at < self.ttl_s:
            return self._value
        self._at = now                    # set BEFORE the await: concurrent
        self.calls += 1                   # fills ride one probe, not N
        value = None
        try:
            res = await self.rpc.call(
                "getPriorityFeeEstimate",
                [{"accountKeys": [self.account],
                  "options": {"recommended": True}}])
            if isinstance(res, dict):
                raw = res.get("priorityFeeEstimate")
                if isinstance(raw, (int, float)):
                    value = float(raw)
        except Exception:
            value = None
        self._value = value
        return value

    def stats(self) -> dict:
        return {"calls": self.calls, "last": self._value,
                "age_s": round(time.time() - self._at, 1) if self._at else None}
