"""Pricing era 3: paper entries book exact-size Jupiter quote output."""
import asyncio
import json
import os
import time

import pytest

from memehound.models import SOL_MINT, Token
from memehound.jupiter_priority import DEVELOPER
from memehound.trader import Trader, TraderStateStatus


MINT = "EXACTQUOTE11111111111111111111111111111111111"
pytestmark = pytest.mark.real_paper_entry_quote


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def tok(*, price=1.0, decimals=6):
    return Token(
        mint=MINT, symbol="EXACT", price_usd=price,
        liquidity_usd=50_000, vol_m5=10_000, score=80.0, safety=80,
        momentum=70, verdict="green", roundtrip_pct=98.0,
        decimals=decimals, mint_renounced=True, freeze_renounced=True,
        seen_at=time.time(),
    )


def ledger_rows(trader, kind=None):
    path = os.path.join(trader.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle]
    return [row for row in rows if kind is None or row.get("kind") == kind]


def test_paper_open_books_exact_quote_output_not_price_v3(
        cfg, monkeypatch):
    price_calls = []
    quote_calls = []

    async def price_v3(mints, **kwargs):
        price_calls.append((list(mints), kwargs))
        return {MINT: 0.95}

    async def quote(in_mint, out_mint, amount_raw, slippage_bps=250,
                    **kwargs):
        quote_calls.append((in_mint, out_mint, amount_raw, slippage_bps,
                            kwargs))
        return {
            "inAmount": str(amount_raw),
            "outAmount": "12345678",
            "priceImpactPct": "0.0123",
            "contextSlot": 123456,
            "timeTaken": 0.004,
            "routePlan": [
                {"swapInfo": {"label": "Raydium CLMM"}},
                {"swapInfo": {"label": "Meteora DLMM"}},
            ],
        }

    monkeypatch.setattr("memehound.trader.S.jup_prices", price_v3)
    monkeypatch.setattr("memehound.trader.S.jup_quote", quote)
    trader = Trader(cfg, cfg.data_dir)

    assert run(trader.open(tok(), 0.123, "test", "", 80.0))

    pos = trader.positions[MINT]
    expected_qty = 12.345678
    expected_usd = 0.123 * 80.0
    expected_entry = expected_usd / expected_qty
    assert pos.qty == expected_qty
    assert pos.sol_in == 0.123
    assert pos.usd_in == expected_usd
    assert pos.entry_price == expected_entry
    assert pos.entry_price != 0.95 * (1 + cfg.copy.sim_haircut_pct / 100)
    assert pos.feed_price == 1.0
    assert pos.price_src == "jupiter-exact-quote"

    assert len(price_calls) == 1
    assert len(quote_calls) == 1
    in_mint, out_mint, amount_raw, slippage_bps, kwargs = quote_calls[0]
    assert (in_mint, out_mint) == (SOL_MINT, MINT)
    assert amount_raw == 123_000_000
    assert slippage_bps == cfg.copy.slippage_bps
    assert kwargs["lane"] == DEVELOPER
    assert kwargs["priority"] == "actual_trade"
    assert kwargs["outcome"] == {}

    quote_evidence = pos.evidence["entry_quote"]
    assert pos.evidence["entry_pricing_era"] == 3
    assert quote_evidence["source"] == "jupiter-swap-v1-quote"
    assert quote_evidence["requested_in_raw"] == 123_000_000
    assert quote_evidence["requested_sol"] == 0.123
    assert quote_evidence["out_amount_raw"] == 12_345_678
    assert quote_evidence["out_decimals"] == 6
    assert quote_evidence["price_impact_pct"] == "0.0123"
    assert quote_evidence["route_labels"] == [
        "Raydium CLMM", "Meteora DLMM"]
    assert quote_evidence["context_slot"] == 123456
    assert quote_evidence["time_taken"] == 0.004
    assert abs(quote_evidence["quoted_at"] - time.time()) < 2.0

    row = ledger_rows(trader, "open")[-1]
    assert row["pricing_era"] == 3
    assert row["entry_pricing_era"] == 3
    assert row["price_src"] == "jupiter-exact-quote"
    assert row["entry_quote"] == quote_evidence
    assert row["qty"] == expected_qty
    assert row["price"] == expected_entry


def test_paper_open_books_network_and_priority_fee_in_basis(cfg, monkeypatch):
    # `paper_fee_simulate` is OFF in the shipped config (the probe cannot
    # succeed for an unfunded payer — 28/28 live failures). This test is
    # about the OTHER branch: when a build DOES come back, its fee is what
    # gets booked. It therefore opts the probe on explicitly.
    cfg._d["fees"]["paper_network_fees"] = True
    cfg._d["fees"]["paper_fee_simulate"] = True
    cfg._d["fees"]["paper_fee_payer"] = "FeePayer111111111111111111111111111111111"
    cfg._d["fees"]["paper_base_fee_lamports"] = 5_000
    cfg._d["fees"]["paper_priority_fee_fallback_lamports"] = 100_000

    async def price_v3(mints, **_kwargs):
        return {mint: 1.0 for mint in mints}

    async def quote(_in, _out, raw, _slippage=250, **_kwargs):
        return {"inAmount": str(raw), "outAmount": "10000000"}

    async def swap(body):
        assert body["userPublicKey"].startswith("FeePayer")
        return {"swapTransaction": "unsigned-base64-transaction",
                "prioritizationFeeLamports": 100_000,
                "computeUnitLimit": 1_400_000,
                "simulationError": None}

    monkeypatch.setattr("memehound.trader.S.jup_prices", price_v3)
    monkeypatch.setattr("memehound.trader.S.jup_quote", quote)
    monkeypatch.setattr("memehound.trader.S.jup_swap", swap)
    trader = Trader(cfg, cfg.data_dir)

    assert run(trader.open(tok(), 0.1, "test", "", 80.0))

    pos = trader.positions[MINT]
    assert pos.sol_in == pytest.approx(0.100105)
    assert pos.usd_in == pytest.approx(0.100105 * 80.0)
    assert pos.entry_price == pytest.approx(pos.usd_in / pos.qty)
    fee = pos.evidence["entry_quote"]["network_fee"]
    assert fee["base_fee_lamports"] == 5_000
    assert fee["priority_fee_lamports"] == 100_000
    assert fee["total_fee_lamports"] == 105_000
    assert fee["source"] == "jupiter-swap-build"


def test_paper_open_without_exact_quote_books_nothing(cfg, monkeypatch):
    async def price_v3(mints, **_kwargs):
        return {mint: 1.0 for mint in mints}

    async def no_quote(*_args, **kwargs):
        kwargs["outcome"]["kind"] = "server_error"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_prices", price_v3)
    monkeypatch.setattr("memehound.trader.S.jup_quote", no_quote)
    trader = Trader(cfg, cfg.data_dir)

    assert not run(trader.open(tok(), 0.1, "test", "", 80.0))
    assert not trader.positions
    assert trader.day_spent_sol == 0.0
    assert trader.overall_spent_sol == 0.0
    assert ledger_rows(trader, "open") == []


@pytest.mark.parametrize("payload", [
    {},
    {"inAmount": "100000000"},
    {"outAmount": "8000000"},
    {"inAmount": "99999999", "outAmount": "8000000"},
    {"inAmount": True, "outAmount": "8000000"},
    {"inAmount": "100000000", "outAmount": True},
    {"inAmount": "100000000", "outAmount": 0},
    {"inAmount": "100000000", "outAmount": -1},
    {"inAmount": "100000000", "outAmount": "0"},
    {"inAmount": "100000000", "outAmount": "not-an-integer"},
    {"inAmount": "100000000", "outAmount": 2 ** 64},
])
def test_paper_open_rejects_malformed_or_wrong_size_quote(
        cfg, monkeypatch, payload):
    async def price_v3(mints, **_kwargs):
        return {mint: 1.0 for mint in mints}

    async def malformed_quote(*_args, **_kwargs):
        return payload

    monkeypatch.setattr("memehound.trader.S.jup_prices", price_v3)
    monkeypatch.setattr("memehound.trader.S.jup_quote", malformed_quote)
    trader = Trader(cfg, cfg.data_dir)

    assert not run(trader.open(tok(), 0.1, "test", "", 80.0))
    assert not trader.positions
    assert trader.day_spent_sol == 0.0
    assert trader.overall_spent_sol == 0.0
    assert ledger_rows(trader, "open") == []


def test_live_open_stays_chain_fill_based_and_skips_paper_quote(
        cfg, monkeypatch):
    async def price_v3(mints, **_kwargs):
        return {mint: 0.95 for mint in mints}

    async def paper_quote_must_not_run(*_args, **_kwargs):
        raise AssertionError("Trader paper quote ran for a live entry")

    class Executor:
        async def buy(self, _tok, _sol):
            return True, "sig", {"qty": 100.0, "sol": 0.09, "src": "chain"}

    monkeypatch.setattr("memehound.trader.S.jup_prices", price_v3)
    monkeypatch.setattr("memehound.trader.S.jup_quote", paper_quote_must_not_run)
    trader = Trader(cfg, cfg.data_dir, executor=Executor())

    assert run(trader.open(tok(), 0.1, "test", "", 80.0))
    pos = trader.positions[MINT]
    assert pos.qty == 100.0
    assert pos.sol_in == 0.09
    assert abs(pos.usd_in - 7.2) < 1e-12
    assert abs(pos.entry_price - 0.072) < 1e-12
    assert pos.price_src == "live-fill"
    assert "entry_quote" not in pos.evidence
    assert "entry_pricing_era" not in pos.evidence
    row = ledger_rows(trader, "open")[-1]
    assert row["pricing_era"] == 2
    assert "entry_pricing_era" not in row


def test_pre_pricing_era_state_still_loads(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    old_position = {
        "mint": MINT,
        "symbol": "OLD",
        "entry_price": 1.0,
        "qty": 8.0,
        "sol_in": 0.1,
        "usd_in": 8.0,
        "opened": time.time() - 86400,
        "reason": "copy:OLD",
    }
    with open(os.path.join(cfg.data_dir, "trader_state.json"), "w",
              encoding="utf-8") as handle:
        json.dump({"positions": {MINT: old_position}, "closed": []}, handle)

    trader = Trader(cfg, cfg.data_dir, persist=False)

    assert trader.state_load.status is TraderStateStatus.VALID
    loaded = trader.positions[MINT]
    assert loaded.feed_price == 0.0
    assert loaded.price_src == ""
    assert loaded.evidence == {}
