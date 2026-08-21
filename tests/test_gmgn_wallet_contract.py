import json

import pytest

from memehound.gmgn_wallet_contract import (
    SOL_QUOTES,
    normalize_trade,
    to_vote,
)
from memehound.models import WalletEvent


WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def _row(**overrides):
    row = {
        "event_type": "buy",
        "quote_address": WSOL,
        "quote_amount": "2.5",
        "raw_json": None,
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    "kind", ["burn", "launch", "claim_fee", "add", "remove", "", None, "wat"])
def test_non_trade_kinds_are_rejected(kind):
    assert normalize_trade(_row(event_type=kind)) is None
    assert to_vote(_row(event_type=kind)) is None


@pytest.mark.parametrize("event_type, side", [("buy", "BUY"), ("sell", "SELL")])
def test_vote_is_literal_and_size_blind_for_every_quote_currency(event_type, side):
    assert to_vote(_row(
        event_type=event_type,
        quote_address=USDC,
        quote_amount="999999999",
    )) == {"side": side}


def test_wallet_event_preserves_observed_provider_lag():
    event = WalletEvent(
        wallet="W", side="BUY", mint="M", token_amount=0.0,
        sol_amount=0.0, sig="S", ts=1000.0, source="gmgn_feed",
        source_lag_s=12.5,
    )

    assert event.as_dict()["source_lag_s"] == 12.5


def test_sol_quote_is_auditable_but_non_sol_is_size_blind():
    sol = normalize_trade(_row(event_type="buy", quote_address=WSOL, quote_amount="2.5"))
    usdc = normalize_trade(_row(event_type="sell", quote_address=USDC, quote_amount="125"))

    assert (sol.side, sol.quote_amount, sol.sol_amount) == ("BUY", 2.5, 2.5)
    assert (usdc.side, usdc.quote_amount, usdc.sol_amount) == ("SELL", 125.0, None)


@pytest.mark.parametrize("quote", sorted(SOL_QUOTES))
def test_every_allowlisted_sol_quote_preserves_observed_amount(quote):
    trade = normalize_trade(_row(quote_address=quote, quote_amount=3))

    assert trade.quote_address == quote
    assert trade.quote_amount == 3.0
    assert trade.sol_amount == 3.0


def test_promoted_quote_address_wins_over_raw_json_fallback():
    trade = normalize_trade(_row(
        quote_address=USDC,
        raw_json=json.dumps({"quote_address": WSOL}),
    ))

    assert trade.quote_address == USDC
    assert trade.sol_amount is None


def test_raw_json_quote_address_is_used_when_promoted_column_is_empty():
    trade = normalize_trade(_row(
        quote_address="",
        raw_json=json.dumps({"quote_address": WSOL}),
    ))

    assert trade.quote_address == WSOL
    assert trade.sol_amount == 2.5


@pytest.mark.parametrize("raw_json", ["{", "[]", json.dumps({"quote_address": None})])
def test_malformed_or_nonobject_raw_json_has_no_quote_address(raw_json):
    trade = normalize_trade(_row(quote_address="", raw_json=raw_json))

    assert trade.quote_address == ""
    assert trade.sol_amount is None


@pytest.mark.parametrize(
    "amount", [None, "", "wat", float("nan"), float("inf"), float("-inf"), -1, "-0.1", True, False])
def test_invalid_quote_amount_never_produces_a_size(amount):
    trade = normalize_trade(_row(quote_amount=amount))

    assert trade.quote_amount is None
    assert trade.sol_amount is None


def test_unrepresentably_large_quote_amount_never_raises_or_produces_a_size():
    trade = normalize_trade(_row(quote_amount=10**10_000))

    assert trade.quote_amount is None
    assert trade.sol_amount is None
