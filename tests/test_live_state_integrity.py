"""Fail-closed startup reconciliation for armed live trading.

All wallet and transaction evidence in this module is synthetic.  No test
loads a private key, signs a transaction, or calls a provider.
"""
import asyncio
import json
import math
import os
import stat
import time

import pytest

from memehound.live import LiveExecutor
from memehound.live_integrity import (
    LiveStateIntegrity,
    acknowledge_corrupt_state,
    initialize_live_state,
)
from memehound.live_recovery import LiveOperationJournal
from memehound.models import Token
from memehound.rpc import Rpc, TOKEN_2022, TOKEN_PROGRAM
from memehound.trader import Trader, TraderStateStatus


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


class KP:
    def pubkey(self):
        return "WALLET"


class HoldingsRpc:
    def __init__(self, holdings):
        self.holdings = holdings

    async def wallet_holdings(self, _wallet):
        return self.holdings


class FullHoldingsRpc(HoldingsRpc):
    async def wallet_balances(self, _wallet, mint):
        value = self.holdings["tokens"].get(mint, {"raw": 0})
        return {"lamports": self.holdings["lamports"],
                "token_raw": value["raw"]}


def _write_state(cfg, state):
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(os.path.join(cfg.data_dir, "trader_state.json"), "w",
              encoding="utf-8") as fh:
        json.dump(state, fh)


def _position(mint="MEME"):
    return {
        "mint": mint,
        "symbol": mint,
        "entry_price": 0.08,
        "qty": 1.0,
        "sol_in": 0.1,
        "usd_in": 8.0,
        "opened": time.time(),
        "reason": "copy:LEAD",
        "decimals": 6,
        "evidence": {"live_operation_id": "buy-op",
                     "wallet_token_raw": 1_000_000},
    }


@pytest.mark.parametrize(
    ("payload", "status", "detail"),
    [
        (None, TraderStateStatus.MISSING, "missing"),
        ("{not-json", TraderStateStatus.CORRUPT, "JSON"),
        ("[]", TraderStateStatus.CORRUPT, "top-level"),
    ],
)
def test_trader_state_load_has_explicit_missing_and_corrupt_results(
        cfg, payload, status, detail):
    if payload is not None:
        os.makedirs(cfg.data_dir, exist_ok=True)
        with open(os.path.join(cfg.data_dir, "trader_state.json"), "w",
                  encoding="utf-8") as fh:
            fh.write(payload)

    trader = Trader(cfg, cfg.data_dir)

    assert trader.state_load.status is status
    assert detail.lower() in trader.state_load.detail.lower()


@pytest.mark.parametrize(
    "state",
    [
        {"positions": {"GOOD": _position("GOOD"),
                       "LOST": {"mint": "LOST", "qty": "bad"}},
         "closed": []},
        {"positions": {"GOOD": _position("GOOD")},
         "closed": [_position("CLOSED"), {"qty": "bad"}]},
        {"positions": [_position("GOOD")], "closed": []},
    ],
)
def test_any_dropped_or_partially_valid_book_is_explicitly_partial(cfg, state):
    _write_state(cfg, state)

    trader = Trader(cfg, cfg.data_dir)

    assert trader.state_load.status is TraderStateStatus.PARTIAL
    assert trader.state_load.dropped_rows > 0
    assert not trader.positions
    assert trader.persist is False


def test_valid_empty_and_nonempty_books_load_without_drops(cfg):
    _write_state(cfg, {"positions": {"MEME": _position()}, "closed": []})

    trader = Trader(cfg, cfg.data_dir)

    assert trader.state_load.status is TraderStateStatus.VALID
    assert trader.state_load.dropped_rows == 0
    assert trader.positions["MEME"].qty == 1.0


def test_missing_paper_state_emits_durable_warning_but_can_persist_fresh(cfg):
    messages = []

    trader = Trader(cfg, cfg.data_dir, log=messages.append)

    assert trader.state_load.status is TraderStateStatus.MISSING
    assert trader.persist is True
    assert any("MISSING" in message for message in messages)
    warning = os.path.join(cfg.data_dir, "state-integrity-warnings.jsonl")
    assert "MISSING" in open(warning, encoding="utf-8").read()


@pytest.mark.parametrize(
    "state",
    [
        {"positions": {"GOOD": _position("GOOD")}, "closed": [],
         "relook_last": []},
        {"positions": {"INF": {**_position("INF"),
                                "entry_price": math.inf}}, "closed": []},
        {"positions": {"NAN": {**_position("NAN"), "qty": math.nan}},
         "closed": []},
    ],
)
def test_malformed_auxiliary_or_nonfinite_position_state_fails_closed(cfg, state):
    _write_state(cfg, state)

    trader = Trader(cfg, cfg.data_dir)

    assert trader.state_load.status is TraderStateStatus.PARTIAL
    assert not trader.positions
    assert trader.persist is False


@pytest.mark.parametrize(("field", "value"), [
    ("relook_last", {"M": []}),
    ("conviction_last", {"M": float("inf")}),
    ("strike_opens", {"M": [1.0, float("nan")]}),
    ("fade_losses", {"M": ["yesterday"]}),
    ("holder_hist", {"M": [[1.0], [2.0, "many"]]}),
    ("rug_banned", {"M": [float("nan"), "rug"]}),
    ("leader_stats", {"W": [[1.0, float("inf")]]}),
])
def test_malformed_nested_auxiliary_state_rolls_back_without_constructor_crash(
        cfg, field, value):
    state = {"positions": {"GOOD": _position("GOOD")}, "closed": [],
             field: value}
    _write_state(cfg, state)

    trader = Trader(cfg, cfg.data_dir)

    assert trader.state_load.status is TraderStateStatus.PARTIAL
    assert not trader.positions
    assert trader.persist is False
    assert trader.state_load.quarantine_path


@pytest.mark.parametrize("state", [
    {},
    {"positions": {}},
    {"closed": []},
    {"positions": {}, "closed": {}, "unexpected": True},
])
def test_only_explicit_empty_positions_object_and_closed_array_are_valid(cfg,
                                                                         state):
    _write_state(cfg, state)
    assert Trader(cfg, cfg.data_dir).state_load.status is not \
        TraderStateStatus.VALID


def test_invalid_closed_row_is_found_even_beyond_retained_last_200(cfg):
    closed = [{**_position(f"C{i}"), "closed": time.time()}
              for i in range(201)]
    closed[0] = {"mint": "LOST"}
    _write_state(cfg, {"positions": {}, "closed": closed})

    trader = Trader(cfg, cfg.data_dir)

    assert trader.state_load.status is TraderStateStatus.PARTIAL
    assert not trader.closed
    assert trader.persist is False


@pytest.mark.parametrize("payload", [b"{broken", json.dumps({
    "positions": {"LOST": {"mint": "LOST", "qty": "bad"}},
    "closed": [],
}).encode()])
def test_corrupt_or_partial_state_is_quarantined_0600_and_never_overwritten(
        cfg, payload):
    os.makedirs(cfg.data_dir, exist_ok=True)
    path = os.path.join(cfg.data_dir, "trader_state.json")
    with open(path, "wb") as fh:
        fh.write(payload)

    trader = Trader(cfg, cfg.data_dir)
    quarantines = list(os.scandir(cfg.data_dir))
    quarantines = [entry.path for entry in quarantines
                   if entry.name.startswith("trader_state.json.quarantine-")]
    assert len(quarantines) == 1
    assert open(quarantines[0], "rb").read() == payload
    assert stat.S_IMODE(os.stat(quarantines[0]).st_mode) == 0o600

    trader.positions.clear()
    trader.save()

    assert open(path, "rb").read() == payload
    warning = os.path.join(cfg.data_dir, "state-integrity-warnings.jsonl")
    assert os.path.exists(warning)
    assert "PERSISTENCE DISABLED" in open(warning, encoding="utf-8").read()


def test_app_logging_exists_before_partial_trader_state_reports(cfg):
    from memehound.app import App

    _write_state(cfg, {"positions": {"LOST": {"mint": "LOST"}},
                       "closed": []})

    app = App(cfg)
    try:
        assert any("PERSISTENCE DISABLED" in line for line in app.loglines)
    finally:
        app.audit.close()


def test_app_routes_live_credential_status_into_feed_before_state_status(
        cfg, monkeypatch):
    from memehound.app import App

    def create(_cfg, _rpc, _flag, say):
        say("live credentials accepted; integrity verification pending")
        return None

    monkeypatch.setattr(LiveExecutor, "create", staticmethod(create))
    app = App(cfg)
    try:
        lines = list(app.loglines)
        credential = next(i for i, line in enumerate(lines)
                          if "live credentials accepted" in line)
        state = next(i for i, line in enumerate(lines)
                     if "STATE INTEGRITY MISSING" in line)
        assert credential < state
    finally:
        app.audit.close()


def test_wallet_holdings_enumerates_both_token_programs_and_aggregates_accounts():
    class FakeRpc(Rpc):
        def __init__(self):
            self.calls = []

        async def call(self, method, params):
            self.calls.append((method, params))
            if method == "getBalance":
                return {"value": 900_000_000}
            program = params[1]["programId"]
            if program == TOKEN_PROGRAM:
                return {"value": [
                    {"account": {"data": {"parsed": {"info": {
                        "mint": "MEME", "tokenAmount": {
                            "amount": "2", "decimals": 6}}}}}},
                    {"account": {"data": {"parsed": {"info": {
                        "mint": "MEME", "tokenAmount": {
                            "amount": "3", "decimals": 6}}}}}},
                ]}
            assert program == TOKEN_2022
            return {"value": [
                {"account": {"data": {"parsed": {"info": {
                    "mint": "NEW", "tokenAmount": {
                        "amount": "7", "decimals": 9}}}}}},
            ]}

    rpc = FakeRpc()

    holdings = run(rpc.wallet_holdings("WALLET"))

    assert holdings == {
        "lamports": 900_000_000,
        "tokens": {"MEME": {"raw": 5, "decimals": 6},
                   "NEW": {"raw": 7, "decimals": 9}},
    }
    assert [call[0] for call in rpc.calls] == [
        "getBalance", "getTokenAccountsByOwner", "getTokenAccountsByOwner"]


@pytest.mark.parametrize("sol", [{}, {"value": -1}])
def test_wallet_holdings_rejects_missing_or_negative_lamports(sol):
    class FakeRpc(Rpc):
        def __init__(self):
            pass

        async def call(self, method, _params):
            return sol if method == "getBalance" else {"value": []}

    assert run(FakeRpc().wallet_holdings("WALLET")) is None


@pytest.mark.parametrize(
    ("holdings", "reason"),
    [
        (None, "wallet holdings unavailable"),
        ({"lamports": 10, "tokens": {
            "DUST": {"raw": 1, "decimals": 6}}}, "wallet is not empty"),
    ],
)
def test_explicit_initialization_requires_proven_empty_wallet(
        cfg, holdings, reason):
    report = run(initialize_live_state(
        cfg, HoldingsRpc(holdings), "WALLET", acknowledge=True))

    assert not report.ok
    assert reason in report.reason
    assert not os.path.exists(os.path.join(cfg.data_dir,
                                           "live-state-integrity.json"))
    assert not os.path.exists(os.path.join(cfg.data_dir,
                                           "trader_state.json"))


def test_explicit_initialization_rejects_negative_sol_without_writing(cfg):
    report = run(initialize_live_state(
        cfg, HoldingsRpc({"lamports": -1, "tokens": {}}), "WALLET",
        acknowledge=True))

    assert not report.ok
    assert "wallet holdings unavailable" in report.reason
    assert not os.path.exists(os.path.join(cfg.data_dir,
                                           "trader_state.json"))


def test_initialization_is_deliberate_checks_journal_and_does_not_arm(cfg):
    holdings = {"lamports": 1_000_000_000, "tokens": {}}

    refused = run(initialize_live_state(
        cfg, HoldingsRpc(holdings), "WALLET", acknowledge=False))
    assert not refused.ok
    assert "acknowledgement" in refused.reason

    journal = LiveOperationJournal(cfg.data_dir)
    journal.prepare(side="BUY", mint="MEME", requested_raw=1,
                    wallet="WALLET", quote={}, context={})
    blocked = run(initialize_live_state(
        cfg, HoldingsRpc(holdings), "WALLET", acknowledge=True))
    assert not blocked.ok
    assert "unresolved operation" in blocked.reason

    os.unlink(journal.path)
    os.unlink(journal.marker_path)
    initialized = run(initialize_live_state(
        cfg, HoldingsRpc(holdings), "WALLET", acknowledge=True))
    assert initialized.ok
    assert initialized.reason == "initialized; live trading remains unarmed"
    assert Trader(cfg, cfg.data_dir).state_load.status is TraderStateStatus.VALID


def test_cli_initialization_helper_is_offline_capable_and_never_arms(cfg):
    from memehound.app import cmd_live_state_init

    report = run(cmd_live_state_init(
        cfg, "WALLET", acknowledge=True,
        rpc=HoldingsRpc({"lamports": 1_000_000_000, "tokens": {}})))

    assert report.ok
    assert report.reason == "initialized; live trading remains unarmed"
    baseline = json.load(open(os.path.join(
        cfg.data_dir, "live-state-integrity.json"), encoding="utf-8"))
    assert baseline["wallet"] == "WALLET"


def test_cli_initialization_uses_same_rpc_budget_and_failover_as_app(
        cfg, monkeypatch):
    from memehound import app as app_mod

    cfg._d["rpc_url"] = "PRIMARY"
    cfg._d["rpc_url_2"] = "SECONDARY"
    cfg._d["rpc_day_call_budget"] = 4321
    cfg._d["alchemy"] = {
        "failover_url": "ALCH-A", "failover_url_2": "ALCH-B"}
    seen = {}

    def make_rpc(url, **kwargs):
        seen.update({"url": url, **kwargs})
        return HoldingsRpc({"lamports": 1_000_000_000, "tokens": {}})

    monkeypatch.setattr(app_mod, "Rpc", make_rpc)

    report = run(app_mod.cmd_live_state_init(
        cfg, "WALLET", acknowledge=True))

    assert report.ok
    assert seen["url"] == "PRIMARY"
    assert seen["fallback_url"] == "SECONDARY"
    assert seen["day_call_budget"] == 4321
    assert seen["persist_path"] == os.path.join(
        cfg.data_dir, "rpc-calls-today.json")
    assert seen["extra_fallbacks"] == ["ALCH-A", "ALCH-B"]


@pytest.mark.parametrize("blocker", ["baseline", "live-ledger", "journal"])
def test_corrupt_state_acknowledgement_refuses_live_artifacts_without_mutation(
        cfg, blocker):
    os.makedirs(cfg.data_dir, exist_ok=True)
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    original = b"{corrupt-paper-state"
    with open(state_path, "wb") as fh:
        fh.write(original)
    if blocker == "baseline":
        with open(os.path.join(cfg.data_dir, "live-state-integrity.json"),
                  "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "wallet": "WALLET", "lamports": 1,
                       "tokens": {}}, fh)
    elif blocker == "live-ledger":
        with open(os.path.join(cfg.data_dir, "ledger.jsonl"), "w",
                  encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": "open", "mode": "LIVE",
                                 "mint": "MEME", "qty": 1, "sol": 0.1})
                     + "\n")
    else:
        with open(os.path.join(cfg.data_dir, "live-operations.jsonl"), "w",
                  encoding="utf-8") as fh:
            fh.write("live-evidence\n")
    before = {entry.name: open(entry.path, "rb").read()
              for entry in os.scandir(cfg.data_dir)}

    report = acknowledge_corrupt_state(cfg, acknowledge=True)

    assert not report.ok
    assert open(state_path, "rb").read() == original
    assert {entry.name: open(entry.path, "rb").read()
            for entry in os.scandir(cfg.data_dir)} == before


def test_reinitialization_never_rebinds_wallet_or_erases_valid_nonempty_state(cfg):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET-A", acknowledge=True)).ok
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    _write_state(cfg, {"positions": {"MEME": _position()}, "closed": []})
    original = open(state_path, "rb").read()

    rebound = run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET-B", acknowledge=True))

    assert not rebound.ok
    assert open(state_path, "rb").read() == original
    baseline = json.load(open(os.path.join(cfg.data_dir,
                                           "live-state-integrity.json"),
                              encoding="utf-8"))
    assert baseline["wallet"] == "WALLET-A"


def test_missing_state_blocks_live_and_prevents_quote_or_buy(cfg, monkeypatch):
    quote_calls = []

    async def quote(*_args, **_kwargs):
        quote_calls.append(True)
        return {"outAmount": "1"}

    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    rpc = HoldingsRpc({"lamports": 1_000_000_000, "tokens": {}})
    executor = LiveExecutor(cfg, rpc, KP())
    trader = Trader(cfg, cfg.data_dir, executor=executor)

    report = run(executor.verify_integrity(trader))
    token = Token(mint="MEME", symbol="MEME", price_usd=1.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True)
    ok, detail, fill = run(executor.buy(token, 0.1, context={}))

    assert not report.ok
    assert "MISSING" in report.reason
    assert (ok, fill) == (False, None)
    assert "integrity" in detail
    assert not quote_calls


def test_direct_live_close_refuses_before_verification_without_mutation(
        cfg, monkeypatch):
    _write_state(cfg, {"positions": {"MEME": _position()}, "closed": []})
    executor = LiveExecutor(
        cfg, HoldingsRpc({"lamports": 1_000_000_000, "tokens": {}}), KP())
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    original = open(os.path.join(cfg.data_dir, "trader_state.json"), "rb").read()

    assert not run(trader.close("MEME", 0.08, "manual-test", 80.0))

    assert trader.positions["MEME"].qty == 1.0
    assert open(os.path.join(cfg.data_dir, "trader_state.json"), "rb").read() == original
    assert not os.path.exists(os.path.join(cfg.data_dir, "ledger.jsonl"))
    assert not executor.journal.operations()


def test_direct_live_open_without_verification_has_zero_side_effects(
        cfg, monkeypatch):
    quote_calls = []

    async def quote(*_args, **_kwargs):
        quote_calls.append(True)
        return {"outAmount": "1"}

    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    executor = LiveExecutor(
        cfg, HoldingsRpc({"lamports": 1_000_000_000, "tokens": {}}), KP())
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)

    assert not run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))

    assert not quote_calls
    assert not trader.positions
    assert not executor.journal.operations()
    assert not os.path.exists(os.path.join(cfg.data_dir, "ledger.jsonl"))
    assert not os.path.exists(os.path.join(cfg.data_dir, "trader_state.json"))


@pytest.mark.parametrize("case", ["missing", "corrupt", "partial",
                                   "uninitialized", "wallet-mismatch"])
def test_real_app_watch_never_enters_loops_or_claims_armed_on_bad_state(
        cfg, case):
    from memehound.app import App

    if case == "corrupt":
        os.makedirs(cfg.data_dir, exist_ok=True)
        open(os.path.join(cfg.data_dir, "trader_state.json"), "wb").write(
            b"{broken")
    elif case == "partial":
        _write_state(cfg, {"positions": {"LOST": {"mint": "LOST"}},
                           "closed": []})
    elif case == "uninitialized":
        _write_state(cfg, {"positions": {}, "closed": []})
    elif case == "wallet-mismatch":
        empty = {"lamports": 1_000_000_000, "tokens": {}}
        assert run(initialize_live_state(
            cfg, HoldingsRpc(empty), "WALLET-A", acknowledge=True)).ok
    app = App(cfg)
    app.trader.executor = LiveExecutor(
        cfg, HoldingsRpc({"lamports": 1_000_000_000, "tokens": {}}), KP())
    try:
        with pytest.raises(RuntimeError, match="live state integrity blocked"):
            run(app.watch(minutes=0))
        assert not any("LIVE TRADING ARMED" in line for line in app.loglines)
        assert app.ws is None and app.poolfeed is None
    finally:
        app.audit.close()


@pytest.mark.parametrize("state_payload", [None, b"{broken", json.dumps({
    "positions": {"GOOD": _position("GOOD"),
                  "LOST": {"mint": "LOST", "qty": "bad"}},
    "closed": [],
}).encode()])
def test_invalid_state_precheck_never_replays_confirmed_pending_operation(
        cfg, state_payload):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    if state_payload is None:
        os.unlink(state_path)
        original = None
    else:
        with open(state_path, "wb") as fh:
            fh.write(state_payload)
        original = state_payload
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(
        side="BUY", mint="MEME", requested_raw=1, wallet="WALLET", quote={},
        context={"symbol": "MEME", "sol_price": 80.0, "decimals": 6})
    confirmed = journal.transition(op["id"], "confirmed", signature="SIG",
                                   observed_fill={
        "qty": 1.0, "sol": 0.1, "src": "chain",
        "wallet_post_token_raw": 1_000_000,
        "wallet_post_lamports": 900_000_000,
    })
    executor = LiveExecutor(cfg, HoldingsRpc(empty), KP(), journal=journal)
    trader = Trader(cfg, cfg.data_dir, executor=executor)

    report = run(executor.verify_integrity(trader))

    assert not report.ok
    assert journal.operations()[confirmed["id"]]["state"] == "confirmed"
    assert not os.path.exists(os.path.join(cfg.data_dir, "ledger.jsonl"))
    if original is None:
        assert not os.path.exists(state_path)
    else:
        assert open(state_path, "rb").read() == original


def test_initialized_wallet_must_match_the_later_armed_key(cfg):
    holdings = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(holdings), "WALLET-A", acknowledge=True)).ok

    report = run(LiveStateIntegrity(cfg.data_dir).verify(
        Trader(cfg, cfg.data_dir), LiveOperationJournal(cfg.data_dir),
        HoldingsRpc(holdings), "WALLET-B"))

    assert not report.ok
    assert "initialized wallet does not match armed key" in report.reason


def test_unexplained_wallet_token_is_durable_recovery_item_without_fake_price(cfg):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    trader = Trader(cfg, cfg.data_dir)
    rpc = HoldingsRpc({"lamports": 1_000_000_000, "tokens": {
        "UNKNOWN": {"raw": 12, "decimals": 6}}})
    gate = LiveStateIntegrity(cfg.data_dir)

    report = run(gate.verify(
        trader, LiveOperationJournal(cfg.data_dir), rpc, "WALLET"))

    assert not report.ok
    assert "unexplained wallet token" in report.reason
    recovery_path = os.path.join(cfg.data_dir, "live-state-recovery.json")
    recovery = json.load(open(recovery_path, encoding="utf-8"))
    assert recovery["items"] == [{
        "kind": "unexplained_wallet_token", "mint": "UNKNOWN",
        "raw": 12, "decimals": 6,
    }]
    assert "entry_price" not in json.dumps(recovery)


def test_saved_position_missing_from_wallet_and_live_ledger_blocks(cfg):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    _write_state(cfg, {"positions": {"MEME": _position()}, "closed": []})
    trader = Trader(cfg, cfg.data_dir)

    report = run(LiveStateIntegrity(cfg.data_dir).verify(
        trader, LiveOperationJournal(cfg.data_dir), HoldingsRpc(empty),
        "WALLET"))

    assert not report.ok
    assert "saved position absent from wallet" in report.reason


def test_valid_book_ledger_wallet_baseline_and_journal_reconcile_idempotently(cfg):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    trader = Trader(cfg, cfg.data_dir)
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(
        side="BUY", mint="MEME", requested_raw=100_000_000,
        requested_notional_sol=0.1, wallet="WALLET", quote={},
        context={"symbol": "MEME", "reason": "copy:LEAD",
                 "sol_price": 80.0, "decimals": 6})
    fill = {
        "qty": 100.0, "sol": 0.1, "src": "chain", "block_time": 1000.0,
        "wallet_pre_token_raw": 0, "wallet_post_token_raw": 100_000_000,
        "wallet_pre_lamports": 1_000_000_000,
        "wallet_post_lamports": 900_000_000,
    }
    confirmed = journal.transition(
        op["id"], "confirmed", signature="SIG", observed_fill=fill)
    assert run(trader.recover_live_operation(confirmed))
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.advance_operation(confirmed)
    journal.transition(op["id"], "booked")
    holdings = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": 100_000_000, "decimals": 6}}}

    first = run(gate.verify(trader, journal, HoldingsRpc(holdings), "WALLET"))
    recovery_path = os.path.join(cfg.data_dir, "live-state-recovery.json")
    first_bytes = open(recovery_path, "rb").read()
    restarted = Trader(cfg, cfg.data_dir)
    second = run(LiveStateIntegrity(cfg.data_dir).verify(
        restarted, LiveOperationJournal(cfg.data_dir), HoldingsRpc(holdings),
        "WALLET"))

    assert first.ok and second.ok
    assert first == second
    assert open(recovery_path, "rb").read() == first_bytes


def test_valid_wallet_and_book_still_block_when_live_ledger_is_inconsistent(cfg):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    _write_state(cfg, {"positions": {"MEME": _position()}, "closed": []})
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.replace_baseline("WALLET", {
        "lamports": 1_000_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}},
    })
    holdings = {"lamports": 1_000_000_000, "tokens": {
        "MEME": {"raw": 1_000_000, "decimals": 6}}}

    report = run(gate.verify(
        Trader(cfg, cfg.data_dir), LiveOperationJournal(cfg.data_dir),
        HoldingsRpc(holdings), "WALLET"))

    assert not report.ok
    kinds = {dict((key, json.loads(value)) for key, value in item)["kind"]
             for item in report.items}
    assert "ledger_position_mismatch" in kinds


def test_confirmed_fill_advances_baseline_before_trader_state_save(cfg, monkeypatch):
    order = []

    class Executor:
        journal = object()

        async def buy(self, _token, _sol, *, context):
            return True, "SIG", {
                "qty": 100.0, "sol": 0.1, "src": "chain",
                "operation_id": "buy-op", "block_time": 1000.0,
                "wallet_pre_token_raw": 0,
                "wallet_post_token_raw": 100_000_000,
                "wallet_pre_lamports": 1_000_000_000,
                "wallet_post_lamports": 900_000_000,
            }

        def validate_integrity_transition(self, operation_id):
            assert operation_id == "buy-op"

        def advance_integrity(self, operation_id):
            assert operation_id == "buy-op"
            order.append("baseline")

        def mark_booked(self, _operation_id):
            order.append("booked")

    trader = Trader(cfg, cfg.data_dir, executor=Executor())
    monkeypatch.setattr(trader, "save", lambda: order.append("state"))
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)

    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))

    assert order == ["baseline", "state", "booked"]


@pytest.mark.parametrize("bad_row", [
    {"kind": "live_buy_failed", "mint": "MEME", "mode": "LIVE"},
    {"kind": "open", "mint": "OTHER", "mode": "LIVE", "qty": 1.0,
     "sol": 0.1},
    {"kind": "close", "mint": "MEME", "mode": "LIVE",
     "filled_qty": 1.0, "booked_full": True},
    {"kind": "open", "mint": "MEME", "mode": "LIVE", "qty": 1.0,
     "sol": 0.1, "signature": "WRONG"},
])
def test_booked_operation_requires_one_matching_trade_ledger_row(cfg, bad_row):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(side="BUY", mint="MEME", requested_raw=1,
                         wallet="WALLET", quote={}, context={"decimals": 6})
    journal.transition(op["id"], "confirmed", signature="SIG",
                       observed_fill={"qty": 1.0, "sol": 0.1,
                                      "wallet_post_token_raw": 1_000_000,
                                      "wallet_post_lamports": 900_000_000})
    journal.transition(op["id"], "booked")
    row = {**bad_row, "operation_id": op["id"]}
    with open(os.path.join(cfg.data_dir, "ledger.jsonl"), "w",
              encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    position = _position()
    position["evidence"]["live_operation_id"] = op["id"]
    position["evidence"]["wallet_token_raw"] = 1_000_000
    _write_state(cfg, {"positions": {"MEME": position}, "closed": [],
                       "live_booked_ops": [op["id"]]})
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.replace_baseline("WALLET", {
        "lamports": 900_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}})
    holdings = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": 1_000_000, "decimals": 6}}}

    report = run(gate.verify(Trader(cfg, cfg.data_dir), journal,
                             HoldingsRpc(holdings), "WALLET"))

    kinds = {dict((key, json.loads(value)) for key, value in item)["kind"]
             for item in report.items}
    assert "journal_ledger_mismatch" in kinds


def test_exact_raw_evidence_handles_amount_above_float_integer_precision(cfg):
    raw = 9_007_199_254_740_993
    position = _position()
    position["qty"] = raw / 1_000_000
    position["evidence"]["wallet_token_raw"] = raw
    _write_state(cfg, {"positions": {"MEME": position}, "closed": []})
    trader = Trader(cfg, cfg.data_dir)

    assert LiveStateIntegrity.position_raw(trader.positions["MEME"]) == raw
    trader.positions["MEME"].evidence["wallet_token_raw"] = raw - 1
    assert LiveStateIntegrity.position_raw(trader.positions["MEME"]) == raw - 1


def test_partial_sell_advances_exact_raw_remainder_idempotently(cfg):
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.replace_baseline("WALLET", {
        "lamports": 900_000_000,
        "tokens": {"MEME": {"raw": 10_000_001, "decimals": 6}}})
    operation = {
        "wallet": "WALLET", "mint": "MEME", "side": "SELL",
        "context": {}, "observed_fill": {
            "wallet_pre_token_raw": 10_000_001,
            "wallet_post_token_raw": 6_666_667,
            "wallet_pre_lamports": 900_000_000,
            "wallet_post_lamports": 950_000_000,
        },
    }

    gate.advance_operation(operation)
    first = open(gate.path, "rb").read()
    gate.advance_operation(operation)

    baseline = json.load(open(gate.path, encoding="utf-8"))
    assert baseline["tokens"]["MEME"]["raw"] == 6_666_667
    assert open(gate.path, "rb").read() == first


def test_one_base_unit_inbound_dust_does_not_strand_confirmed_sell(cfg):
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.replace_baseline("WALLET", {
        "lamports": 900_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}})
    operation = {
        "wallet": "WALLET", "mint": "MEME", "side": "SELL",
        "context": {"decimals": 6}, "observed_fill": {
            "wallet_pre_token_raw": 1_000_001,
            "wallet_post_token_raw": 1,
            "wallet_pre_lamports": 900_000_000,
            "wallet_post_lamports": 950_000_000,
        },
    }

    gate.validate_operation_transition(operation)
    gate.advance_operation(operation)

    baseline = json.load(open(gate.path, encoding="utf-8"))
    assert baseline["tokens"] == {}


def test_one_raw_unit_is_not_ignored_for_zero_decimal_token(cfg):
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.replace_baseline("WALLET", {
        "lamports": 900_000_000,
        "tokens": {"MEME": {"raw": 1, "decimals": 0}}})
    operation = {
        "wallet": "WALLET", "mint": "MEME", "side": "SELL",
        "context": {"decimals": 0}, "observed_fill": {
            "wallet_pre_token_raw": 2,
            "wallet_post_token_raw": 1,
            "wallet_pre_lamports": 900_000_000,
            "wallet_post_lamports": 950_000_000,
        },
    }

    with pytest.raises(RuntimeError, match="pre-state differs"):
        gate.validate_operation_transition(operation)


def test_failed_chain_transaction_advances_only_the_burned_fee(cfg):
    gate = LiveStateIntegrity(cfg.data_dir)
    advance = getattr(gate, "advance_failed_operation", None)
    assert callable(advance)
    before = {"lamports": 1_000_000_000,
              "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}}
    gate.replace_baseline("WALLET", before)
    after = {"lamports": 999_995_000, "tokens": before["tokens"]}

    fee = advance("WALLET", after, fee_lamports=5_000,
                  tx_pre_lamports=1_000_000_000,
                  tx_post_lamports=999_995_000)

    assert fee == 5_000
    baseline = json.load(open(gate.path, encoding="utf-8"))
    assert baseline["lamports"] == 999_995_000
    assert baseline["tokens"] == before["tokens"]


def test_failed_chain_transaction_refuses_token_balance_change(cfg):
    gate = LiveStateIntegrity(cfg.data_dir)
    advance = getattr(gate, "advance_failed_operation", None)
    assert callable(advance)
    gate.replace_baseline("WALLET", {
        "lamports": 1_000_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}})

    with pytest.raises(RuntimeError, match="token balances changed"):
        advance("WALLET", {
            "lamports": 999_995_000,
            "tokens": {"MEME": {"raw": 900_000, "decimals": 6}}},
            fee_lamports=5_000, tx_pre_lamports=1_000_000_000,
            tx_post_lamports=999_995_000)


def test_failed_chain_transaction_refuses_sol_delta_larger_than_proven_fee(cfg):
    gate = LiveStateIntegrity(cfg.data_dir)
    before = {"lamports": 1_000_000_000,
              "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}}
    gate.replace_baseline("WALLET", before)

    with pytest.raises(RuntimeError, match="wallet state differs"):
        gate.advance_failed_operation(
            "WALLET", {"lamports": 899_995_000, "tokens": before["tokens"]},
            fee_lamports=5_000, tx_pre_lamports=1_000_000_000,
            tx_post_lamports=999_995_000)


def test_normal_live_buy_and_partial_sell_persist_exact_raw_and_restart_clean(
        cfg, monkeypatch):
    pre = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    executor = LiveExecutor(cfg, HoldingsRpc(pre), KP(), journal=journal)
    executor.integrity_verified = True
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    save = trader.save
    baselines_seen_before_save = []

    def observed_save():
        baseline = json.load(open(executor.integrity.path, encoding="utf-8"))
        baselines_seen_before_save.append(
            baseline["tokens"].get("MEME", {}).get("raw", 0))
        save()

    monkeypatch.setattr(trader, "save", observed_save)
    buy = journal.prepare(
        side="BUY", mint="MEME", requested_raw=100_000_000,
        requested_notional_sol=0.1, wallet="WALLET", quote={},
        context={"symbol": "MEME", "reason": "copy:LEAD",
                 "sol_price": 80.0, "decimals": 6})
    buy_fill = {"qty": 100.0, "sol": 0.1, "src": "chain",
                "wallet_pre_token_raw": 0,
                "wallet_post_token_raw": 100_000_000,
                "wallet_pre_lamports": 1_000_000_000,
                "wallet_post_lamports": 900_000_000}
    journal.transition(buy["id"], "confirmed", signature="BUY-SIG",
                       observed_fill=buy_fill)

    async def buy_call(*_args, **_kwargs):
        return True, "BUY-SIG", {**buy_fill, "operation_id": buy["id"]}

    monkeypatch.setattr(executor, "buy", buy_call)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    assert trader.positions["MEME"].evidence["wallet_token_raw"] == 100_000_000

    sell = journal.prepare(
        side="SELL", mint="MEME", requested_raw=50_000_000,
        requested_fraction=0.5, wallet="WALLET", quote={},
        context={"why": "manual-partial", "sol_price": 80.0,
                 "fraction": 0.5, "price": 0.12, "price_src": "chain"})
    sell_fill = {"qty": 33.333333, "sol": 0.05, "src": "chain",
                 "wallet_pre_token_raw": 100_000_000,
                 "wallet_post_token_raw": 66_666_667,
                 "wallet_pre_lamports": 900_000_000,
                 "wallet_post_lamports": 950_000_000}
    journal.transition(sell["id"], "confirmed", signature="SELL-SIG",
                       observed_fill=sell_fill)

    async def sell_call(*_args, **_kwargs):
        return True, "SELL-SIG", {**sell_fill, "operation_id": sell["id"]}

    monkeypatch.setattr(executor, "sell", sell_call)
    assert run(trader.close("MEME", 0.12, "manual-partial", 80.0,
                            fraction=0.5))
    assert trader.positions["MEME"].evidence["wallet_token_raw"] == 66_666_667
    close_row = next(row for row in trader._iter_ledger_rows()
                     if row.get("operation_id") == sell["id"])
    assert close_row["wallet_pre_token_raw"] == 100_000_000
    assert close_row["wallet_post_token_raw"] == 66_666_667
    assert close_row["filled_raw"] == 33_333_333
    assert baselines_seen_before_save == [100_000_000, 66_666_667]
    post = {"lamports": 950_000_000, "tokens": {
        "MEME": {"raw": 66_666_667, "decimals": 6}}}
    restarted = Trader(cfg, cfg.data_dir)

    report = run(LiveStateIntegrity(cfg.data_dir).verify(
        restarted, LiveOperationJournal(cfg.data_dir), HoldingsRpc(post),
        "WALLET"))

    assert report.ok


def test_normal_live_buy_persists_exact_raw_above_float_integer_limit(
        cfg, monkeypatch):
    raw = 9_007_199_254_740_993
    pre = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    executor = LiveExecutor(cfg, HoldingsRpc(pre), KP(), journal=journal)
    executor.integrity_verified = True
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    op = journal.prepare(side="BUY", mint="MEME", requested_raw=1,
                         wallet="WALLET", quote={}, context={"symbol": "MEME",
                         "sol_price": 80.0, "decimals": 6})
    fill = {"qty": raw / 1_000_000, "sol": 0.1, "src": "chain",
            "wallet_pre_token_raw": 0,
            "wallet_post_token_raw": raw,
            "wallet_pre_lamports": 1_000_000_000,
            "wallet_post_lamports": 900_000_000}
    journal.transition(op["id"], "confirmed", signature="SIG",
                       observed_fill=fill)

    async def buy_call(*_args, **_kwargs):
        return True, "SIG", {**fill, "operation_id": op["id"]}

    monkeypatch.setattr(executor, "buy", buy_call)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)

    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    restarted = Trader(cfg, cfg.data_dir)

    assert restarted.positions["MEME"].evidence["wallet_token_raw"] == raw
    post = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": raw, "decimals": 6}}}
    assert run(LiveStateIntegrity(cfg.data_dir).verify(
        restarted, LiveOperationJournal(cfg.data_dir), HoldingsRpc(post),
        "WALLET")).ok
    post["tokens"]["MEME"]["raw"] -= 1
    mismatch = run(LiveStateIntegrity(cfg.data_dir).verify(
        restarted, LiveOperationJournal(cfg.data_dir), HoldingsRpc(post),
        "WALLET"))
    assert not mismatch.ok
    assert "quantity" in mismatch.reason


def test_recovered_buy_advances_baseline_before_state_and_is_idempotent(cfg,
                                                                         monkeypatch):
    pre = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(
        side="BUY", mint="MEME", requested_raw=100_000_000,
        wallet="WALLET", quote={}, context={"symbol": "MEME",
        "reason": "copy:LEAD", "sol_price": 80.0, "decimals": 6})
    fill = {"qty": 100.0, "sol": 0.1, "src": "chain",
            "wallet_pre_token_raw": 0,
            "wallet_post_token_raw": 100_000_000,
            "wallet_pre_lamports": 1_000_000_000,
            "wallet_post_lamports": 900_000_000}
    journal.transition(op["id"], "confirmed", signature="SIG",
                       observed_fill=fill)
    post = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": 100_000_000, "decimals": 6}}}
    executor = LiveExecutor(cfg, FullHoldingsRpc(post), KP(), journal=journal)
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    save = trader.save
    observations = []

    def observed_save():
        baseline = json.load(open(executor.integrity.path, encoding="utf-8"))
        observations.append(baseline["tokens"].get("MEME", {}).get("raw"))
        save()

    monkeypatch.setattr(trader, "save", observed_save)

    first = run(executor.verify_integrity(trader))
    second = run(executor.verify_integrity(trader))

    assert first.ok and second.ok
    assert observations and observations[0] == 100_000_000
    assert journal.operations()[op["id"]]["state"] == "booked"


def test_recovered_partial_sell_persists_exact_raw_remainder(cfg):
    # Build the durable bought state through the same recovered path first.
    pre = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    buy = journal.prepare(side="BUY", mint="MEME", requested_raw=100_000_000,
                          wallet="WALLET", quote={}, context={"symbol": "MEME",
                          "sol_price": 80.0, "decimals": 6})
    buy_fill = {"qty": 100.0, "sol": 0.1, "src": "chain",
                "wallet_pre_token_raw": 0,
                "wallet_post_token_raw": 100_000_000,
                "wallet_pre_lamports": 1_000_000_000,
                "wallet_post_lamports": 900_000_000}
    journal.transition(buy["id"], "confirmed", signature="BUY-SIG",
                       observed_fill=buy_fill)
    bought = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": 100_000_000, "decimals": 6}}}
    first_executor = LiveExecutor(cfg, FullHoldingsRpc(bought), KP(), journal=journal)
    trader = Trader(cfg, cfg.data_dir, executor=first_executor)
    assert run(first_executor.verify_integrity(trader)).ok

    sell = journal.prepare(side="SELL", mint="MEME", requested_raw=50_000_000,
                           requested_fraction=0.5, wallet="WALLET", quote={},
                           context={"why": "recovered-partial",
                                    "sol_price": 80.0, "fraction": 0.5,
                                    "price": 0.12, "price_src": "chain"})
    sell_fill = {"qty": 33.333333, "sol": 0.05, "src": "chain",
                 "wallet_pre_token_raw": 100_000_000,
                 "wallet_post_token_raw": 66_666_667,
                 "wallet_pre_lamports": 900_000_000,
                 "wallet_post_lamports": 950_000_000}
    journal.transition(sell["id"], "confirmed", signature="SELL-SIG",
                       observed_fill=sell_fill)
    post = {"lamports": 950_000_000, "tokens": {
        "MEME": {"raw": 66_666_667, "decimals": 6}}}
    recovered = LiveExecutor(cfg, FullHoldingsRpc(post), KP(), journal=journal)
    restarted = Trader(cfg, cfg.data_dir, executor=recovered)

    assert run(recovered.verify_integrity(restarted)).ok
    assert restarted.positions["MEME"].evidence["wallet_token_raw"] == 66_666_667
    close_row = next(row for row in restarted._iter_ledger_rows()
                     if row.get("operation_id") == sell["id"])
    assert close_row["wallet_pre_token_raw"] == 100_000_000
    assert close_row["wallet_post_token_raw"] == 66_666_667
    assert close_row["filled_raw"] == 33_333_333


def test_corrupt_paper_state_requires_separate_ack_and_preserves_quarantine(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    path = os.path.join(cfg.data_dir, "trader_state.json")
    payload = b"{broken"
    open(path, "wb").write(payload)
    trader = Trader(cfg, cfg.data_dir)
    quarantine = trader.state_load.quarantine_path

    refused = acknowledge_corrupt_state(cfg, acknowledge=False)
    accepted = acknowledge_corrupt_state(cfg, acknowledge=True)

    assert not refused.ok and accepted.ok
    assert open(quarantine, "rb").read() == payload
    assert Trader(cfg, cfg.data_dir).state_load.status is TraderStateStatus.VALID


def test_terminal_operation_for_other_wallet_blocks_integrity(cfg):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(side="BUY", mint="MEME", requested_raw=1,
                         wallet="OTHER", quote={}, context={})
    journal.transition(op["id"], "abandoned")

    report = run(LiveStateIntegrity(cfg.data_dir).verify(
        Trader(cfg, cfg.data_dir), journal, HoldingsRpc(empty), "WALLET"))

    assert not report.ok
    assert "saved state" in report.reason


def test_duplicate_operation_id_across_rotated_and_live_ledger_blocks(cfg):
    empty = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(side="BUY", mint="MEME", requested_raw=1,
                         wallet="WALLET", quote={}, context={"decimals": 6})
    fill = {"qty": 1.0, "sol": 0.1,
            "wallet_post_token_raw": 1_000_000,
            "wallet_post_lamports": 900_000_000}
    journal.transition(op["id"], "confirmed", signature="SIG",
                       observed_fill=fill)
    journal.transition(op["id"], "booked")
    row = {"kind": "open", "mode": "LIVE", "mint": "MEME",
           "qty": 1.0, "sol": 0.1, "signature": "SIG",
           "operation_id": op["id"]}
    for name in ("ledger.jsonl.20260806010101", "ledger.jsonl"):
        with open(os.path.join(cfg.data_dir, name), "w", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    position = _position()
    position["evidence"] = {"live_operation_id": op["id"],
                            "wallet_token_raw": 1_000_000}
    _write_state(cfg, {"positions": {"MEME": position}, "closed": [],
                       "live_booked_ops": [op["id"]]})
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.replace_baseline("WALLET", {"lamports": 900_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}})
    post = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": 1_000_000, "decimals": 6}}}

    report = run(gate.verify(Trader(cfg, cfg.data_dir), journal,
                             HoldingsRpc(post), "WALLET"))

    kinds = {dict((key, json.loads(value)) for key, value in item)["kind"]
             for item in report.items}
    assert "journal_ledger_mismatch" in kinds


def test_rotated_open_and_current_exact_partial_close_verify_as_one_book(cfg):
    pre = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    buy = journal.prepare(side="BUY", mint="MEME", requested_raw=100_000_000,
                          wallet="WALLET", quote={}, context={"decimals": 6})
    journal.transition(buy["id"], "confirmed", signature="BUY-SIG",
                       observed_fill={"qty": 100.0, "sol": 0.1,
                           "wallet_pre_token_raw": 0,
                           "wallet_post_token_raw": 100_000_000,
                           "wallet_pre_lamports": 1_000_000_000,
                           "wallet_post_lamports": 900_000_000})
    journal.transition(buy["id"], "booked")
    sell = journal.prepare(side="SELL", mint="MEME",
                           requested_raw=33_333_333, wallet="WALLET",
                           quote={}, context={"fraction": 0.5})
    journal.transition(sell["id"], "confirmed", signature="SELL-SIG",
                       observed_fill={"qty": 33.333333, "sol": 0.05,
                           "wallet_pre_token_raw": 100_000_000,
                           "wallet_post_token_raw": 66_666_667,
                           "wallet_pre_lamports": 900_000_000,
                           "wallet_post_lamports": 950_000_000})
    journal.transition(sell["id"], "booked")
    rows = {
        "ledger.jsonl.1": {
            "kind": "open", "mode": "LIVE", "mint": "MEME",
            "qty": 100.0, "sol": 0.1, "operation_id": buy["id"],
            "signature": "BUY-SIG"},
        "ledger.jsonl": {
            "kind": "close", "mode": "LIVE", "mint": "MEME",
            "filled_qty": 33.333333, "booked_full": False,
            "operation_id": sell["id"], "signature": "SELL-SIG",
            "wallet_pre_token_raw": 100_000_000,
            "wallet_post_token_raw": 66_666_667,
            "filled_raw": 33_333_333},
    }
    for name, row in rows.items():
        with open(os.path.join(cfg.data_dir, name), "w", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    position = _position()
    position["qty"] = 66.666667
    position["evidence"] = {"live_operation_id": buy["id"],
                            "wallet_token_raw": 66_666_667}
    _write_state(cfg, {"positions": {"MEME": position}, "closed": [],
                       "live_booked_ops": [buy["id"], sell["id"]]})
    post = {"lamports": 950_000_000, "tokens": {
        "MEME": {"raw": 66_666_667, "decimals": 6}}}
    LiveStateIntegrity(cfg.data_dir).replace_baseline("WALLET", post)

    report = run(LiveStateIntegrity(cfg.data_dir).verify(
        Trader(cfg, cfg.data_dir), journal, HoldingsRpc(post), "WALLET"))

    assert report.ok


def test_net_zero_orphan_live_ledger_operations_block(cfg):
    empty = {"lamports": 100, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    rows = [
        {"kind": "open", "mode": "LIVE", "mint": "MEME", "qty": 10.0,
         "sol": 1.0, "operation_id": "ORPHAN-BUY", "signature": "BUY"},
        {"kind": "close", "mode": "LIVE", "mint": "MEME",
         "filled_qty": 10.0, "booked_full": True,
         "operation_id": "ORPHAN-SELL", "signature": "SELL",
         "wallet_pre_token_raw": 10, "wallet_post_token_raw": 0,
         "filled_raw": 10},
    ]
    for name, row in (("ledger.jsonl.1", rows[0]),
                      ("ledger.jsonl", rows[1])):
        with open(os.path.join(cfg.data_dir, name), "w", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
    journal = LiveOperationJournal(cfg.data_dir)

    report = run(LiveStateIntegrity(cfg.data_dir).verify(
        Trader(cfg, cfg.data_dir), journal, HoldingsRpc(empty), "WALLET"))

    assert not report.ok
    mismatch_ids = {
        dict((key, json.loads(value)) for key, value in item).get("id")
        for item in report.items
        if dict((key, json.loads(value)) for key, value in item).get("kind")
        == "journal_ledger_mismatch"}
    assert mismatch_ids == {"ORPHAN-BUY", "ORPHAN-SELL"}


def test_conflicting_token_account_decimals_fail_wallet_inventory():
    class FakeRpc(Rpc):
        def __init__(self):
            pass

        async def call(self, method, params):
            if method == "getBalance":
                return {"value": 1}
            decimals = 6 if params[1]["programId"] == TOKEN_PROGRAM else 9
            return {"value": [{"account": {"data": {"parsed": {"info": {
                "mint": "MEME", "tokenAmount": {"amount": "1",
                                                    "decimals": decimals}
            }}}}}]}

    assert run(FakeRpc().wallet_holdings("WALLET")) is None


@pytest.mark.parametrize("bad", [True, 1.5, "1.0", "-1", "+1"])
def test_rpc_wallet_inventory_rejects_noncanonical_exact_integers(bad):
    class FakeRpc(Rpc):
        def __init__(self):
            pass

        async def call(self, method, _params):
            if method == "getBalance":
                return {"value": bad}
            return {"value": []}

    assert run(FakeRpc().wallet_holdings("WALLET")) is None


@pytest.mark.parametrize(("field", "bad"), [
    ("lamports", True), ("lamports", 1.5),
    ("token_raw", False), ("token_raw", 3.75), ("token_raw", "03"),
])
def test_rpc_single_mint_balances_reject_lossy_exact_integers(field, bad):
    class FakeRpc(Rpc):
        def __init__(self):
            pass

        async def call(self, method, _params):
            if method == "getBalance":
                return {"value": bad if field == "lamports" else 10}
            amount = bad if field == "token_raw" else "3"
            return {"value": [{"account": {"data": {"parsed": {"info": {
                "tokenAmount": {"amount": amount}
            }}}}}]}

    assert run(FakeRpc().wallet_balances("WALLET", "MEME")) is None


@pytest.mark.parametrize("field", ["lamports", "raw"])
def test_baseline_rejects_bool_and_nonintegral_numbers(cfg, field):
    os.makedirs(cfg.data_dir, exist_ok=True)
    baseline = {"version": 1, "wallet": "WALLET", "lamports": 1,
                "tokens": {"MEME": {"raw": 1, "decimals": 6}}}
    if field == "lamports":
        baseline[field] = True
    else:
        baseline["tokens"]["MEME"][field] = 1.5
    with open(os.path.join(cfg.data_dir, "live-state-integrity.json"), "w",
              encoding="utf-8") as fh:
        json.dump(baseline, fh)
    _write_state(cfg, {"positions": {}, "closed": []})

    report = LiveStateIntegrity(cfg.data_dir).precheck(
        Trader(cfg, cfg.data_dir), "WALLET")

    assert not report.ok
    assert "malformed" in report.reason


@pytest.mark.parametrize("delta", [-1, 1])
def test_one_lamport_wallet_drift_blocks_without_mutating_state(cfg, delta):
    baseline_holdings = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(baseline_holdings), "WALLET", acknowledge=True)).ok
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    baseline_path = os.path.join(cfg.data_dir, "live-state-integrity.json")
    before = {state_path: open(state_path, "rb").read(),
              baseline_path: open(baseline_path, "rb").read()}

    report = run(LiveStateIntegrity(cfg.data_dir).verify(
        Trader(cfg, cfg.data_dir), LiveOperationJournal(cfg.data_dir),
        HoldingsRpc({"lamports": 1_000_000_000 + delta, "tokens": {}}),
        "WALLET"))

    assert not report.ok
    kinds = {dict((key, json.loads(value)) for key, value in item)["kind"]
             for item in report.items}
    assert "wallet_sol_mismatch" in kinds
    assert open(state_path, "rb").read() == before[state_path]
    assert open(baseline_path, "rb").read() == before[baseline_path]


@pytest.mark.parametrize(("field", "bad"), [
    ("wallet_pre_lamports", 99),
    ("wallet_pre_lamports", True),
    ("wallet_pre_token_raw", 9),
    ("wallet_pre_token_raw", 10.5),
])
def test_operation_transition_requires_exact_durable_prestate(cfg, field, bad):
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.replace_baseline("WALLET", {"lamports": 100, "tokens": {
        "MEME": {"raw": 10, "decimals": 6}}})
    before = open(gate.path, "rb").read()
    fill = {"wallet_pre_lamports": 100, "wallet_post_lamports": 105,
            "wallet_pre_token_raw": 10, "wallet_post_token_raw": 5}
    fill[field] = bad
    operation = {"wallet": "WALLET", "mint": "MEME", "side": "SELL",
                 "context": {"decimals": 6}, "observed_fill": fill}

    with pytest.raises(RuntimeError, match="pre-state"):
        gate.advance_operation(operation)

    assert open(gate.path, "rb").read() == before


def test_confirmed_operation_prestate_mismatch_blocks_before_local_mutation(cfg):
    pre = {"lamports": 100, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(side="BUY", mint="MEME", requested_raw=10,
                         wallet="WALLET", quote={},
                         context={"symbol": "MEME", "sol_price": 1.0,
                                  "decimals": 0})
    journal.transition(op["id"], "confirmed", signature="SIG",
                       observed_fill={"qty": 10.0, "sol": 10.0,
                           "wallet_pre_lamports": 99,
                           "wallet_post_lamports": 90,
                           "wallet_pre_token_raw": 0,
                           "wallet_post_token_raw": 10})
    post = {"lamports": 90,
            "tokens": {"MEME": {"raw": 10, "decimals": 0}}}
    executor = LiveExecutor(cfg, FullHoldingsRpc(post), KP(), journal=journal)
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    baseline_path = os.path.join(cfg.data_dir, "live-state-integrity.json")
    before = {state_path: open(state_path, "rb").read(),
              baseline_path: open(baseline_path, "rb").read()}

    report = run(executor.verify_integrity(trader))

    assert not report.ok
    assert executor.integrity_verified is False
    assert journal.operations()[op["id"]]["state"] == "confirmed"
    assert not trader.positions
    assert not os.path.exists(os.path.join(cfg.data_dir, "ledger.jsonl"))
    assert open(state_path, "rb").read() == before[state_path]
    assert open(baseline_path, "rb").read() == before[baseline_path]


def test_all_live_booked_operation_ids_survive_save_restart_and_recovery(cfg):
    trader = Trader(cfg, cfg.data_dir)
    low_id = "00000000-low-operation"
    operation_ids = {low_id} | {f"z-{index:04d}" for index in range(2001)}
    trader._live_booked_ops = set(operation_ids)
    trader.save()

    restarted = Trader(cfg, cfg.data_dir)

    assert restarted._live_booked_ops == operation_ids
    before = open(os.path.join(cfg.data_dir, "trader_state.json"), "rb").read()
    assert run(restarted.recover_live_operation({
        "id": low_id, "state": "confirmed", "side": "BUY", "mint": "MEME",
    }))
    assert open(os.path.join(cfg.data_dir, "trader_state.json"), "rb").read() \
        == before
    assert not os.path.exists(os.path.join(cfg.data_dir, "ledger.jsonl"))


def test_live_constructor_never_heals_orphan_close_intent_before_verification(
        cfg):
    empty = {"lamports": 100, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(empty), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    buy = journal.prepare(side="BUY", mint="MEME", requested_raw=10,
                          wallet="WALLET", quote={}, context={"decimals": 6})
    journal.transition(buy["id"], "confirmed", signature="BUY-SIG",
                       observed_fill={"qty": 1.0, "sol": 0.1,
                           "wallet_pre_lamports": 100,
                           "wallet_post_lamports": 90,
                           "wallet_pre_token_raw": 0,
                           "wallet_post_token_raw": 1_000_000})
    journal.transition(buy["id"], "booked")
    position = _position()
    position["evidence"] = {"live_operation_id": buy["id"],
                            "wallet_token_raw": 1_000_000}
    _write_state(cfg, {"positions": {"MEME": position}, "closed": [],
                       "live_booked_ops": [buy["id"]]})
    bought = {"lamports": 90, "tokens": {
        "MEME": {"raw": 1_000_000, "decimals": 6}}}
    LiveStateIntegrity(cfg.data_dir).replace_baseline("WALLET", bought)
    ledger_rows = [
        {"kind": "open", "mode": "LIVE", "mint": "MEME", "qty": 1.0,
         "sol": 0.1, "operation_id": buy["id"], "signature": "BUY-SIG"},
        {"kind": "close", "mode": "LIVE", "mint": "MEME",
         "filled_qty": 1.0, "booked_full": True, "close_id": "STALE",
         "operation_id": "ORPHAN-SELL", "signature": "SELL-SIG",
         "wallet_pre_token_raw": 1_000_000,
         "wallet_post_token_raw": 0, "filled_raw": 1_000_000},
    ]
    with open(os.path.join(cfg.data_dir, "ledger.jsonl"), "w",
              encoding="utf-8") as fh:
        for row in ledger_rows:
            fh.write(json.dumps(row) + "\n")
    intent_path = os.path.join(cfg.data_dir, "close-intents.jsonl")
    with open(intent_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": "STALE", "mint": "MEME"}) + "\n")
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    before_state = open(state_path, "rb").read()
    before_intent = open(intent_path, "rb").read()
    executor = LiveExecutor(cfg, FullHoldingsRpc(bought), KP(), journal=journal)

    trader = Trader(cfg, cfg.data_dir, executor=executor)

    assert "MEME" in trader.positions
    assert open(state_path, "rb").read() == before_state
    assert open(intent_path, "rb").read() == before_intent
    report = run(executor.verify_integrity(trader))
    assert not report.ok
    assert executor.integrity_verified is False
    assert "MEME" in trader.positions
    assert open(state_path, "rb").read() == before_state


@pytest.mark.parametrize("row", [
    {"kind": "open", "mode": "PAPER", "mint": "MEME", "qty": 1.0,
     "sol": 0.1, "operation_id": "OP"},
    {"kind": "open", "mode": "LIVE", "mint": "MEME", "qty": float("nan"),
     "sol": 0.1, "operation_id": "OP"},
    {"kind": "open", "mode": "LIVE", "mint": "MEME", "qty": 1.0,
     "sol": float("inf"), "operation_id": "OP"},
])
def test_nonlive_operation_id_and_nonfinite_live_ledger_rows_block(cfg, row):
    _write_state(cfg, {"positions": {}, "closed": []})
    with open(os.path.join(cfg.data_dir, "ledger.jsonl"), "w",
              encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
    _ledger, _operations, errors = LiveStateIntegrity._ledger_state(
        Trader(cfg, cfg.data_dir))
    assert errors


def test_crash_before_baseline_persistence_recovers_without_state_overwrite(
        cfg, monkeypatch):
    pre = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    executor = LiveExecutor(cfg, HoldingsRpc(pre), KP(), journal=journal)
    executor.integrity_verified = True
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    op = journal.prepare(side="BUY", mint="MEME", requested_raw=1,
                         wallet="WALLET", quote={}, context={"symbol": "MEME",
                         "sol_price": 80.0, "decimals": 6})
    fill = {"qty": 1.0, "sol": 0.1, "src": "chain",
            "wallet_pre_token_raw": 0,
            "wallet_post_token_raw": 1_000_000,
            "wallet_pre_lamports": 1_000_000_000,
            "wallet_post_lamports": 900_000_000}
    journal.transition(op["id"], "confirmed", signature="SIG",
                       observed_fill=fill)

    async def buy_call(*_args, **_kwargs):
        return True, "SIG", {**fill, "operation_id": op["id"]}

    monkeypatch.setattr(executor, "buy", buy_call)
    monkeypatch.setattr(executor.integrity, "advance_operation",
                        lambda _operation: (_ for _ in ()).throw(
                            OSError("fault before baseline fsync")))
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    with pytest.raises(OSError, match="before baseline"):
        run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    assert not Trader(cfg, cfg.data_dir).positions
    assert journal.operations()[op["id"]]["state"] == "confirmed"

    post = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": 1_000_000, "decimals": 6}}}
    recovered = LiveExecutor(cfg, FullHoldingsRpc(post), KP(), journal=journal)
    restarted = Trader(cfg, cfg.data_dir, executor=recovered)
    assert run(recovered.verify_integrity(restarted)).ok


def test_crash_after_baseline_and_state_before_booked_restarts_once(
        cfg, monkeypatch):
    pre = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    executor = LiveExecutor(cfg, HoldingsRpc(pre), KP(), journal=journal)
    executor.integrity_verified = True
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    op = journal.prepare(side="BUY", mint="MEME", requested_raw=1,
                         wallet="WALLET", quote={}, context={"symbol": "MEME",
                         "sol_price": 80.0, "decimals": 6})
    fill = {"qty": 1.0, "sol": 0.1, "src": "chain",
            "wallet_pre_token_raw": 0,
            "wallet_post_token_raw": 1_000_000,
            "wallet_pre_lamports": 1_000_000_000,
            "wallet_post_lamports": 900_000_000}
    journal.transition(op["id"], "confirmed", signature="SIG",
                       observed_fill=fill)

    async def buy_call(*_args, **_kwargs):
        return True, "SIG", {**fill, "operation_id": op["id"]}

    monkeypatch.setattr(executor, "buy", buy_call)
    monkeypatch.setattr(executor, "mark_booked",
                        lambda _id: (_ for _ in ()).throw(OSError("book fault")))
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    assert journal.operations()[op["id"]]["state"] == "confirmed"

    post = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": 1_000_000, "decimals": 6}}}
    recovered = LiveExecutor(cfg, FullHoldingsRpc(post), KP(), journal=journal)
    restarted = Trader(cfg, cfg.data_dir, executor=recovered)
    assert run(recovered.verify_integrity(restarted)).ok
    assert len([row for row in restarted._ledger_trade_rows()
                if row.get("operation_id") == op["id"]]) == 1


def test_close_intent_healer_advances_stale_baseline_before_booking(cfg,
                                                                    monkeypatch):
    pre = {"lamports": 1_000_000_000, "tokens": {}}
    assert run(initialize_live_state(
        cfg, HoldingsRpc(pre), "WALLET", acknowledge=True)).ok
    journal = LiveOperationJournal(cfg.data_dir)
    buy = journal.prepare(side="BUY", mint="MEME", requested_raw=1,
                          wallet="WALLET", quote={}, context={"symbol": "MEME",
                          "sol_price": 80.0, "decimals": 6})
    buy_fill = {"qty": 1.0, "sol": 0.1, "src": "chain",
                "wallet_pre_token_raw": 0,
                "wallet_post_token_raw": 1_000_000,
                "wallet_pre_lamports": 1_000_000_000,
                "wallet_post_lamports": 900_000_000}
    journal.transition(buy["id"], "confirmed", signature="BUY-SIG",
                       observed_fill=buy_fill)
    bought = {"lamports": 900_000_000, "tokens": {
        "MEME": {"raw": 1_000_000, "decimals": 6}}}
    executor = LiveExecutor(cfg, FullHoldingsRpc(bought), KP(), journal=journal)
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    assert run(executor.verify_integrity(trader)).ok

    sell = journal.prepare(side="SELL", mint="MEME", requested_raw=1_000_000,
                           requested_fraction=1.0,
                           wallet="WALLET", quote={}, context={"why": "full",
                           "sol_price": 80.0, "fraction": 1.0,
                           "price": 0.12, "price_src": "chain"})
    sell_fill = {"qty": 1.0, "sol": 0.12, "src": "chain",
                 "wallet_pre_token_raw": 1_000_000,
                 "wallet_post_token_raw": 0,
                 "wallet_pre_lamports": 900_000_000,
                 "wallet_post_lamports": 1_020_000_000}
    confirmed = journal.transition(sell["id"], "confirmed",
                                   signature="SELL-SIG",
                                   observed_fill=sell_fill)
    monkeypatch.setattr(executor.integrity, "advance_operation",
                        lambda _operation: (_ for _ in ()).throw(
                            OSError("crash before close baseline")))
    with pytest.raises(OSError, match="close baseline"):
        run(trader.recover_live_operation(confirmed))

    post = {"lamports": 1_020_000_000, "tokens": {}}
    recovered = LiveExecutor(cfg, FullHoldingsRpc(post), KP(), journal=journal)
    restarted = Trader(cfg, cfg.data_dir, executor=recovered)
    report = run(recovered.verify_integrity(restarted))

    assert report.ok
    assert journal.operations()[sell["id"]]["state"] == "booked"
    assert "MEME" not in restarted.positions


@pytest.mark.parametrize(("raw", "fraction", "expected"), [
    (9_007_199_254_740_993, 1.0, 9_007_199_254_740_993),
    (9_007_199_254_740_993, 0.333333333333, 3_002_399_751_577_328),
    (1, 0.5, 0),
])
def test_live_sell_requested_raw_uses_exact_persisted_units(
        cfg, monkeypatch, raw, fraction, expected):
    class SellRpc(HoldingsRpc):
        async def mint_info(self, _mint):
            return None

    executor = LiveExecutor(
        cfg, SellRpc({"lamports": 1, "tokens": {}}), KP())
    executor.integrity_verified = True
    captured = []

    async def quote(_in, _out, amount, *_args, **_kwargs):
        captured.append(amount)
        return {"outAmount": "1"}

    async def stop(_quote, operation_id):
        executor.journal.transition(operation_id, "abandoned")
        return False, "stopped"

    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    monkeypatch.setattr(executor, "_swap", stop)
    position = Trader(cfg, cfg.data_dir).positions.get("MEME")
    if position is None:
        from memehound.models import Position
        position = Position(mint="MEME", symbol="MEME", entry_price=1.0,
                            qty=raw / 1_000_000, sol_in=0.1, usd_in=8.0,
                            opened=1.0, reason="test", decimals=6,
                            evidence={"wallet_token_raw": raw})

    ok, detail, _fill = run(executor.sell(position, fraction, context={}))

    assert not ok
    if expected:
        assert captured == [expected]
    else:
        assert captured == []
        assert detail == "nothing to sell"
