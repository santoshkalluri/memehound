"""Size-blind normalization for GMGN wallet trade events."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Mapping


SOL_QUOTES = {
    "So11111111111111111111111111111111111111111",
    "So11111111111111111111111111111111111111112",
}


@dataclass(frozen=True)
class NormalizedTrade:
    side: str
    quote_address: str
    quote_amount: float | None
    sol_amount: float | None


def finite_nonnegative_float(value: object) -> float | None:
    """Return a finite nonnegative numeric value without accepting booleans."""
    if isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(amount) or amount < 0:
        return None
    return amount


def fresh_timestamp(
    value: object, *, now: object, max_age_s: object,
) -> float | None:
    """Return a finite past timestamp inside the caller's freshness window."""
    timestamp = finite_nonnegative_float(value)
    observed_now = finite_nonnegative_float(now)
    max_age = finite_nonnegative_float(max_age_s)
    if (timestamp is None or timestamp <= 0 or observed_now is None
            or max_age is None):
        return None
    age = observed_now - timestamp
    if age < 0 or age > max_age:
        return None
    return timestamp


def resolve_quote_address(row: Mapping[str, object]) -> str:
    """Use the promoted quote address, falling back only to valid raw JSON."""
    quote_address = row.get("quote_address")
    if isinstance(quote_address, str) and quote_address:
        return quote_address

    raw_json = row.get("raw_json")
    if not isinstance(raw_json, (str, bytes, bytearray)):
        return ""
    try:
        raw = json.loads(raw_json)
    except (TypeError, ValueError, UnicodeDecodeError):
        return ""
    if not isinstance(raw, Mapping):
        return ""
    quote_address = raw.get("quote_address")
    return quote_address if isinstance(quote_address, str) else ""


def normalize_trade(row: Mapping[str, object]) -> NormalizedTrade | None:
    """Normalize literal GMGN buys and sells without inventing a SOL size."""
    event_type = str(row.get("event_type") or "").lower()
    if event_type not in {"buy", "sell"}:
        return None
    quote_address = resolve_quote_address(row)
    quote_amount = finite_nonnegative_float(row.get("quote_amount"))
    return NormalizedTrade(
        side=event_type.upper(),
        quote_address=quote_address,
        quote_amount=quote_amount,
        sol_amount=quote_amount if quote_address in SOL_QUOTES else None,
    )


def to_v1_wallet_trade(
    row: Mapping[str, object],
) -> dict[str, object] | None:
    """Return only literal SOL/WSOL trades accepted by the legacy v1 path."""
    trade = normalize_trade(row)
    if trade is None or trade.sol_amount is None:
        return None
    return {"side": trade.side, "sol_amount": trade.sol_amount}


def to_vote(row: Mapping[str, object]) -> dict[str, str] | None:
    """Return a literal trade side without trusting any provider-reported size."""
    trade = normalize_trade(row)
    if trade is None:
        return None
    return {"side": trade.side}
