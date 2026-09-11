"""Category 3A/3F: observe existing decisions without changing permission."""
import asyncio
import json
from pathlib import Path
import time

import pytest

from memehound.audit import AuditTrail
from memehound.models import Token
from memehound.trader import Trader


pytestmark = pytest.mark.real_paper_entry_quote


def token(mint="TRACE"):
    return Token(mint=mint, symbol="TRACE", price_usd=1.0,
                 liquidity_usd=50_000, vol_m5=10_000, score=80.0,
                 safety=80, momentum=70, verdict="\U0001f7e2", decimals=6,
                 mint_renounced=True, freeze_renounced=True,
                 seen_at=time.time(), tape_organic=None)


def rows(trader, name="decisions.jsonl"):
    path = Path(trader.data_dir) / name
    return [json.loads(line) for line in path.read_text().splitlines()] \
        if path.exists() else []


def decisions(trader):
    return [r for r in rows(trader)
            if r.get("stage") == "decision" and r.get("action") == "evaluated"]


def outcomes(trader):
    return [r for r in rows(trader)
            if r.get("stage") == "entry" and r.get("action") == "outcome"]


def assert_record(record, mint):
    assert record["decision_id"]
    assert record["mint"] == mint
    assert record["lane"]
    assert record["state"]
    assert isinstance(record["reasons"], list) and record["reasons"]
    assert record["next_evaluation"]["condition"]
    assert record["next_evaluation"]["scheduled"] is False
    assert isinstance(record["inputs"], dict)
    assert record["policy_version"] == "baseline-v1"


@pytest.fixture
def trader(cfg, monkeypatch):
    cfg._d["audit"]["enabled"] = True
    cfg._d["audit"]["db_enabled"] = False
    cfg._d["audit"]["evidence_dedupe_min"] = 60
    cfg._d["event_bus"]["enabled"] = False
    cfg._d["fees"]["paper_network_fees"] = False

    async def quote(_in, _out, raw, *_args, **_kwargs):
        return {"inAmount": str(raw), "outAmount": "8000000"}

    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    result = Trader(cfg, cfg.data_dir, audit=AuditTrail(cfg))
    yield result
    result.audit.close()


def test_unknown_tape_is_wait_data_with_joined_reason(trader):
    trader.cfg._d["score"]["organic_unknown_passes"] = False
    tok = token()
    asyncio.run(trader.maybe_fresh_green(tok, 80.0))
    records = decisions(trader)
    assert len(records) == 1
    record = records[0]
    assert_record(record, tok.mint)
    assert record["state"] == "WAIT_DATA"
    assert record["reasons"][0] == "tape-organic-unknown"
    refusal = next(r for r in rows(trader)
                   if r.get("stage") == "strategy"
                   and r.get("reason") == "tape-organic-unknown")
    assert refusal["decision_id"] == record["decision_id"]
    assert outcomes(trader) == []
    assert not trader.positions


def test_exact_quote_failure_preserves_low_level_cause(trader, monkeypatch):
    async def unavailable(*_args, **kwargs):
        kwargs["outcome"]["kind"] = "server_error"
        return None

    monkeypatch.setattr("memehound.sources.jup_quote", unavailable)
    assert asyncio.run(trader.open(token(), 0.1, "manual", "", 80.0)) is False
    record, = decisions(trader)
    outcome, = outcomes(trader)
    assert_record(record, "TRACE")
    assert record["state"] == "WAIT_DATA"
    assert outcome["outcome"] == "refused"
    assert outcome["reason"] == "server_error"
    assert outcome["decision_id"] == record["decision_id"]
    assert outcome["intent_id"]
    refusal = next(r for r in rows(trader)
                   if r.get("action") == "paper_entry_quote_unavailable")
    assert refusal["decision_id"] == record["decision_id"]
    assert not trader.positions
    assert not rows(trader, "ledger.jsonl")


@pytest.mark.parametrize("gate,reason", [
    ("slot", "slot-full"), ("budget", "daily-budget"),
])
def test_previously_silent_entry_gate_has_precise_outcome(trader, gate, reason):
    if gate == "slot":
        trader.cfg._d["copy"]["max_open_positions"] = 1
        assert asyncio.run(trader.open(token("HELD"), 0.1, "manual", "", 80.0))
    else:
        trader.cfg._d["copy"]["paper_daily_sol_budget"] = 0.0
    assert asyncio.run(trader.open(token(), 0.1, "manual", "", 80.0)) is False
    outcome = outcomes(trader)[-1]
    assert outcome["outcome"] == "refused"
    assert outcome["reason"] == reason
    record = next(r for r in decisions(trader)
                  if r["decision_id"] == outcome["decision_id"])
    assert_record(record, "TRACE")
    assert reason in record["reasons"]
    assert "TRACE" not in trader.positions
    assert not trader._inflight and not trader._opening
    assert trader.day_reserved_sol == 0.0


def test_booked_entry_joins_decision_position_and_ledger(trader):
    assert asyncio.run(trader.open(token(), 0.1, "manual", "", 80.0)) is True
    record, = decisions(trader)
    outcome, = outcomes(trader)
    assert_record(record, "TRACE")
    assert outcome["outcome"] == "booked"
    assert outcome["decision_id"] == record["decision_id"]
    ledger, = [r for r in rows(trader, "ledger.jsonl") if r["kind"] == "open"]
    for carrier in (ledger, trader.positions["TRACE"].evidence):
        assert carrier["decision_id"] == record["decision_id"]
        assert carrier["intent_id"] == outcome["intent_id"]
    assert trader.positions["TRACE"].qty == 8.0
    assert trader.positions["TRACE"].sol_in == 0.1
    restarted = Trader(trader.cfg, trader.data_dir)
    assert restarted.positions["TRACE"].evidence["decision_id"] == record["decision_id"]


def test_overlapping_entry_attempts_keep_separate_ids_and_cleanup(trader, monkeypatch):
    trader.cfg._d["copy"]["max_open_positions"] = 1

    async def race():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def quote(_in, _out, raw, *_args, **_kwargs):
            entered.set()
            await release.wait()
            return {"inAmount": str(raw), "outAmount": "8000000"}

        monkeypatch.setattr("memehound.sources.jup_quote", quote)
        first = asyncio.create_task(trader.open(token("FIRST"), 0.1, "manual", "", 80.0))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        try:
            second = await trader.open(token("SECOND"), 0.1, "manual", "", 80.0)
        finally:
            release.set()
        return await first, second

    assert asyncio.run(race()) == (True, False)
    result = {r["mint"]: r for r in outcomes(trader)}
    assert result["FIRST"]["outcome"] == "booked"
    assert result["SECOND"]["reason"] == "slot-full"
    assert result["FIRST"]["decision_id"] != result["SECOND"]["decision_id"]
    assert result["FIRST"]["intent_id"] != result["SECOND"]["intent_id"]
    assert {r["decision_id"] for r in decisions(trader)} == {
        r["decision_id"] for r in result.values()}
    assert not trader._inflight and not trader._opening
    assert trader.day_reserved_sol == 0.0


@pytest.mark.parametrize("after_booking", [False, True])
def test_cancellation_reports_actual_booking_not_caller_status(
        trader, monkeypatch, after_booking):
    async def cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError

    if after_booking:
        monkeypatch.setattr(trader, "_prio_fee", cancelled)
    else:
        monkeypatch.setattr("memehound.sources.jup_quote", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(trader.open(token(), 0.1, "manual", "", 80.0))
    outcome, = outcomes(trader)
    assert outcome["outcome"] == ("booked" if after_booking else "cancelled")
    if after_booking:
        assert outcome["interrupted"] == "cancelled"
        assert trader.positions["TRACE"].evidence["decision_id"] == outcome["decision_id"]
        ledger, = [r for r in rows(trader, "ledger.jsonl") if r["kind"] == "open"]
        assert ledger["decision_id"] == outcome["decision_id"]
    else:
        assert not trader.positions
    record, = decisions(trader)
    assert record["decision_id"] == outcome["decision_id"]
    assert not trader._inflight and not trader._opening
    assert trader.day_reserved_sol == 0.0


def test_repeated_audit_dedupe_preserves_ids_reasons_and_frozen_inputs(trader):
    trader.cfg._d["score"]["organic_unknown_passes"] = False
    tok = token()
    asyncio.run(trader.maybe_fresh_green(tok, 80.0))
    original = decisions(trader)[0]
    tok.price_usd = 2.0
    asyncio.run(trader.maybe_fresh_green(tok, 80.0))
    records = decisions(trader)
    assert len(records) == 2
    assert len({r["decision_id"] for r in records}) == 2
    for record in records:
        assert_record(record, "TRACE")
        assert record["reasons"][0] == "tape-organic-unknown"
    assert records[0]["inputs"] == original["inputs"]
    assert records[0]["inputs"]["price_usd"] == 1.0
    assert records[1]["inputs"]["price_usd"] == 2.0
    causes = [r for r in rows(trader) if r.get("stage") == "strategy"
              and r.get("reason") == "tape-organic-unknown"]
    assert [r["decision_id"] for r in causes] == [r["decision_id"] for r in records]


def test_recovered_live_buy_retains_original_decision_ids(trader):
    operation = {
        "id": "recovery-trace", "state": "confirmed", "side": "BUY",
        "mint": "TRACE", "signature": "SIG",
        "observed_fill": {"qty": 100.0, "sol": 0.1, "src": "chain",
                          "wallet_pre_token_raw": 0,
                          "wallet_post_token_raw": 100_000_000},
        "context": {"symbol": "TRACE", "reason": "copy:LEAD", "leader": "LEAD",
                    "sol_price": 80.0, "decimals": 6,
                    "decision_id": "original-decision", "intent_id": "original-intent"},
    }
    assert asyncio.run(trader.recover_live_operation(operation))
    ledger, = [r for r in rows(trader, "ledger.jsonl") if r["kind"] == "open"]
    for carrier in (ledger, trader.positions["TRACE"].evidence):
        assert carrier["decision_id"] == "original-decision"
        assert carrier["intent_id"] == "original-intent"
    assert asyncio.run(trader.recover_live_operation(operation))
    assert len([r for r in rows(trader, "ledger.jsonl") if r["kind"] == "open"]) == 1
