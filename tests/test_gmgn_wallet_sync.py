"""GMGN wallet-trade -> WalletEvent injection: field mapping, freshness gate,
dust bar, and shared-seen dedup (mirrors App.gmgn_wallet_sync's loop body)."""
import time

from memehound.models import WalletEvent
from memehound.tracker import Tracker


def row_to_event(row, tracker, now, min_sol, fresh_s=120.0):
    """Faithful copy of the per-row logic in app.py:gmgn_wallet_sync. Returns a
    WalletEvent, or None if the row is filtered. Any change must mirror app.py."""
    rid, sig, wallet, etype, mint, sym, tamt, qamt, ts = row
    if not (sig and mint and ts) or (now - ts) > fresh_s:
        return None
    try:
        sol = float(qamt or 0)
    except (TypeError, ValueError):
        sol = 0.0
    side = "SELL" if str(etype).lower() == "sell" else "BUY"
    bar = min_sol if side == "BUY" else min_sol * 0.4
    if sol < bar:
        return None
    if tracker._mark_seen(sig):
        return None
    try:
        tamt_f = float(tamt or 0)
    except (TypeError, ValueError):
        tamt_f = 0.0
    return WalletEvent(wallet=wallet, side=side, mint=mint, token_amount=tamt_f,
                       sol_amount=sol, sig=sig, ts=float(ts), symbol=(sym or "?"))


def _row(sig="sig1", etype="buy", ts=None, qamt="1.5"):
    ts = ts if ts is not None else time.time()
    return (1, sig, "WALLETxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", etype,
            "MINTaddrxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "FOO", "1000", qamt, ts)


def test_field_mapping_buy():
    t = Tracker(None, None)
    ev = row_to_event(_row(etype="buy"), t, time.time(), 0.1)
    assert ev.side == "BUY"                     # uppercased for trader
    assert ev.mint == "MINTaddrxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    assert ev.sol_amount == 1.5 and ev.sig == "sig1" and ev.symbol == "FOO"


def test_sell_uppercased():
    t = Tracker(None, None)
    ev = row_to_event(_row(sig="s2", etype="sell"), t, time.time(), 0.0)
    assert ev.side == "SELL"


def test_stale_trade_skipped():
    t = Tracker(None, None)
    old = time.time() - 600     # 10 min old
    assert row_to_event(_row(sig="s3", ts=old), t, time.time(), 0.0) is None


def test_dust_bar():
    t = Tracker(None, None)
    # buy below min_sol -> filtered
    assert row_to_event(_row(sig="s4", etype="buy", qamt="0.05"), t, time.time(), 0.1) is None
    # sell uses 0.4x bar -> 0.05 passes when min_sol=0.1 (bar=0.04)
    assert row_to_event(_row(sig="s5", etype="sell", qamt="0.05"), t, time.time(), 0.1) is not None


def test_shared_seen_dedup():
    t = Tracker(None, None)
    r = _row(sig="dup")
    assert row_to_event(r, t, time.time(), 0.0) is not None   # first: emitted
    assert row_to_event(r, t, time.time(), 0.0) is None       # second: deduped
    # and the on-chain path would also skip it now
    assert t._mark_seen("dup") is True
