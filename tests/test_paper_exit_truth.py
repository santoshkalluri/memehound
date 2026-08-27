"""Pricing era 3: PAPER exits book exact-size Jupiter route truth."""
import asyncio
import inspect
import json
import os
import time
from decimal import Decimal, ROUND_DOWN

import pytest

from memehound.models import Position, SOL_MINT, USDC_MINT, Token
from memehound.trader import PaperExitKind, Trader


MINT = "EXITTRUTH111111111111111111111111111111111111"
pytestmark = pytest.mark.real_paper_exit_quote


def run(coro):
    return asyncio.run(coro)


def token(*, decimals=6, liquidity=100_000):
    return Token(
        mint=MINT, symbol="EXIT", price_usd=1.0, liquidity_usd=liquidity,
        vol_m5=10_000, score=80, safety=80, momentum=70, verdict="green",
        roundtrip_pct=98.0, decimals=decimals, mint_renounced=True,
        freeze_renounced=True, seen_at=time.time())


def rows(t):
    path = os.path.join(t.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def opened(cfg, *, decimals=6, liquidity=100_000):
    t = Trader(cfg, cfg.data_dir)
    tok = token(decimals=decimals, liquidity=liquidity)

    async def entry(_self, _tok, sol, sol_price):
        qty = 10.0
        return {"qty": qty, "usd_in": sol * sol_price,
                "entry_price": sol * sol_price / qty,
                "evidence": {"source": "test-entry",
                             "out_amount_raw": int(qty * 10 ** decimals)}}

    t._paper_entry_fill = entry.__get__(t, Trader)
    assert run(t.open(tok, 0.1, "test", "", 80.0))
    return t


def quote(raw, out="50000000"):
    return {"inAmount": str(raw), "outAmount": str(out),
            "priceImpactPct": "0.01", "contextSlot": 123,
            "routePlan": [{"swapInfo": {"label": "Raydium"}}]}


def test_exact_quote_is_typed_and_strict(cfg, monkeypatch):
    calls = []

    async def jup(in_mint, out_mint, raw, _slippage=250, **kwargs):
        calls.append((in_mint, out_mint, raw, kwargs))
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw)

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    t = Trader(cfg, cfg.data_dir)
    result = run(t._paper_exit_quote(MINT, 2.5, 6, 80.0))

    assert result.kind is PaperExitKind.QUOTE
    assert result.requested_raw == 2_500_000
    assert result.out_lamports == 50_000_000
    assert result.sold_qty == 2.5
    assert result.proceeds_usd == 4.0
    assert result.fill_price == 1.6
    assert result.evidence["in_amount_raw"] == 2_500_000
    assert result.evidence["out_amount_lamports"] == 50_000_000
    assert result.evidence["route_labels"] == ["Raydium"]
    assert calls[0][0:3] == (MINT, SOL_MINT, 2_500_000)
    assert calls[0][3]["priority"] == "actual_trade"


def test_exact_exit_quote_deducts_network_and_priority_fee(cfg, monkeypatch):
    # opts the unsigned-build probe on: it is OFF in the shipped config, and
    # this test is specifically about a build that succeeds winning over the
    # measured constant.
    cfg._d["fees"]["paper_network_fees"] = True
    cfg._d["fees"]["paper_fee_simulate"] = True
    cfg._d["fees"]["paper_fee_payer"] = \
        "FeePayer111111111111111111111111111111111"
    cfg._d["fees"]["paper_base_fee_lamports"] = 5_000
    cfg._d["fees"]["paper_priority_fee_fallback_lamports"] = 100_000

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "50000000")

    async def swap(_body):
        return {"swapTransaction": "unsigned-base64-transaction",
                "prioritizationFeeLamports": 100_000,
                "computeUnitLimit": 1_400_000,
                "simulationError": None}

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    monkeypatch.setattr("memehound.trader.S.jup_swap", swap)
    t = Trader(cfg, cfg.data_dir)

    result = run(t._paper_exit_quote(MINT, 2.5, 6, 80.0))

    expected_net_sol = (50_000_000 - 105_000) / 1e9
    assert result.proceeds_usd == pytest.approx(expected_net_sol * 80.0)
    assert result.fill_price == pytest.approx(
        expected_net_sol * 80.0 / 2.5)
    fee = result.evidence["network_fee"]
    assert fee["total_fee_lamports"] == 105_000
    assert fee["source"] == "jupiter-swap-build"


def test_dust_exit_is_retired_rather_than_paying_more_fee_than_it_returns(
        cfg, monkeypatch):
    """ECONOMIC FLOOR (2026-08-11). This case used to assert the opposite:
    a stack quoting 1 lamport was sold anyway and charged the full 105,000
    lamport fee. 17% of fee-bearing closes destroyed value that way. The
    holding still leaves the book — the seat has to come back — it just is
    not SOLD, so the only thing the sale would have destroyed is not spent.
    """
    t = opened(cfg)
    cfg._d["fees"]["paper_network_fees"] = True
    cfg._d["fees"]["paper_fee_payer"] = "FeePayer"
    cfg._d["fees"]["paper_base_fee_lamports"] = 5_000
    cfg._d["fees"]["paper_priority_fee_fallback_lamports"] = 100_000

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "1")

    async def swap(_body):
        return {"swapTransaction": "unsigned-base64-transaction",
                "prioritizationFeeLamports": 100_000,
                "computeUnitLimit": 1_400_000,
                "simulationError": None}

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    monkeypatch.setattr("memehound.trader.S.jup_swap", swap)

    assert run(t.close(MINT, 1.0, "dust-test", 80.0))
    close = [row for row in rows(t) if row.get("kind") == "close"][-1]
    assert MINT not in t.positions, "the seat must still come back"
    # the basis is gone either way; the fee is the part that was avoidable
    assert close["pnl_usd_exact"] == pytest.approx(-8.0)
    assert close["exit_quote"].get("below_fee_floor") is True
    assert close["exit_quote"]["out_amount_lamports"] == 1


@pytest.mark.parametrize("payload", [
    {}, {"inAmount": "2499999", "outAmount": "1"},
    {"inAmount": "2500000", "outAmount": "0"},
    {"inAmount": True, "outAmount": "1"},
    {"inAmount": "2500000", "outAmount": str(2 ** 64)},
])
def test_malformed_positive_quote_is_invalid(cfg, monkeypatch, payload):
    async def jup(*_args, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return payload

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    t = Trader(cfg, cfg.data_dir)
    result = run(t._paper_exit_quote(MINT, 2.5, 6, 80.0))
    assert result.kind is PaperExitKind.INVALID


def test_outage_defers_and_persists_without_mutation(cfg, monkeypatch):
    t = opened(cfg)
    before = t.positions[MINT].qty

    async def outage(*_args, **kwargs):
        kwargs["outcome"]["kind"] = "server_error"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", outage)
    assert not run(t.close(MINT, 0.5, "leader-sold", 80.0))
    assert t.positions[MINT].qty == before
    assert t.positions[MINT].evidence["paper_exit_pending"]["reason"] == \
        "leader-sold"
    assert not [row for row in rows(t) if row.get("kind") == "close"]

    restarted = Trader(cfg, cfg.data_dir)
    pending = restarted.positions[MINT].evidence["paper_exit_pending"]
    assert pending["fraction"] == 1.0


def test_quote_backed_close_has_no_second_haircut_and_full_evidence(
        cfg, monkeypatch):
    t = opened(cfg)
    before = t.positions[MINT].qty

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        # 0.1 SOL at $80 = $8 proceeds for all 10 tokens.
        return quote(raw, "100000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close(MINT, 999.0, "trailing-stop", 80.0))
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["pricing_era"] == 3
    assert row["exit_pricing_era"] == 3
    assert row["price"] == 0.8
    assert row["pre_qty"] == before
    assert row["filled_qty"] == before
    assert row["remaining_qty"] == 0.0
    assert row["booked_full"] is True
    assert row["pnl_usd_exact"] == 0.0
    assert row["trigger_price"] == 999.0
    assert row["price_src"] == "jupiter-exact-quote"
    assert row["exit_quote"]["requested_raw"] == 10_000_000


def test_smaller_rung_route_books_largest_proven_partial_with_raw_conservation(
        cfg, monkeypatch):
    t = opened(cfg)
    before = t.positions[MINT].qty
    full = int(before * 1e6)

    async def jup(in_mint, out_mint, raw, _slippage=250, **kwargs):
        if in_mint == SOL_MINT and out_mint == USDC_MINT:
            kwargs["outcome"]["kind"] = "ok"
            return quote(raw, "1000000")
        if raw == full:
            kwargs["outcome"]["kind"] = "no_route"
            return None
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "1")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close(MINT, 0.0, "route-stop", 80.0, force=True))
    assert t.positions[MINT].qty == pytest.approx(before * 7 / 8)
    assert t.positions[MINT].evidence["paper_qty_raw"] == full * 7 // 8
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["pre_raw"] == full
    assert row["filled_raw"] == full // 8
    assert row["remaining_raw"] == full * 7 // 8
    assert row["fraction"] == 0.125
    assert row["booked_full"] is False
    assert row["exit_quote"]["original_requested_raw"] == full


def test_verified_no_route_requires_every_rung_and_healthy_control(
        cfg, monkeypatch):
    t = opened(cfg)

    async def jup(in_mint, out_mint, raw, _slippage=250, **kwargs):
        if in_mint == SOL_MINT and out_mint == USDC_MINT:
            kwargs["outcome"]["kind"] = "ok"
            return quote(raw, "1000000")
        kwargs["outcome"]["kind"] = "no_route"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close(MINT, 1.0, "dead-token", 80.0, force=True))
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["price"] == 0.0
    assert row["price_src"] == "jupiter-verified-no-route"
    assert row["exit_quote"]["proof"] == "all-rungs-no-route-control-ok"


def test_verified_no_route_closes_full_position_without_retaining_bag(
        cfg, monkeypatch):
    cfg._d["exits"]["micro_bag_liq_max"] = 25_000
    t = opened(cfg, liquidity=12_000)

    async def no_route(in_mint, out_mint, raw, _slippage=250, **kwargs):
        if in_mint == SOL_MINT and out_mint == USDC_MINT:
            kwargs["outcome"]["kind"] = "ok"
            return quote(raw, "1000000")
        kwargs["outcome"]["kind"] = "no_route"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", no_route)
    assert run(t.close(MINT, 1.0, "take-profit-half", 80.0,
                       fraction=0.5))
    assert MINT not in t.positions
    assert MINT not in t.micro_bags
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["filled_raw"] == row["pre_raw"]
    assert row["remaining_raw"] == 0
    assert row["fraction"] == 1.0
    assert row["exit_quote"]["requested_raw"] == row["pre_raw"]
    assert row["exit_quote"]["probe_requested_raw"] == row["pre_raw"] // 2


def test_verified_no_route_partial_bag_request_writes_off_full_bag(
        cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "DEAD", "qty": 10.0,
        "qty_raw": 10_000_000, "entry_price": 0.5, "keep_px": 0.5,
        "peak": 1.0, "last_px": 0.8, "t": time.time(), "kind": "micro",
        "decimals": 6,
    }

    async def no_route(in_mint, out_mint, raw, _slippage=250, **kwargs):
        if in_mint == SOL_MINT and out_mint == USDC_MINT:
            kwargs["outcome"]["kind"] = "ok"
            return quote(raw, "1000000")
        kwargs["outcome"]["kind"] = "no_route"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", no_route)
    assert run(t.close_micro_bag_fraction(
        MINT, 0.0, "micro-bag-dead", 0.5, sol_price=80.0))
    assert MINT not in t.micro_bags
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["filled_raw"] == 10_000_000
    assert row["remaining_raw"] == 0
    assert row["fraction"] == 1.0
    assert row["exit_quote"]["requested_raw"] == 10_000_000
    assert row["exit_quote"]["probe_requested_raw"] == 5_000_000


def test_paper_bag_loss_is_visible_but_excluded_from_live_breaker(
        cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "BAGLOSS", "qty": 10.0,
        "qty_raw": 10_000_000, "entry_price": 20.0, "keep_px": 20.0,
        "peak": 20.0, "last_px": 20.0, "t": time.time(), "kind": "micro",
        "decimals": 6,
    }

    async def tiny_quote(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "1")

    monkeypatch.setattr("memehound.trader.S.jup_quote", tiny_quote)
    assert run(t.close_micro_bag_fraction(
        MINT, 1.0, "manual-bag-100", 1.0, sol_price=80.0))
    assert t.day_realized_usd < -100.0
    assert t.day_paper_bag_realized_usd == pytest.approx(t.day_realized_usd)
    assert t.live_breaker_status(80.0) is None


def test_exact_bag_fraction_quote_mutates_only_after_success(cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "BAG", "qty": 10.0,
        "entry_price": 0.5, "keep_px": 0.5, "peak": 1.0,
        "last_px": 0.8, "t": time.time(), "kind": "micro", "decimals": 6,
    }

    async def outage(*_args, **kwargs):
        kwargs["outcome"]["kind"] = "server_error"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", outage)
    assert not run(t.close_micro_bag_fraction(
        MINT, 0.8, "manual-bag-50", 0.5, sol_price=80.0))
    assert t.micro_bags[MINT]["qty"] == 10.0
    assert t.micro_bags[MINT]["paper_exit_pending"]["fraction"] == 0.5

    async def success(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        assert raw == 5_000_000
        return quote(raw, "50000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", success)
    t.micro_bags[MINT]["paper_exit_pending"]["retry_at"] = 0.0
    assert run(t._mark_bag(MINT, 0.8, time.time(), 80.0))
    assert t.micro_bags[MINT]["qty"] == 5.0
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["filled_qty"] == 5.0
    assert row["remaining_qty"] == 5.0
    assert row["exit_pricing_era"] == 3


def test_legacy_bag_without_decimals_resolves_rpc_or_defers(cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "LEG", "qty": 1.250000000987,
        "entry_price": 1.0, "keep_px": 1.0, "peak": 1.0,
        "last_px": 1.0, "t": time.time(), "kind": "micro",
    }
    calls = []

    async def mint_info(mint):
        calls.append(mint)
        return {"decimals": 9}

    t.mint_info = mint_info

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        assert raw == 1_250_000_000
        return quote(raw, "1")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close_micro_bag_fraction(
        MINT, 1.0, "manual-bag-100", 1.0, sol_price=80.0))
    assert calls == [MINT]


def test_missing_decimal_bag_migration_persists_before_quote_retry(
        cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "LEG", "qty": 1.250000000987,
        "entry_price": 1.0, "keep_px": 1.0, "peak": 1.0,
        "last_px": 1.0, "t": time.time(), "kind": "micro",
    }
    t.save()

    async def mint_info(_mint):
        return {"decimals": 9}

    async def outage(*_args, **kwargs):
        kwargs["outcome"]["kind"] = "server_error"
        return None

    t.mint_info = mint_info
    monkeypatch.setattr("memehound.trader.S.jup_quote", outage)
    assert not run(t.close_micro_bag_fraction(
        MINT, 1.0, "manual-bag-100", 1.0, sol_price=80.0))

    restarted = Trader(cfg, cfg.data_dir)
    assert restarted.micro_bags[MINT]["decimals"] == 9
    assert restarted.micro_bags[MINT]["qty_raw"] == 1_250_000_000
    assert restarted.micro_bags[MINT]["qty"] == 1.25


def test_legacy_position_and_known_decimal_bag_migrate_once_on_restart(cfg):
    position_qty = 10.123456789
    bag_qty = 20.987654321
    t = Trader(cfg, cfg.data_dir)
    t.positions[MINT] = Position(
        mint=MINT, symbol="LEGACY", entry_price=0.5, qty=position_qty,
        sol_in=0.1, usd_in=8.0, opened=time.time(), reason="test",
        decimals=6)
    bag_mint = "LEGACYBAG111111111111111111111111111111111"
    t.micro_bags[bag_mint] = {
        "mint": bag_mint, "symbol": "LB", "qty": bag_qty,
        "entry_price": 0.5, "keep_px": 0.5, "peak": 0.5,
        "last_px": 0.5, "t": time.time(), "kind": "micro",
        "decimals": 6,
    }
    t.save()

    migrated = Trader(cfg, cfg.data_dir)
    assert migrated.positions[MINT].evidence["paper_qty_raw"] == 10_123_456
    assert migrated.positions[MINT].qty == 10.123456
    assert migrated.micro_bags[bag_mint]["qty_raw"] == 20_987_654
    assert migrated.micro_bags[bag_mint]["qty"] == 20.987654

    restarted = Trader(cfg, cfg.data_dir)
    assert restarted.positions[MINT].evidence["paper_qty_raw"] == 10_123_456
    assert restarted.micro_bags[bag_mint]["qty_raw"] == 20_987_654


def test_positive_dust_quote_books_positive_proceeds(cfg, monkeypatch):
    t = opened(cfg)

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "1")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close(MINT, 0.0, "rug-risk", 80.0, force=True))
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["price"] > 0.0
    assert row["exit_quote"]["out_amount_lamports"] == 1


def test_position_era3_close_reconciles_exact_qty_and_bag_after_crash(
        cfg, monkeypatch):
    cfg._d["exits"]["micro_bag_liq_max"] = 25_000
    t = opened(cfg, liquidity=12_000)
    pre_qty = t.positions[MINT].qty

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "88000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)

    def crash_before_state():
        raise RuntimeError("power-cut-after-ledger")

    t.save = crash_before_state
    with pytest.raises(RuntimeError, match="power-cut-after-ledger"):
        run(t.close(MINT, 1.0, "trailing-stop", 80.0))

    healed = Trader(cfg, cfg.data_dir)
    assert MINT not in healed.positions
    assert healed.closed[-1].qty == pytest.approx(0.0)
    assert healed.micro_bags[MINT]["qty"] == pytest.approx(pre_qty * 0.12)
    assert healed.closed[-1].realized_usd == pytest.approx(
        [r for r in rows(healed) if r.get("kind") == "close"][-1]
        ["pnl_usd_exact"])


def test_position_micro_bag_full_close_persists_exact_zero_qty(
        cfg, monkeypatch):
    cfg._d["exits"]["micro_bag_liq_max"] = 25_000
    t = opened(cfg, liquidity=12_000)
    raw = 1_234_567_890_123
    t.positions[MINT].qty = raw / 10 ** 6
    t.positions[MINT].evidence["paper_qty_raw"] = raw

    async def jup(_in, _out, requested_raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(requested_raw, "88000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close(MINT, 1.0, "trailing-stop", 80.0))
    assert t.closed[-1].qty == 0.0
    assert Trader(cfg, cfg.data_dir).state_load.status.value == "VALID"


def test_bag_era3_partial_close_reconciles_once_after_crash(cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "BAG", "qty": 10.0,
        "entry_price": 0.5, "keep_px": 0.5, "peak": 1.0,
        "last_px": 0.8, "t": time.time(), "kind": "micro", "decimals": 6,
    }
    t.save()

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "50000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)

    def crash_before_state():
        raise RuntimeError("power-cut-after-bag-ledger")

    t.save = crash_before_state
    with pytest.raises(RuntimeError, match="power-cut-after-bag-ledger"):
        run(t.close_micro_bag_fraction(
            MINT, 0.8, "manual-bag-50", 0.5, sol_price=80.0))

    healed = Trader(cfg, cfg.data_dir)
    assert healed.micro_bags[MINT]["qty"] == pytest.approx(5.0)
    realized = healed.bag_realized_total
    healed_again = Trader(cfg, cfg.data_dir)
    assert healed_again.micro_bags[MINT]["qty"] == pytest.approx(5.0)
    assert healed_again.bag_realized_total == pytest.approx(realized)


def test_successful_partial_exit_invalidates_quantity_specific_quote_caches(
        cfg, monkeypatch):
    t = opened(cfg)
    t._route_px[MINT] = (1.0, time.time())
    t._primed_route_quotes[MINT] = (
        10_000_000, quote(10_000_000), time.time())

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "50000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close(MINT, 1.0, "take-profit-half", 80.0,
                       fraction=0.5))
    assert MINT in t.positions
    assert MINT not in t._route_px
    assert MINT not in t._primed_route_quotes


def test_persisted_pending_one_shot_retries_on_refresh(cfg, monkeypatch):
    t = opened(cfg)
    calls = {"n": 0}

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            kwargs["outcome"]["kind"] = "server_error"
            return None
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "100000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert not run(t.close(MINT, 1.0, "leader-sold", 80.0))
    t.positions[MINT].evidence["paper_exit_pending"]["retry_at"] = 0.0
    run(t.refresh({MINT: 1.0}, {MINT: token()}, 80.0))
    assert MINT not in t.positions
    assert calls["n"] == 2


def test_partial_close_saved_before_done_marker_is_not_replayed(
        cfg, monkeypatch):
    t = opened(cfg)

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "50000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)

    def crash_after_state(_close_id):
        raise RuntimeError("power-cut-before-done-marker")

    t._intent_done = crash_after_state
    with pytest.raises(RuntimeError, match="power-cut-before-done-marker"):
        run(t.close(MINT, 1.0, "take-profit-half", 80.0,
                    fraction=0.5))
    assert t.positions[MINT].qty == pytest.approx(5.0)

    healed = Trader(cfg, cfg.data_dir)
    assert healed.positions[MINT].qty == pytest.approx(5.0)
    assert len([r for r in rows(healed) if r.get("kind") == "close"]) == 1


def test_position_quote_uses_durable_raw_above_float_exact_range(
        cfg, monkeypatch):
    raw = 9_007_199_254_740_991
    decimals = 6
    t = Trader(cfg, cfg.data_dir)
    t.positions[MINT] = Position(
        mint=MINT, symbol="RAW", entry_price=1e-9,
        qty=raw / 10 ** decimals, sol_in=0.1, usd_in=8.0,
        opened=time.time(), reason="test", decimals=decimals,
        evidence={"paper_qty_raw": raw})

    async def jup(_in, _out, requested, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        assert requested == raw
        return quote(requested, "1")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    assert run(t.close(MINT, 1.0, "manual-100", 80.0))
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["pre_raw"] == raw
    assert row["filled_raw"] == raw
    assert row["remaining_raw"] == 0


def test_unstamped_legacy_float_truncates_and_stamps_before_quote(
        cfg, monkeypatch):
    raw = 2 ** 63 - 1
    t = Trader(cfg, cfg.data_dir)
    t.positions[MINT] = Position(
        mint=MINT, symbol="LEGACY", entry_price=1e-18,
        qty=raw / 10 ** 18, sol_in=0.1, usd_in=8.0,
        opened=time.time(), reason="test", decimals=18)

    expected = int((Decimal(str(t.positions[MINT].qty)) * Decimal(10 ** 18))
                   .to_integral_value(rounding=ROUND_DOWN))

    async def quoted(_in, _out, requested, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        assert requested == expected
        return quote(requested, "1")

    monkeypatch.setattr("memehound.trader.S.jup_quote", quoted)
    assert run(t.close(MINT, 1.0, "manual-100", 80.0))
    row = [r for r in rows(t) if r.get("kind") == "close"][-1]
    assert row["pre_raw"] == expected
    assert row["filled_raw"] == expected


@pytest.mark.parametrize("decimals", [6, 9])
def test_unstamped_ambiguous_boundary_float_migrates_position_and_bag(
        cfg, monkeypatch, decimals):
    raw = 9_007_199_254_740_991
    requested = []

    async def quoted(_in, _out, amount, _slippage=250, **kwargs):
        requested.append(amount)
        kwargs["outcome"]["kind"] = "ok"
        return quote(amount, "1")

    monkeypatch.setattr("memehound.trader.S.jup_quote", quoted)
    t = Trader(cfg, cfg.data_dir)
    t.positions[MINT] = Position(
        mint=MINT, symbol="AMBIG", entry_price=1e-9,
        qty=raw / 10 ** decimals, sol_in=0.1, usd_in=8.0,
        opened=time.time(), reason="test", decimals=decimals)
    expected_position = int(
        (Decimal(str(t.positions[MINT].qty)) * Decimal(10 ** decimals))
        .to_integral_value(rounding=ROUND_DOWN))
    assert run(t.close(MINT, 1.0, "manual-100", 80.0))

    bag_mint = "AMBIGBAG1111111111111111111111111111111111"
    t.micro_bags[bag_mint] = {
        "mint": bag_mint, "symbol": "AMBIGBAG",
        "qty": raw / 10 ** decimals,
        "entry_price": 1e-9, "keep_px": 1e-9, "peak": 1e-9,
        "last_px": 1e-9, "t": time.time(), "kind": "micro",
        "decimals": decimals,
    }
    expected_bag = int(
        (Decimal(str(t.micro_bags[bag_mint]["qty"]))
         * Decimal(10 ** decimals)).to_integral_value(rounding=ROUND_DOWN))
    assert run(t.close_micro_bag_fraction(
        bag_mint, 1e-9, "manual-bag-100", 1.0, sol_price=80.0))
    assert requested == [expected_position, expected_bag]


def test_concurrent_bag_closes_book_once(cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "BAG", "qty": 10.0, "qty_raw": 10_000_000,
        "entry_price": 0.5, "keep_px": 0.5, "peak": 1.0,
        "last_px": 0.8, "t": time.time(), "kind": "micro", "decimals": 6,
    }

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        await asyncio.sleep(0.02)
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "50000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)

    async def race():
        return await asyncio.gather(
            t.close_micro_bag_fraction(
                MINT, 0.8, "trail-a", 1.0, sol_price=80.0),
            t.close_micro_bag_fraction(
                MINT, 0.8, "trail-b", 1.0, sol_price=80.0))

    assert sorted(run(race())) == [False, True]
    closes = [r for r in rows(t) if r.get("kind") == "close"]
    assert len(closes) == 1


def test_more_urgent_full_exit_supersedes_pending_position_and_bag(
        cfg, monkeypatch):
    t = opened(cfg)
    calls = {"n": 0}

    async def outage(*_args, **kwargs):
        calls["n"] += 1
        kwargs["outcome"]["kind"] = "server_error"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", outage)
    assert not run(t.close(MINT, 1.0, "leader-sold", 80.0, fraction=0.5))
    run(t._exit_ladder(MINT, t.positions[MINT], token(), 0.1, 80.0,
                       time.time()))
    assert calls["n"] == 2
    assert t.positions[MINT].evidence["paper_exit_pending"]["reason"] == \
        "stop-loss"
    assert t.positions[MINT].evidence["paper_exit_pending"]["fraction"] == 1.0
    assert not run(t.close(MINT, 2.0, "take-profit-half", 80.0,
                           fraction=0.5))
    assert calls["n"] == 2

    bag_mint = "BAGPENDING1111111111111111111111111111111111"
    t.micro_bags[bag_mint] = {
        "mint": bag_mint, "symbol": "BP", "qty": 10.0,
        "qty_raw": 10_000_000, "entry_price": 0.5, "keep_px": 0.5,
        "peak": 1.0, "last_px": 0.8, "t": time.time(), "kind": "micro",
        "decimals": 6,
    }
    assert not run(t.close_micro_bag_fraction(
        bag_mint, 0.8, "micro-bag-trail", 0.5, sol_price=80.0))
    before = calls["n"]
    assert not run(t.close_micro_bag_fraction(
        bag_mint, 0.1, "manual-bag-100", 1.0, sol_price=80.0))
    assert calls["n"] == before + 1
    assert t.micro_bags[bag_mint]["paper_exit_pending"]["reason"] == \
        "manual-bag-100"


def test_paper_pending_retries_slow_forever_visible_and_rate_limited(
        cfg, monkeypatch):
    t = opened(cfg)
    calls = {"n": 0}

    async def outage(*_args, **kwargs):
        calls["n"] += 1
        kwargs["outcome"]["kind"] = "server_error"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", outage)
    assert not run(t.close(MINT, 1.0, "leader-sold", 80.0))
    for _ in range(7):
        assert not run(t.close(MINT, 1.0, "leader-sold", 80.0,
                               _pending_retry=True))
    pending = t.positions[MINT].evidence["paper_exit_pending"]
    assert pending["attempts"] == 8
    assert pending["retry_exhausted"] is False
    assert pending["retry_at"] > pending["last_at"]
    before = calls["n"]
    pending["retry_at"] = 0.0
    run(t.refresh({MINT: 1.0}, {MINT: token()}, 80.0))
    assert calls["n"] == before + 1
    assert t.positions[MINT].evidence["paper_exit_pending"]["attempts"] == 9

    with open(os.path.join(cfg.data_dir, "discord-alerts.jsonl"),
              encoding="utf-8") as fh:
        alerts = [json.loads(line) for line in fh
                  if json.loads(line).get("kind") == "paper-exit-pending"]
    assert 1 <= len(alerts) <= 2
    assert alerts[-1]["mint"] == MINT
    assert alerts[-1]["reason"] == "leader-sold"
    assert alerts[-1]["error"] == "server_error"
    assert alerts[-1]["attempts"] == 1
    assert alerts[-1]["age_s"] >= 0


def test_pending_position_still_updates_path_and_peak(cfg, monkeypatch):
    t = opened(cfg)
    calls = {"n": 0}

    async def outage(*_args, **kwargs):
        calls["n"] += 1
        kwargs["outcome"]["kind"] = "server_error"
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", outage)
    assert not run(t.close(MINT, 0.9, "leader-sold", 80.0))
    before_path = len(t.positions[MINT].path)
    t.positions[MINT].peak_price = 0.8
    run(t._exit_ladder(MINT, t.positions[MINT], token(), 0.9, 80.0,
                       time.time()))
    assert len(t.positions[MINT].path) == before_path + 1
    assert t.positions[MINT].peak_price == 0.9
    assert calls["n"] == 1


def test_reconcile_ignores_pre_era3_position_and_bag_rows(cfg):
    t = opened(cfg)
    bag_mint = "LEGACYREPAIRBAG11111111111111111111111111111"
    t.micro_bags[bag_mint] = {
        "mint": bag_mint, "symbol": "OLDBAG", "qty": 10.0,
        "qty_raw": 10_000_000, "entry_price": 0.5, "keep_px": 0.5,
        "peak": 1.0, "last_px": 0.8, "t": time.time(), "kind": "micro",
        "decimals": 6,
    }
    t.save()
    assert t._intent_open("legacy-position", MINT)
    assert t._intent_open("legacy-bag", bag_mint, entity="bag")
    t.journal("close", close_id="legacy-position", mint=MINT,
              symbol="OLDPOS", fraction=0.5, price=1.0, pnl_usd=1.0,
              pre_qty=10.0, remaining_qty=5.0)
    t.journal("close", close_id="legacy-bag", mint=bag_mint,
              symbol="OLDBAG", fraction=0.5, price=1.0, pnl_usd=1.0,
              pre_qty=10.0, remaining_qty=5.0,
              pre_raw=10_000_000, remaining_raw=5_000_000,
              bag_kind="micro")

    restarted = Trader(cfg, cfg.data_dir)
    assert restarted.positions[MINT].qty == 10.0
    assert restarted.micro_bags[bag_mint]["qty"] == 10.0
    assert restarted.micro_bags[bag_mint]["qty_raw"] == 10_000_000


def test_paper_bag_close_api_has_no_legacy_haircut_plumbing(cfg):
    t = Trader(cfg, cfg.data_dir)
    assert "haircut" not in inspect.signature(
        t.close_micro_bag_fraction).parameters
    assert len(t._bag_rules()) == 2


def test_paper_pending_marker_does_not_change_live_close_path(
        cfg, monkeypatch):
    t = opened(cfg)
    t.positions[MINT].evidence["paper_exit_pending"] = {
        "reason": "old-paper-retry", "retry_at": time.time() + 60,
    }
    t.executor = object()
    called = {"n": 0}

    async def live_close(*_args, **_kwargs):
        called["n"] += 1
        return True

    monkeypatch.setattr(t, "_close", live_close)
    assert run(t.close(MINT, 1.0, "manual-100", 80.0))
    assert called["n"] == 1


def test_position_heal_survives_second_crash_before_healed_state_save(
        cfg, monkeypatch):
    t = opened(cfg)

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "50000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)

    def first_crash():
        raise RuntimeError("first-crash-before-state")

    t.save = first_crash
    with pytest.raises(RuntimeError, match="first-crash-before-state"):
        run(t.close(MINT, 1.0, "take-profit-half", 80.0, fraction=0.5))

    original_save = Trader.save

    def second_crash(_self):
        raise RuntimeError("second-crash-during-heal")

    monkeypatch.setattr(Trader, "save", second_crash)
    with pytest.raises(RuntimeError, match="second-crash-during-heal"):
        Trader(cfg, cfg.data_dir)
    monkeypatch.setattr(Trader, "save", original_save)

    final = Trader(cfg, cfg.data_dir)
    assert final.positions[MINT].qty == pytest.approx(5.0)
    assert len([r for r in rows(final) if r.get("kind") == "close"]) == 1


def test_bag_heal_survives_second_crash_before_healed_state_save(
        cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "BAG", "qty": 10.0,
        "qty_raw": 10_000_000, "entry_price": 0.5, "keep_px": 0.5,
        "peak": 1.0, "last_px": 0.8, "t": time.time(), "kind": "micro",
        "decimals": 6,
    }
    t.save()

    async def jup(_in, _out, raw, _slippage=250, **kwargs):
        kwargs["outcome"]["kind"] = "ok"
        return quote(raw, "50000000")

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)

    def first_crash():
        raise RuntimeError("first-bag-crash")

    t.save = first_crash
    with pytest.raises(RuntimeError, match="first-bag-crash"):
        run(t.close_micro_bag_fraction(
            MINT, 0.8, "manual-bag-50", 0.5, sol_price=80.0))

    original_save = Trader.save

    def second_crash(_self):
        raise RuntimeError("second-bag-crash")

    monkeypatch.setattr(Trader, "save", second_crash)
    with pytest.raises(RuntimeError, match="second-bag-crash"):
        Trader(cfg, cfg.data_dir)
    monkeypatch.setattr(Trader, "save", original_save)

    final = Trader(cfg, cfg.data_dir)
    assert final.micro_bags[MINT]["qty"] == pytest.approx(5.0)
    assert final.micro_bags[MINT]["qty_raw"] == 5_000_000
    assert len([r for r in rows(final) if r.get("kind") == "close"]) == 1


@pytest.mark.parametrize("decimals", [-1, True, 19])
def test_authoritative_raw_cannot_bypass_decimals_validation(
        cfg, monkeypatch, decimals):
    async def must_not_quote(*_args, **_kwargs):
        raise AssertionError("invalid decimals must fail before Jupiter")

    monkeypatch.setattr("memehound.trader.S.jup_quote", must_not_quote)
    t = Trader(cfg, cfg.data_dir)
    direct = run(t._paper_exit_quote(
        MINT, 1.0, decimals, 80.0, requested_raw=1_000_000))
    assert direct.kind is PaperExitKind.INVALID

    t.positions[MINT] = Position(
        mint=MINT, symbol="BADDEC", entry_price=1.0, qty=1.0,
        sol_in=0.1, usd_in=8.0, opened=time.time(), reason="test",
        decimals=decimals, evidence={"paper_qty_raw": 1_000_000})
    assert not run(t.close(MINT, 1.0, "manual-100", 80.0))
    assert t.positions[MINT].qty == 1.0

    bag_mint = "BADDECBAG111111111111111111111111111111111"
    t.micro_bags[bag_mint] = {
        "mint": bag_mint, "symbol": "BADBAG", "qty": 1.0,
        "qty_raw": 1_000_000, "entry_price": 1.0, "keep_px": 1.0,
        "peak": 1.0, "last_px": 1.0, "t": time.time(), "kind": "micro",
        "decimals": decimals,
    }
    assert not run(t.close_micro_bag_fraction(
        bag_mint, 1.0, "manual-bag-100", 1.0, sol_price=80.0))
    assert t.micro_bags[bag_mint]["qty"] == 1.0


@pytest.mark.parametrize("fraction", [float("nan"), float("inf"), 0, -1, 2])
def test_position_close_rejects_nonfinite_or_out_of_range_fraction(
        cfg, monkeypatch, fraction):
    t = opened(cfg)

    async def must_not_quote(*_args, **_kwargs):
        raise AssertionError("invalid fraction must fail before Jupiter")

    monkeypatch.setattr("memehound.trader.S.jup_quote", must_not_quote)
    assert not run(t.close(MINT, 1.0, "manual", 80.0,
                           fraction=fraction))
    assert t.positions[MINT].qty == 10.0


def test_ui_sell_command_rejects_nan_fraction():
    from memehound.app import _normalize_ui_command

    assert _normalize_ui_command(
        {"kind": "sell", "mint": MINT, "fraction": "nan"}) is None
