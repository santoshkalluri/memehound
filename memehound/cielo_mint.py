"""Recover the coin address a Cielo alert never sends.

Cielo's Telegram alerts carry the wallet, the side, the amounts, the ticker and
the market cap -- but **never the mint**. MEASURED 2026-08-03: 3,441 alerts
examined, zero contained a base58 address anywhere in their text. Without a mint
an alert can only say "this wallet is alive"; it cannot say what was bought, so
it can never contribute to "three tracked wallets just bought the same coin",
and it is invisible to any per-coin analysis.

The address is recoverable because the bot has already seen the coin. An alert
pins down a ticker, a market cap and a moment, and the audit log records the
same three things for every coin it scans. Match on all three.

**This only became possible on 2026-08-03.** Until then `AuditTrail` stripped the
valuation off deduped rows, so 9 of 30,000 recent rows carried a price and the
market cap could not discriminate at all. MEASURED once that was fixed: ticker +
market cap within 2x + a 30-minute window identifies the coin **uniquely 82% of
the time**, two candidates a further 8%.

Deliberately conservative: an ambiguous match returns nothing. A wrong mint is
far worse than a missing one -- it would attribute a wallet's trade to a coin it
never touched, and every downstream count would inherit the error.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

# Half/double the reported cap. Cielo's figure and ours are sampled seconds or
# minutes apart on an asset that moves fast; anything tighter starts rejecting
# correct matches, anything looser starts admitting different coins.
MCAP_TOLERANCE = 2.0
# Widened from 30 min after the first live alert MEASURED it too tight: Cielo's
# BULLE alert found 0 candidates at +/-30min, 1 at +/-6h. The gap is not delivery
# lag -- it is that our radar logs a coin when IT first sees it, while a tracked
# wallet may buy hours before or after. The market-cap filter is what prevents a
# wrong answer, so the window can be generous; ambiguity is declined, not guessed.
WINDOW_S = 21600.0
# Rows are only worth reading back this far; older ones cannot be in-window.
MAX_LOOKBACK_S = 7200.0


def _valuation(payload_json: str | None) -> float | None:
    """Market cap from a row's OWN evidence, never a recursive walk.

    Payloads nest another coin's numbers under `token` on some stages; a walk
    picks those up and silently attributes them to the wrong mint.
    """
    if not payload_json:
        return None
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return None
    evidence = payload.get("evidence")
    if not isinstance(evidence, dict):
        return None
    for name in ("fdv", "market_cap_usd"):
        value = evidence.get(name)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return float(value)
    return None


def resolve_mint(db_path: str | Path, symbol: str | None,
                 market_cap_usd: float | None, observed_at: float | None,
                 *, window_s: float = WINDOW_S,
                 tolerance: float = MCAP_TOLERANCE,
                 max_lookback_s: float | None = MAX_LOOKBACK_S,
                 ) -> tuple[str | None, str]:
    """(mint, reason). `mint` is None unless exactly one candidate survives.

    Returns the reason either way so a miss is diagnosable rather than silent --
    "no-symbol", "no-mcap", "no-candidates" and "ambiguous" are different
    problems with different fixes.
    """
    if not symbol:
        return None, "no-symbol"
    if not market_cap_usd or market_cap_usd <= 0:
        return None, "no-mcap"
    at = float(observed_at or time.time())
    # Live path skips ancient alerts (the log will not reach back that far
    # anyway). Replay/backfill passes None: the window filter below is what
    # actually bounds the query, and correctness does not depend on this.
    if max_lookback_s is not None and time.time() - at > max_lookback_s:
        return None, "too-old"
    path = Path(db_path)
    if not path.exists():
        return None, "no-db"
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        con.execute("PRAGMA query_only=1")
    except sqlite3.Error:
        return None, "db-error"
    try:
        rows = con.execute(
            "SELECT mint, payload_json FROM events "
            "WHERE UPPER(symbol) = ? AND t BETWEEN ? AND ? AND mint IS NOT NULL",
            (str(symbol).upper(), at - window_s, at + window_s),
        ).fetchall()
    except sqlite3.Error:
        return None, "db-error"
    finally:
        con.close()
    if not rows:
        return None, "no-candidates"
    lo, hi = float(market_cap_usd) / tolerance, float(market_cap_usd) * tolerance
    candidates: set[str] = set()
    unpriced: set[str] = set()
    for mint, payload_json in rows:
        value = _valuation(payload_json)
        if value is None:
            unpriced.add(str(mint))
            continue
        if lo <= value <= hi:
            candidates.add(str(mint))
    if len(candidates) == 1:
        return candidates.pop(), "matched"
    if candidates:
        return None, f"ambiguous:{len(candidates)}"
    # Nothing priced in range. A single unpriced candidate is NOT accepted:
    # without a valuation the ticker alone decided it, and MEASURED 2026-08-03
    # 39% of tickers are shared by 2+ coins (CATE alone by 393).
    if unpriced:
        return None, f"unpriced:{len(unpriced)}"
    return None, "no-candidates"
