"""Read-only linkage of existing route observations into Category 2.

Quotes are amount-specific; cached unit marks and descending-size probe
verdicts are not promises that the current whole position can be sold.
"""
from __future__ import annotations

import math


SOL_MINT = "So11111111111111111111111111111111111111112"
BAG_PROBE_FIELD = "category2_route_probe"
POSITION_QUOTE_FRESH_S = 5.0
ROUTE_MARK_FRESH_S = 60.0


def _positive(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def _raw(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not (0 < len(value) <= 20 and value.isascii() and value.isdigit()):
            return None
        value = int(value)
    if not isinstance(value, int) or not 0 < value <= 2 ** 64 - 1:
        return None
    return value


def _timing(value, now: float, fresh_s: float) -> dict:
    observed = _positive(value)
    if observed is not None and observed > now:
        observed = None
    age = now - observed if observed is not None else None
    return {"observed_at": observed, "provider_at": None, "age_s": age,
            "fresh_for_s": fresh_s,
            "fresh": age is not None and age <= fresh_s}


def _position_raw(pos) -> int | None:
    qty = _positive(getattr(pos, "qty", None))
    decimals = getattr(pos, "decimals", None)
    if (qty is None or isinstance(decimals, bool)
            or not isinstance(decimals, int) or not 0 <= decimals <= 255):
        return None
    # Match the existing rotation's sizing without calling a state-normalizer.
    scaled = qty * 10 ** decimals
    if not math.isfinite(scaled):
        return None
    return _raw(int(scaled))


def bag_probe_observation(verdict: str, price, observed_at) -> dict:
    """Detached completed probe history; callers publish after checkpoint."""
    status = (verdict if isinstance(verdict, str)
              and verdict in {"alive", "dead", "unknown"} else "unknown")
    px = _positive(price) if status == "alive" else None
    if status == "alive" and px is None:
        status = "unknown"
    return {"source": "trader-exit-route-probe", "status": status,
            "observed_at": _positive(observed_at), "provider_at": None,
            "price_usd": px, "amount_raw": None,
            "size_scope": "descending-ladder-size-unknown"}


def route_snapshot(trader, mint: str, now: float) -> dict:
    """Return JSON-safe scalars only; never fetch, mutate or infer no-route."""
    now = _positive(now)
    if now is None:
        return {}
    result = {}
    pos = (getattr(trader, "positions", None) or {}).get(mint)
    if pos is not None:
        primed = (getattr(trader, "_primed_route_quotes", None) or {}).get(mint)
        if isinstance(primed, (tuple, list)) and len(primed) == 3:
            amount = _raw(primed[0])
            if amount is not None:
                quote = primed[1] if isinstance(primed[1], dict) else {}
                out = _raw(quote.get("outAmount"))
                current = _position_raw(pos)
                row = {
                    "source": "jupiter-position-quote",
                    "status": "quoted" if out is not None else "unknown",
                    "amount_raw": amount, "out_amount_raw": out,
                    "output_mint": SOL_MINT, "current_amount_raw": current,
                    "current_amount_matches": current == amount,
                    "size_scope": "requested-raw-amount",
                    **_timing(primed[2], now, POSITION_QUOTE_FRESH_S),
                }
                row["usable_for_current_amount"] = bool(
                    row["fresh"] and out is not None and current == amount)
                result["position_quote"] = row
        mark = (getattr(trader, "_route_px", None) or {}).get(mint)
        if isinstance(mark, (tuple, list)) and len(mark) == 2:
            price = _positive(mark[0])
            if price is not None:
                result["cached_route_mark"] = {
                    "source": "jupiter-route-mark-cache", "price_usd": price,
                    "amount_raw": None, "size_scope": "unknown",
                    **_timing(mark[1], now, ROUTE_MARK_FRESH_S),
                }

    bag = (getattr(trader, "micro_bags", None) or {}).get(mint)
    probe = bag.get(BAG_PROBE_FIELD) if isinstance(bag, dict) else None
    if isinstance(probe, dict):
        exits = getattr(getattr(trader, "cfg", None), "exits", None)
        minutes = _positive(getattr(exits, "bag_probe_interval_min", None))
        fresh_s = min((minutes or 10.0) * 60.0, 7200.0)
        row = {
            **bag_probe_observation(probe.get("status"),
                                    probe.get("price_usd"),
                                    probe.get("observed_at")),
            **_timing(probe.get("observed_at"), now, fresh_s),
        }
        latest = _positive(bag.get("probe_t"))
        recorded = _positive(probe.get("observed_at"))
        row["latest_probe_at"] = latest if latest and latest <= now else None
        # Journal replay may know a newer verdict than the last normal save's
        # observation. Keep the older history, but never call it current.
        row["superseded"] = bool(latest and recorded and latest > recorded)
        row["probe_timestamp_matches"] = bool(
            latest and recorded and latest == recorded)
        if not row["probe_timestamp_matches"]:
            row["fresh"] = False
        result["bag_probe"] = row
    return result
