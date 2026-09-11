"""Observability must neither alter permission nor invent an outcome."""
import asyncio
import json
from pathlib import Path

import pytest

from memehound import decision_trace as DT
from memehound.audit import AuditTrail
from memehound.live_recovery import LiveOperationJournal
from memehound.models import Token, WalletEvent
from memehound.trader import Trader


def token():
    return Token(mint="TRACE", price_usd=1, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


@pytest.fixture
def trader(cfg):
    cfg._d["event_bus"]["enabled"] = False
    cfg._d["audit"]["db_enabled"] = False
    result = Trader(cfg, cfg.data_dir, audit=AuditTrail(cfg))
    yield result
    result.audit.close()


def rows(trader, stage):
    path = Path(trader.data_dir) / "decisions.jsonl"
    return [row for line in path.read_text().splitlines()
            if (row := json.loads(line))["stage"] == stage]


def test_trace_emission_failure_does_not_prevent_entry(trader, monkeypatch):
    def broken_record(*args, **kwargs):
        raise ValueError("trace fault")

    monkeypatch.setattr(DT.Decision, "record", broken_record)
    assert asyncio.run(trader.open(token(), .1, "manual", "", 80)) is True
    assert "TRACE" in trader.positions
    assert trader.decision_trace_errors > 0


@pytest.mark.parametrize("method,reason", [
    ("maybe_re_look", "no-relook-branch"),
    ("maybe_accum", "accum-conditions-not-met"),
])
def test_silent_ranked_lane_reports_specific_reason(trader, method, reason):
    asyncio.run(getattr(trader, method)(token(), 80))
    record, = rows(trader, "decision")
    assert record["reasons"] == [reason]
    assert record["state"] == "WATCH_SETUP"


def test_pending_live_operation_is_uncertain_and_recovers_same_ids(trader):
    class Executor:
        integrity_verified = True

        def __init__(self):
            self.journal = LiveOperationJournal(trader.data_dir)

        async def buy(self, tok, sol, *, context):
            operation = self.journal.prepare(
                side="BUY", mint=tok.mint, wallet="WALLET",
                requested_raw=100_000_000,
                quote={"inAmount": "100000000", "outAmount": "8000000"},
                context=context)
            self.journal.transition(operation["id"], "broadcast", signature="SIG")
            return False, "confirmation pending", None

    trader.executor = Executor()
    assert not asyncio.run(trader.open(token(), .1, "copy:LEAD", "LEAD", 80))
    outcome, = [r for r in rows(trader, "entry") if r["action"] == "outcome"]
    assert outcome["outcome"] == "uncertain"
    op = trader.executor.journal.operations()[outcome["operation_id"]]
    assert op["context"]["decision_id"] == outcome["decision_id"]
    assert op["context"]["intent_id"] == outcome["intent_id"]
    assert not [r for r in rows(trader, "trade")
                if r["action"] == "entry_refused"]
    assert not trader.positions
    assert not trader._inflight and trader.day_reserved_sol == 0


def test_exception_before_durable_booking_is_not_reported_booked(trader, monkeypatch):
    async def fail_ledger(*args, **kwargs):
        raise OSError("disk fault")

    monkeypatch.setattr(trader, "_journal_trade", fail_ledger)
    with pytest.raises(OSError):
        asyncio.run(trader.open(token(), .1, "manual", "", 80))
    outcome, = [r for r in rows(trader, "entry") if r["action"] == "outcome"]
    assert outcome["outcome"] == "uncertain"
    assert outcome["reason"] == "booking-incomplete"


def test_recovery_merge_preserves_origin_and_links_latest_operation(trader):
    def operation(number):
        return {"id": f"op-{number}", "state": "confirmed", "side": "BUY",
                "mint": "TRACE", "signature": f"sig-{number}",
                "observed_fill": {"qty": 8.0, "sol": .1, "src": "chain",
                                  "wallet_post_token_raw": number * 8_000_000},
                "context": {"sol_price": 80, "decimals": 6,
                            "decision_id": f"decision-{number}",
                            "intent_id": f"intent-{number}"}}

    assert asyncio.run(trader.recover_live_operation(operation(1)))
    assert asyncio.run(trader.recover_live_operation(operation(2)))
    restarted = Trader(trader.cfg, trader.data_dir)
    evidence = restarted.positions["TRACE"].evidence
    assert evidence["decision_id"] == "decision-1"
    assert evidence["live_operation_id"] == "op-2"
    assert evidence["last_entry"] == {
        "decision_id": "decision-2", "intent_id": "intent-2", "operation_id": "op-2"}


def test_inherited_thread_context_cannot_claim_parent_decision(trader):
    @DT.traced_lane("thread-test")
    async def lane(owner, tok):
        await asyncio.to_thread(owner.audit.write, "strategy", "thread",
                                mint=tok.mint, decision="skip", reason="disabled")

    asyncio.run(lane(trader, token()))
    threaded, = rows(trader, "strategy")
    assert "decision_id" not in threaded
    assert trader.audit.errors == 0


def test_record_only_wallet_vote_is_not_trading_eligibility(trader):
    trader.cfg._d["copy"]["sensor_quorum"] = True
    event = WalletEvent(wallet="LEADER", side="BUY", mint="TRACE",
                        token_amount=1, sol_amount=.1, sig="SIG", ts=1,
                        source="gmgn_feed")
    asyncio.run(trader.on_wallet_event(event, 80))
    record, = rows(trader, "decision")
    assert record["state"] == "OBSERVE_ONLY"
    assert record["reasons"] == ["gmgn-vote-recorded"]
    assert not trader.positions
