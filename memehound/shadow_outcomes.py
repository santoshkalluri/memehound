"""Explicit checkpoint outcomes for the shadow evidence ledger."""
from __future__ import annotations

import math
import time


CHECKPOINTS = {"p15": 900.0, "p60": 3600.0, "p240": 14400.0}
LIVE_MAX_LATE_S = 180.0
PENDING = "pending"
PRICED = "priced"
DEAD = "dead"
UNKNOWN = "unknown"
TERMINAL = {PRICED, DEAD, UNKNOWN}


def valid_dead_provenance(source, reason) -> bool:
    return source == "jupiter-route" and reason == "verified-no-route"


def finite_number(value) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def valid_price(value) -> float | None:
    value = finite_number(value)
    return value if value is not None and value > 0 else None


def normalize_mark(mark: dict) -> dict:
    outcomes = mark.get("outcomes")
    if not isinstance(outcomes, dict):
        outcomes = {}
        mark["outcomes"] = outcomes
    for key in CHECKPOINTS:
        meta = outcomes.get(key)
        if isinstance(meta, dict) and meta.get("status") in TERMINAL | {PENDING}:
            if meta["status"] == DEAD:
                if valid_dead_provenance(meta.get("source"),
                                         meta.get("reason")):
                    mark[key] = 0.0
                else:
                    outcomes[key] = {
                        "status": UNKNOWN,
                        "source": meta.get("source") or "legacy",
                        "observed_at": meta.get("observed_at", 0.0),
                        "reason": "unverified-dead",
                    }
                    mark[key] = None
            elif meta["status"] == PRICED:
                price = valid_price(mark.get(key))
                if price is None:
                    outcomes[key] = {"status": UNKNOWN, "source": "legacy",
                                     "observed_at": 0.0,
                                     "reason": "priced-without-valid-price"}
                    mark[key] = None
            else:
                mark[key] = None
            continue
        price = valid_price(mark.get(key))
        if price is not None:
            outcomes[key] = {"status": PRICED, "source": "legacy",
                             "observed_at": 0.0}
            mark[key] = price
        elif finite_number(mark.get(key)) == 0.0:
            outcomes[key] = {"status": UNKNOWN, "source": "legacy",
                             "observed_at": 0.0,
                             "reason": "unverified-zero"}
            mark[key] = None
        else:
            outcomes[key] = {"status": PENDING, "source": "",
                             "observed_at": 0.0}
            mark[key] = None
    return mark


def outcome_status(mark: dict, key: str) -> str:
    normalize_mark(mark)
    return mark["outcomes"][key]["status"]


def set_outcome(mark: dict, key: str, status: str, *, price=None,
                source: str, observed_at: float | None = None,
                reason: str = "") -> None:
    if key not in CHECKPOINTS or status not in TERMINAL:
        raise ValueError("invalid shadow checkpoint outcome")
    if status == DEAD and not valid_dead_provenance(source, reason):
        raise ValueError("dead outcome requires verified router provenance")
    normalize_mark(mark)
    if status == PRICED:
        value = valid_price(price)
        if value is None:
            raise ValueError("priced outcome requires a positive finite price")
        mark[key] = value
    elif status == DEAD:
        mark[key] = 0.0
    else:
        mark[key] = None
    meta = {"status": status, "source": source,
            "observed_at": time.time() if observed_at is None else observed_at}
    if reason:
        meta["reason"] = reason
    mark["outcomes"][key] = meta


def mark_terminal(mark: dict) -> bool:
    normalize_mark(mark)
    return all(outcome_status(mark, key) in TERMINAL for key in CHECKPOINTS)
