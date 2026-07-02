"""Tape forensics: is this pump organic or manufactured?

Wash operators can fake everything the other checks look at — authorities
renounced, holders distributed, sellable, volume accelerating — because those
are exactly the signals they know buyers screen for. What they cannot cheaply
fake is the *statistical fingerprint* of a real crowd:

  breadth — real pumps recruit new wallets; wash tape recycles a few
  sizing  — humans are heavy-tailed and messy; bots repeat exact amounts
  timing  — real arrivals are Poisson-bursty; bots are metronomic
  churn   — real buyers mostly hold early; operators ping-pong their own bags

Each axis scores 0..1 organic-ness; the composite is 0..100. None means "not
enough tape to judge" — unknown is never treated as guilty.
"""
from __future__ import annotations

from collections import Counter

MIN_TRADES = 20          # below this the fingerprint is noise
MIN_BUYS = 8
W_BREADTH, W_SIZING, W_TIMING, W_CHURN = 0.30, 0.25, 0.20, 0.25


def _cv(values: list[float]) -> float:
    """Coefficient of variation: std/mean. 0 = perfectly uniform."""
    n = len(values)
    mean = sum(values) / n
    if mean <= 0:
        return 0.0
    var = sum((v - mean) ** 2 for v in values) / n
    return var ** 0.5 / mean


def analyze(trades: list[dict]) -> dict | None:
    """trades: [{wallet, side buy|sell, usd, amt, ts}] newest or oldest first.

    Returns {"organic": 0..100, ...sub-metrics} or None when the tape is too
    thin to fingerprint.
    """
    buys = [t for t in trades if t.get("side") == "buy" and t.get("usd", 0) > 0]
    sells = [t for t in trades if t.get("side") == "sell" and t.get("usd", 0) > 0]
    if len(buys) + len(sells) < MIN_TRADES or len(buys) < MIN_BUYS:
        return None

    # breadth: unique buyers / buys. A real crowd approaches 1; five wallets
    # painting a hundred candles approaches 0.
    buyers = [t["wallet"] for t in buys if t.get("wallet")]
    breadth = len(set(buyers)) / len(buyers) if buyers else 0.0
    s_breadth = min(1.0, breadth / 0.6)

    # sizing: exact-repeat detection on the SOL-in leg (identical bot buys
    # stay identical there even while the USD print drifts with price) +
    # heavy-tailedness of the USD sizes
    amts = [round(t.get("amt", 0.0), 6) for t in buys if t.get("amt")]
    dup_frac = 0.0
    if amts:
        rep = Counter(amts)
        dup_frac = sum(n for n in rep.values() if n >= 3) / len(amts)
    usd = [t["usd"] for t in buys]
    s_sizing = 0.5 * (1.0 - min(1.0, dup_frac / 0.5)) \
        + 0.5 * min(1.0, _cv(usd) / 0.9)

    # timing: inter-trade gap CV across the whole tape. Poisson arrivals sit
    # near 1, metronomes near 0. Bursty (>1) is human and fine.
    ts = sorted(t["ts"] for t in trades if t.get("ts"))
    gaps = [b - a for a, b in zip(ts, ts[1:])]
    s_timing = 0.5                                     # too short to judge
    if len(gaps) >= 10 and ts[-1] - ts[0] >= 60:
        s_timing = min(1.0, _cv(gaps) / 0.8)

    # churn: share of buy volume from wallets that also sold in-window —
    # operators recycling their own bag to paint volume
    sellers = {t["wallet"] for t in sells if t.get("wallet")}
    total = sum(usd)
    pingpong = (sum(t["usd"] for t in buys if t.get("wallet") in sellers)
                / total if total else 0.0)
    s_churn = 1.0 - min(1.0, pingpong / 0.5)

    organic = 100.0 * (W_BREADTH * s_breadth + W_SIZING * s_sizing
                       + W_TIMING * s_timing + W_CHURN * s_churn)
    return {"organic": round(organic, 1), "breadth": round(breadth, 3),
            "dup_frac": round(dup_frac, 3), "size_cv": round(_cv(usd), 2),
            "gap_cv": round(_cv(gaps), 2) if gaps else 0.0,
            "pingpong": round(pingpong, 3), "n": len(trades)}
