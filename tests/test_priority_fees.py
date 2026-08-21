"""Priority-fee calibration: cached Helius estimates recorded on paper
fills' ledger rows (never a gate, never a stall)."""
import asyncio
import json
import os

from memehound.fees import JUPITER_V6_PROGRAM, PriorityFees
from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeRpc:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def call(self, method, params):
        self.calls.append((method, params))
        return self.result


def test_recommended_fee_is_cached_for_ttl():
    rpc = FakeRpc({"priorityFeeEstimate": 4321.0})
    fees = PriorityFees(rpc, ttl_s=30)
    assert run(fees.recommended(now=1000.0)) == 4321.0
    assert run(fees.recommended(now=1010.0)) == 4321.0   # cache hit
    assert len(rpc.calls) == 1
    assert run(fees.recommended(now=1031.0)) == 4321.0   # ttl expired
    assert len(rpc.calls) == 2
    method, params = rpc.calls[0]
    assert method == "getPriorityFeeEstimate"
    assert params[0]["accountKeys"] == [JUPITER_V6_PROGRAM]
    assert params[0]["options"] == {"recommended": True}


def test_failures_are_cached_as_none_not_retried_per_fill():
    rpc = FakeRpc(None)
    fees = PriorityFees(rpc, ttl_s=30)
    assert run(fees.recommended(now=1000.0)) is None
    assert run(fees.recommended(now=1010.0)) is None
    assert len(rpc.calls) == 1               # one probe per ttl, even failing


def make_tok(mint="MINT1", price=1.0):
    return Token(mint=mint, symbol="T", price_usd=price, liquidity_usd=50_000,
                 vol_m5=10_000, score=80.0, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def ledger_rows(cfg):
    with open(os.path.join(cfg.data_dir, "ledger.jsonl")) as fh:
        return [json.loads(ln) for ln in fh]


def test_paper_fill_rows_record_the_recommended_fee(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.fees = PriorityFees(FakeRpc({"priorityFeeEstimate": 1234.0}), ttl_s=30)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    run(t.close("MINT1", 2.0, "test-exit", 80.0))
    rows = {r["kind"]: r for r in ledger_rows(cfg)}
    assert rows["open"]["prio_fee"] == 1234.0
    assert rows["close"]["prio_fee"] == 1234.0


def test_fills_without_the_flag_record_none(cfg):
    t = Trader(cfg, cfg.data_dir)          # no fees wired: flag off
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    rows = ledger_rows(cfg)
    assert rows[-1]["kind"] == "open" and rows[-1]["prio_fee"] is None


def test_dead_fee_api_never_stalls_a_fill(cfg):
    class Hang:
        async def call(self, method, params):
            await asyncio.sleep(30)
    t = Trader(cfg, cfg.data_dir)
    t.fees = PriorityFees(Hang(), ttl_s=30)

    async def go():
        await asyncio.wait_for(t.open(make_tok(), 0.1, "t", "", 80.0),
                               timeout=10)
    run(go())
    rows = ledger_rows(cfg)
    assert rows[-1]["prio_fee"] is None


def _simulating(cfg, priority=100_000):
    """The unsigned-build probe, explicitly switched on. It is OFF by
    default since 2026-08-11 — it failed 30/30 in production because the
    payer funds neither side of the swap — so a test of the probe has to
    ask for it."""
    cfg._d["fees"]["paper_network_fees"] = True
    cfg._d["fees"]["paper_fee_simulate"] = True
    cfg._d["fees"]["paper_fee_payer"] = "FeePayer"
    cfg._d["fees"]["paper_base_fee_lamports"] = 5_000
    cfg._d["fees"]["paper_priority_fee_fallback_lamports"] = priority
    return cfg


def test_paper_network_fee_builder_failure_charges_the_measured_default(
        cfg, monkeypatch):
    _simulating(cfg)

    async def unavailable(_body):
        return None

    monkeypatch.setattr("memehound.trader.S.jup_swap", unavailable)
    trader = Trader(cfg, cfg.data_dir)

    total, evidence = run(trader._paper_network_fee({"routePlan": []}))

    assert total == 105_000            # 5,000 + the configured 100,000
    assert evidence["source"] == "measured-default"
    assert evidence["fee_sol"] == 0.000105


def test_paper_network_fee_failed_simulation_cannot_book_zero_priority(
        cfg, monkeypatch):
    _simulating(cfg)

    async def failed_simulation(_body):
        return {
            "prioritizationFeeLamports": 0,
            "computeUnitLimit": 1_400_000,
            "simulationError": {"InstructionError": [0, "Custom"]},
        }

    monkeypatch.setattr("memehound.trader.S.jup_swap", failed_simulation)
    trader = Trader(cfg, cfg.data_dir)

    total, evidence = run(trader._paper_network_fee({"routePlan": []}))

    assert total == 105_000
    assert evidence["source"] == "measured-default"
    assert evidence["priority_fee_lamports"] == 100_000
    assert evidence["simulation_error"] is True


def test_paper_network_fee_incomplete_build_uses_the_measured_default(
        cfg, monkeypatch):
    _simulating(cfg)

    async def incomplete(_body):
        return {"prioritizationFeeLamports": 1}

    monkeypatch.setattr("memehound.trader.S.jup_swap", incomplete)
    total, evidence = run(
        Trader(cfg, cfg.data_dir)._paper_network_fee({"routePlan": []}))

    assert total == 105_000
    assert evidence["source"] == "measured-default"
