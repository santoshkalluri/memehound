"""LIVE sell failures retain the on-chain position and record retry evidence."""
import asyncio
import json
import os

import pytest

from memehound.discordbot import embed_alert
from memehound.models import Token
from memehound.trader import Trader


MINT = "FAILCLOSED111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def token():
    return Token(
        mint=MINT, symbol="FAIL", price_usd=1.0, liquidity_usd=80_000,
        vol_m5=5_000, score=80, safety=80, momentum=70, verdict="green",
        roundtrip_pct=98.0, decimals=6, mint_renounced=True,
        freeze_renounced=True,
    )


class SellExecutor:
    def __init__(self, result, *, recovery_required=False):
        self.result = result
        self.recovery_required = recovery_required
        self.booked = []
        self.sell_calls = 0

    async def sell(self, _pos, _fraction):
        self.sell_calls += 1
        return self.result

    def mark_booked(self, operation_id):
        self.booked.append(operation_id)


def trader_with_position(cfg):
    trader = Trader(cfg, cfg.data_dir)
    assert run(trader.open(token(), 0.1, "copy:LEAD", "LEAD", 80.0))
    return trader


def ledger(cfg, kind):
    path = os.path.join(cfg.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [row for line in fh if (row := json.loads(line)).get("kind") == kind]


def assert_failed_sell_retained(trader, cfg, qty, realized, closed_n):
    assert MINT in trader.positions
    assert trader.positions[MINT].qty == qty
    assert trader.positions[MINT].realized_usd == realized
    assert len(trader.closed) == closed_n
    assert not ledger(cfg, "close")
    assert not os.path.exists(os.path.join(cfg.data_dir,
                                           "token-graveyard.jsonl"))


@pytest.mark.parametrize("detail", [
    "no exit route",
    "live state integrity or transaction recovery blocks trading",
    "swap build failed",
    "transaction failed on chain",
])
def test_force_live_sell_failures_retain_position_and_persist_retry_state(
        cfg, detail):
    trader = trader_with_position(cfg)
    qty = trader.positions[MINT].qty
    realized = trader.positions[MINT].realized_usd
    closed_n = len(trader.closed)
    trader.executor = SellExecutor((False, detail, None))

    assert not run(trader.close(MINT, 0.0, "dead-token", 80.0, force=True))

    assert_failed_sell_retained(trader, cfg, qty, realized, closed_n)
    blocked = trader.positions[MINT].evidence["live_exit_blocked"]
    assert blocked["reason"] == "dead-token"
    assert blocked["error"] == detail
    assert blocked["attempts"] == 1
    restarted = Trader(cfg, cfg.data_dir)
    assert restarted.positions[MINT].qty == qty
    assert restarted.positions[MINT].evidence["live_exit_blocked"] == blocked
    assert ledger(cfg, "live_exit_blocked")[-1]["error"] == detail
    with open(os.path.join(cfg.data_dir, "discord-alerts.jsonl"),
              encoding="utf-8") as fh:
        alert = json.loads(list(fh)[-1])
    assert alert["kind"] == "live-exit-blocked"
    assert alert["mint"] == MINT
    assert alert["error"] == detail


def test_ambiguous_live_sell_retains_position(cfg):
    trader = trader_with_position(cfg)
    qty = trader.positions[MINT].qty
    trader.executor = SellExecutor((False, "send outcome unknown", None),
                                   recovery_required=True)

    assert not run(trader.close(MINT, 0.0, "route-stop", 80.0, force=True))

    assert_failed_sell_retained(trader, cfg, qty, 0.0, 0)
    assert trader.positions[MINT].evidence["live_exit_blocked"]["error"] \
        == "send outcome unknown"


def test_success_without_operation_id_is_not_booked(cfg):
    trader = trader_with_position(cfg)
    qty = trader.positions[MINT].qty
    fill = {"qty": qty, "sol": 0.2, "src": "chain",
            "wallet_pre_token_raw": int(qty * 1_000_000),
            "wallet_post_token_raw": 0}
    trader.executor = SellExecutor((True, "SIG", fill))

    assert not run(trader.close(MINT, 2.0, "manual-test", 80.0))

    assert_failed_sell_retained(trader, cfg, qty, 0.0, 0)
    assert "operation_id" in trader.positions[MINT].evidence[
        "live_exit_blocked"]["error"]


def test_failed_live_sell_can_retry_and_book_chain_fill(cfg):
    trader = trader_with_position(cfg)
    qty = trader.positions[MINT].qty
    executor = SellExecutor((False, "no exit route", None))
    trader.executor = executor
    assert not run(trader.close(MINT, 0.0, "route-stop", 80.0, force=True))

    executor.result = (True, "SIG", {
        "qty": qty, "sol": 0.2, "src": "chain",
        "wallet_pre_token_raw": int(qty * 1_000_000),
        "wallet_post_token_raw": 0, "operation_id": "sell-op-1",
    })
    trader.positions[MINT].evidence["live_exit_blocked"]["retry_at"] = 0.0
    assert run(trader.close(MINT, 2.0, "route-stop", 80.0, force=True))

    assert MINT not in trader.positions
    assert ledger(cfg, "close")[-1]["operation_id"] == "sell-op-1"
    assert executor.booked == ["sell-op-1"]


def test_automatic_live_sell_honors_persisted_retry_backoff(cfg):
    trader = trader_with_position(cfg)
    qty = trader.positions[MINT].qty
    executor = SellExecutor((False, "temporary route failure", None))
    trader.executor = executor

    assert not run(trader.close(MINT, 0.5, "trailing-stop", 80.0))
    blocked = trader.positions[MINT].evidence["live_exit_blocked"]
    assert blocked["retry_at"] > blocked["last_at"]
    assert executor.sell_calls == 1

    executor.result = (True, "SIG", {
        "qty": qty, "sol": 0.2, "src": "chain",
        "wallet_pre_token_raw": int(qty * 1_000_000),
        "wallet_post_token_raw": 0, "operation_id": "sell-op-backoff",
    })
    assert not run(trader.close(MINT, 0.5, "trailing-stop", 80.0))
    assert executor.sell_calls == 1

    blocked["retry_at"] = 0.0
    assert run(trader.close(MINT, 0.5, "trailing-stop", 80.0))
    assert executor.sell_calls == 2


def test_automatic_live_sell_stops_at_attempt_ceiling_but_manual_bypasses(cfg):
    trader = trader_with_position(cfg)
    qty = trader.positions[MINT].qty
    executor = SellExecutor((False, "temporary route failure", None))
    trader.executor = executor
    messages = []
    trader.log = messages.append

    for _ in range(8):
        blocked = trader.positions[MINT].evidence.get("live_exit_blocked", {})
        blocked["retry_at"] = 0.0
        assert not run(trader.close(MINT, 0.5, "trailing-stop", 80.0))

    blocked = trader.positions[MINT].evidence["live_exit_blocked"]
    assert blocked["attempts"] == 8
    assert blocked["retry_exhausted"] is True
    assert blocked["retry_at"] == 0.0
    assert executor.sell_calls == 8
    assert ledger(cfg, "live_exit_blocked")[-1]["retry_exhausted"] is True
    with open(os.path.join(cfg.data_dir, "discord-alerts.jsonl"),
              encoding="utf-8") as fh:
        alerts = [json.loads(line) for line in fh
                  if json.loads(line).get("kind") == "live-exit-blocked"]
    assert alerts[-1]["retry_exhausted"] is True
    assert alerts[-1]["attempts"] == 8
    assert "manual action required" in messages[-1]

    assert not run(trader.close(MINT, 0.5, "trailing-stop", 80.0))
    assert executor.sell_calls == 8

    executor.result = (True, "SIG", {
        "qty": qty, "sol": 0.2, "src": "chain",
        "wallet_pre_token_raw": int(qty * 1_000_000),
        "wallet_post_token_raw": 0, "operation_id": "sell-op-manual",
    })
    assert run(trader.close(MINT, 0.5, "manual-full", 80.0))
    assert executor.sell_calls == 9


def test_force_rug_exit_cannot_bypass_automatic_retry_ceiling(cfg):
    trader = trader_with_position(cfg)
    executor = SellExecutor((False, "temporary route failure", None))
    trader.executor = executor

    for _ in range(8):
        blocked = trader.positions[MINT].evidence.get("live_exit_blocked", {})
        blocked["retry_at"] = 0.0
        assert not run(trader.close(
            MINT, 0.0, "route-stop", 80.0, force=True))

    blocked = trader.positions[MINT].evidence["live_exit_blocked"]
    assert blocked["attempts"] == 8
    assert blocked["retry_exhausted"] is True
    assert executor.sell_calls == 8

    assert not run(trader.close(
        MINT, 0.0, "route-stop", 80.0, force=True))
    assert executor.sell_calls == 8


def test_urgent_rug_exit_supersedes_lower_priority_retry_backoff(cfg):
    trader = trader_with_position(cfg)
    qty = trader.positions[MINT].qty
    executor = SellExecutor((False, "temporary route failure", None))
    trader.executor = executor
    assert not run(trader.close(MINT, 0.5, "trailing-stop", 80.0))
    assert executor.sell_calls == 1

    executor.result = (True, "SIG", {
        "qty": qty, "sol": 0.2, "src": "chain",
        "wallet_pre_token_raw": int(qty * 1_000_000),
        "wallet_post_token_raw": 0, "operation_id": "urgent-rug-sell",
    })
    assert run(trader.close(
        MINT, 0.0, "route-stop", 80.0, force=True))
    assert executor.sell_calls == 2


def test_live_exit_blocked_alert_is_rendered_for_discord():
    embed = embed_alert({
        "kind": "live-exit-blocked", "mint": MINT, "symbol": "FAIL",
        "reason": "route-stop", "error": "no exit route", "attempts": 2,
    })
    assert embed is not None
    assert "LIVE EXIT BLOCKED" in embed["title"]
    assert "no exit route" in embed["description"]


def test_live_exit_blocked_alert_tolerates_malformed_attempt_count():
    embed = embed_alert({
        "kind": "live-exit-blocked", "mint": MINT, "symbol": "FAIL",
        "reason": "route-stop", "error": "no exit route",
        "attempts": "not-a-number",
    })
    assert embed is not None
    assert "attempts: **1**" in embed["description"]
