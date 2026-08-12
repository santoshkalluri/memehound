"""Fail-closed normalization for the disabled direct GMGN v1 consumer."""

import pytest

from memehound.gmgn_wallet_contract import to_v1_wallet_trade


WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def _row(**overrides):
    row = {
        "event_type": "buy",
        "quote_address": WSOL,
        "quote_amount": "1.25",
    }
    row.update(overrides)
    return row


def test_v1_rejects_non_sol_and_non_trade_rows():
    assert to_v1_wallet_trade(_row(event_type="burn")) is None
    assert to_v1_wallet_trade(_row(quote_address=USDC)) is None


@pytest.mark.parametrize("event_type, side", [("buy", "BUY"), ("sell", "SELL")])
def test_v1_accepts_literal_sol_trades(event_type, side):
    out = to_v1_wallet_trade(_row(event_type=event_type))

    assert out == {"side": side, "sol_amount": 1.25}


@pytest.mark.parametrize(
    "quote_amount",
    [None, "", "not-a-number", -1, float("nan"), float("inf"), True],
)
def test_v1_rejects_missing_or_invalid_sol_amount(quote_amount):
    assert to_v1_wallet_trade(_row(quote_amount=quote_amount)) is None


def test_v1_normalization_never_fetches_rpc_or_jupiter(monkeypatch):
    calls = []

    async def record_call(*args, **kwargs):
        calls.append((args, kwargs))
        return None

    monkeypatch.setattr("memehound.rpc.Rpc.call", record_call)
    monkeypatch.setattr("memehound.sources.jup_prices", record_call)
    monkeypatch.setattr("memehound.sources.sol_price", record_call)

    assert to_v1_wallet_trade(_row()) == {
        "side": "BUY",
        "sol_amount": 1.25,
    }
    assert calls == []
