"""Durable recovery for live Solana swaps.

These tests never build, sign, or broadcast a transaction.  They exercise the
on-disk operation protocol and feed already-confirmed transaction evidence into
the same booking seam used after a normal live fill.
"""
import asyncio
import json
import os
import shutil
import stat
import sys
import types

import pytest

from memehound.live import LiveExecutor
from memehound.live_integrity import LiveStateIntegrity
from memehound.live_recovery import LiveOperationJournal
from memehound.models import Position, Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


class KP:
    def pubkey(self):
        return "WALLET"


class RecoveryRpc:
    def __init__(self, status=None, tx=None, balances=None, holdings=None,
                 block_height=None):
        self.status = status
        self.tx = tx
        self.balances = balances
        self.holdings = holdings
        self.current_block_height = block_height

    async def signature_status(self, _sig):
        return self.status

    async def transaction(self, _sig):
        return self.tx

    async def wallet_balances(self, _wallet, _mint):
        return self.balances

    async def wallet_holdings(self, _wallet):
        return self.holdings

    async def block_height(self):
        return self.current_block_height


class RecoveryBook:
    def __init__(self):
        self.applied = []

    async def recover_live_operation(self, operation):
        if operation["id"] not in self.applied:
            self.applied.append(operation["id"])
        return True


class BookingRecoveryExecutor(LiveExecutor):
    """Real reconcile state machine with wallet-integrity I/O isolated."""

    async def _wallet_state_matches(self, _operation):
        return True

    def validate_integrity_transition(self, _operation_id):
        return None

    def advance_integrity(self, _operation_id):
        return None


def prepared(side="BUY", **extra):
    row = {
        "side": side,
        "mint": "MEME",
        "requested_raw": 100_000_000,
        "wallet": "WALLET",
        "quote": {"inAmount": "100000000", "outAmount": "1000000"},
        "context": {"sol_price": 80.0, "decimals": 6},
    }
    row.update(extra)
    return row


def failed_tx(*, pre_lamports=1_000_000_000, fee_lamports=5_000):
    return {
        "meta": {
            "err": {"InstructionError": [1, "Custom"]},
            "fee": fee_lamports,
            "preBalances": [pre_lamports],
            "postBalances": [pre_lamports - fee_lamports],
        },
        "transaction": {"message": {"accountKeys": ["WALLET"]}},
    }


def test_prepare_is_fsynced_before_broadcast(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd))
    journal = LiveOperationJournal(str(tmp_path))

    op = journal.prepare(**prepared())

    assert op["state"] == "prepared"
    assert op["id"]
    assert calls
    loaded = journal.operations()[op["id"]]
    assert loaded["requested_raw"] == 100_000_000
    assert loaded["signature"] == ""


def test_journal_owns_nested_quote_context_and_returned_snapshots(tmp_path):
    quote = {"outAmount": "100", "route": {"venue": "original"}}
    context = {"evidence": {"reason": "original"}}
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(quote=quote, context=context))

    quote["route"]["venue"] = "caller-mutated"
    context["evidence"]["reason"] = "caller-mutated"
    op["quote"]["route"]["venue"] = "return-mutated"
    journal.operations()[op["id"]]["context"]["evidence"]["reason"] = \
        "operations-mutated"
    journal.pending()[0]["quote"]["route"]["venue"] = "pending-mutated"

    stored = journal.operations()[op["id"]]
    assert stored["quote"]["route"]["venue"] == "original"
    assert stored["context"]["evidence"]["reason"] == "original"
    restarted = LiveOperationJournal(str(tmp_path)).operations()[op["id"]]
    assert restarted["quote"]["route"]["venue"] == "original"
    assert restarted["context"]["evidence"]["reason"] == "original"


def test_explicit_states_survive_restart(tmp_path):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    journal.transition(op["id"], "broadcast", signature="SIG",
                       accepted_at=123.0)
    journal.transition(op["id"], "confirmed",
                       observed_fill={"qty": 1.0, "sol": 0.1,
                                      "src": "chain"})

    loaded = LiveOperationJournal(str(tmp_path)).operations()[op["id"]]
    assert loaded["state"] == "confirmed"
    assert loaded["signature"] == "SIG"
    assert loaded["observed_fill"]["src"] == "chain"


def test_journal_rejects_illegal_state_transitions_and_missing_evidence(
        tmp_path):
    journal = LiveOperationJournal(str(tmp_path))
    unsigned = journal.prepare(**prepared())
    with pytest.raises(ValueError):
        journal.transition(unsigned["id"], "booked")
    with pytest.raises(ValueError):
        journal.transition(unsigned["id"], "broadcast")
    with pytest.raises(ValueError):
        journal.transition(unsigned["id"], "failed")

    signed = journal.transition(unsigned["id"], "prepared", signature="SIG")
    assert signed["state"] == "prepared"
    broadcast = journal.transition(unsigned["id"], "broadcast")
    assert broadcast["state"] == "broadcast"
    with pytest.raises(ValueError):
        journal.transition(unsigned["id"], "prepared")
    confirmed = journal.transition(unsigned["id"], "confirmed")
    assert confirmed["state"] == "confirmed"
    with pytest.raises(ValueError):
        journal.transition(unsigned["id"], "broadcast")
    with pytest.raises(ValueError):
        journal.transition(unsigned["id"], "booked")

    confirmed = journal.transition(
        unsigned["id"], "confirmed",
        observed_fill={"qty": 1.0, "sol": 0.1, "src": "chain"})
    booked = journal.transition(unsigned["id"], "booked")
    assert booked["state"] == "booked"
    with pytest.raises(ValueError):
        journal.transition(unsigned["id"], "confirmed")
    assert journal.transition(unsigned["id"], "booked")["state"] == "booked"


def test_signed_prepared_operation_requires_expiry_proof_to_be_abandoned(
        tmp_path):
    journal = LiveOperationJournal(str(tmp_path))
    unsigned = journal.prepare(**prepared())
    assert journal.transition(unsigned["id"], "abandoned")["state"] == "abandoned"

    other = journal.prepare(**prepared())
    journal.transition(other["id"], "prepared", signature="SIG")
    with pytest.raises(ValueError):
        journal.transition(other["id"], "abandoned")


def test_reconcile_releases_admission_after_unsigned_operation_is_abandoned(
        tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    ex = LiveExecutor(cfg, RecoveryRpc(), KP(), journal=journal)
    ex.integrity_verified = True
    assert ex._admit_operation()
    op = journal.prepare(**prepared())
    ex._admitted_operation_id = op["id"]

    assert run(ex.reconcile(RecoveryBook()))
    assert journal.operations()[op["id"]]["state"] == "abandoned"
    assert ex._operation_active is False
    assert ex._admit_operation()


def test_signature_and_observed_fill_are_sticky_across_transitions(tmp_path):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    journal.transition(op["id"], "prepared", signature="SIG-A")

    with pytest.raises(ValueError):
        journal.transition(op["id"], "broadcast", signature="SIG-B")
    journal.transition(op["id"], "broadcast")
    with pytest.raises(ValueError):
        journal.transition(op["id"], "confirmed", signature="SIG-C")

    fill = {"qty": 1.0, "sol": 0.1, "src": "chain"}
    journal.transition(op["id"], "confirmed", observed_fill=fill)
    with pytest.raises(ValueError):
        journal.transition(
            op["id"], "booked", signature="SIG-D",
            observed_fill={"qty": 999.0, "sol": 99.0, "src": "fake"})

    booked = journal.transition(op["id"], "booked")
    assert booked["signature"] == "SIG-A"
    assert booked["observed_fill"] == fill


@pytest.mark.parametrize(
    ("request_field", "original", "replacement"),
    [("requested_notional_sol", 0.1, 0.9),
     ("requested_fraction", 0.25, 1.0)],
)
def test_side_specific_request_fields_are_immutable(
        tmp_path, request_field, original, replacement):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(**{request_field: original}))

    with pytest.raises(ValueError):
        journal.transition(op["id"], "prepared", signature="SIG",
                           **{request_field: replacement})


@pytest.mark.parametrize("rewrite", ["signature", "observed_fill"])
def test_reload_blocks_manually_written_evidence_rewrite(tmp_path, rewrite):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    journal.transition(op["id"], "prepared", signature="SIG-A")
    if rewrite == "signature":
        current = journal.operations()[op["id"]]
        corrupt = {**current, "state": "broadcast", "signature": "SIG-B",
                   "updated_at": current["updated_at"] + 1}
    else:
        journal.transition(
            op["id"], "confirmed",
            observed_fill={"qty": 1.0, "sol": 0.1, "src": "chain"})
        current = journal.operations()[op["id"]]
        corrupt = {
            **current, "state": "booked",
            "observed_fill": {"qty": 999.0, "sol": 99.0, "src": "fake"},
            "updated_at": current["updated_at"] + 1,
        }
    with open(journal.path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(corrupt) + "\n")

    restarted = LiveOperationJournal(str(tmp_path))

    assert restarted.blocked_reason
    assert "malformed live recovery journal" in restarted.blocked_reason


def test_malformed_journal_is_quarantined_and_blocks_live(tmp_path):
    path = tmp_path / "live-operations.jsonl"
    payload = b'{"id":"partial"\n'
    path.write_bytes(payload)

    journal = LiveOperationJournal(str(tmp_path))

    assert journal.blocked_reason
    quarantines = list(tmp_path.glob("live-operations.jsonl.quarantine-*"))
    assert len(quarantines) == 1
    assert quarantines[0].read_bytes() == payload
    assert stat.S_IMODE(quarantines[0].stat().st_mode) == 0o600
    assert path.exists()  # evidence remains in place; no fail-open next boot


def test_missing_required_journal_blocks_live(tmp_path):
    journal = LiveOperationJournal(str(tmp_path))
    journal.prepare(**prepared())
    os.unlink(tmp_path / "live-operations.jsonl")

    restarted = LiveOperationJournal(str(tmp_path))

    assert "missing" in restarted.blocked_reason


def test_zero_byte_required_journal_blocks_live(tmp_path):
    (tmp_path / "live-operations.required").write_text("required\n")
    (tmp_path / "live-operations.jsonl").write_text("")

    journal = LiveOperationJournal(str(tmp_path))

    assert "empty" in journal.blocked_reason


def _fill_evidence(side="BUY"):
    if side == "BUY":
        return {"qty": 1.0, "sol": 0.1, "src": "chain",
                "wallet_pre_token_raw": 0, "wallet_post_token_raw": 1_000_000,
                "wallet_pre_lamports": 1_000_000_000,
                "wallet_post_lamports": 900_000_000,
                "block_time": 1000.0}
    return {"qty": 1.0, "sol": 0.1, "src": "chain",
            "wallet_pre_token_raw": 1_000_000, "wallet_post_token_raw": 0,
            "wallet_pre_lamports": 900_000_000,
            "wallet_post_lamports": 1_000_000_000,
            "block_time": 1000.0}


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_unsigned_prepared_operation_is_safely_abandoned(tmp_path, cfg, side):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(side=side))
    ex = LiveExecutor(cfg, RecoveryRpc(), KP(), journal=journal)

    assert run(ex.reconcile(RecoveryBook()))
    assert journal.operations()[op["id"]]["state"] == "abandoned"


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_accepted_then_late_confirmed_recovers_once(tmp_path, cfg, monkeypatch,
                                                     side):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(side=side, signature="SIG"))
    journal.transition(op["id"], "broadcast", signature="SIG",
                       accepted_at=123.0)
    fill = _fill_evidence(side)
    pre_tokens = {} if side == "BUY" else {
        "MEME": {"raw": fill["wallet_pre_token_raw"], "decimals": 6}}
    LiveStateIntegrity(cfg.data_dir).replace_baseline("WALLET", {
        "lamports": fill["wallet_pre_lamports"], "tokens": pre_tokens})
    rpc = RecoveryRpc(
        status={"err": None, "confirmationStatus": "confirmed"},
        balances={"token_raw": fill["wallet_post_token_raw"],
                  "lamports": fill["wallet_post_lamports"]})
    ex = LiveExecutor(cfg, rpc, KP(), journal=journal)
    monkeypatch.setattr(ex, "_fill", lambda *_: _async(fill))
    book = RecoveryBook()

    assert run(ex.reconcile(book))
    assert run(ex.reconcile(book))

    assert book.applied == [op["id"]]
    assert journal.operations()[op["id"]]["state"] == "booked"


def test_unknown_broadcast_status_keeps_live_blocked(tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(signature="SIG"))
    journal.transition(op["id"], "broadcast", signature="SIG")
    ex = LiveExecutor(cfg, RecoveryRpc(status=None), KP(), journal=journal)

    assert not run(ex.reconcile(RecoveryBook()))
    assert journal.operations()[op["id"]]["state"] == "broadcast"
    assert ex.recovery_required


def test_failed_chain_operation_books_fee_before_becoming_terminal(
        tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(side="SELL", signature="SIG"))
    journal.transition(op["id"], "broadcast", signature="SIG")
    gate = LiveStateIntegrity(cfg.data_dir)
    gate.replace_baseline("WALLET", {
        "lamports": 1_000_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}})
    rpc = RecoveryRpc(
        status={"err": {"InstructionError": [1, "Custom"]},
                "confirmationStatus": "confirmed"},
        tx=failed_tx(),
        holdings={"lamports": 999_995_000,
                  "tokens": {"MEME": {"raw": 1_000_000,
                                       "decimals": 6}}})
    ex = LiveExecutor(cfg, rpc, KP(), journal=journal)

    assert run(ex.reconcile(RecoveryBook()))

    failed = journal.operations()[op["id"]]
    assert failed["state"] == "failed"
    assert failed["fee_lamports"] == 5_000
    baseline = json.load(open(gate.path, encoding="utf-8"))
    assert baseline["lamports"] == 999_995_000


def test_failed_chain_operation_stays_pending_if_tokens_changed(
        tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(side="SELL", signature="SIG"))
    journal.transition(op["id"], "broadcast", signature="SIG")
    LiveStateIntegrity(cfg.data_dir).replace_baseline("WALLET", {
        "lamports": 1_000_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}})
    rpc = RecoveryRpc(
        status={"err": {"InstructionError": [1, "Custom"]},
                "confirmationStatus": "confirmed"},
        tx=failed_tx(),
        holdings={"lamports": 999_995_000,
                  "tokens": {"MEME": {"raw": 900_000,
                                       "decimals": 6}}})
    ex = LiveExecutor(cfg, rpc, KP(), journal=journal)

    assert not run(ex.reconcile(RecoveryBook()))
    assert journal.operations()[op["id"]]["state"] == "broadcast"


def test_processed_chain_error_stays_pending_until_confirmed(tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(side="SELL", signature="SIG"))
    journal.transition(op["id"], "broadcast", signature="SIG")
    LiveStateIntegrity(cfg.data_dir).replace_baseline("WALLET", {
        "lamports": 1_000_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}})
    rpc = RecoveryRpc(
        status={"err": {"InstructionError": [1, "Custom"]},
                "confirmationStatus": "processed"},
        tx=failed_tx(),
        holdings={"lamports": 1_000_000_000,
                  "tokens": {"MEME": {"raw": 1_000_000,
                                       "decimals": 6}}})
    ex = LiveExecutor(cfg, rpc, KP(), journal=journal)

    assert not run(ex.reconcile(RecoveryBook()))
    assert journal.operations()[op["id"]]["state"] == "broadcast"


def test_failed_chain_operation_refuses_unrelated_sol_movement(tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(side="SELL", signature="SIG"))
    journal.transition(op["id"], "broadcast", signature="SIG")
    LiveStateIntegrity(cfg.data_dir).replace_baseline("WALLET", {
        "lamports": 1_000_000_000,
        "tokens": {"MEME": {"raw": 1_000_000, "decimals": 6}}})
    rpc = RecoveryRpc(
        status={"err": {"InstructionError": [1, "Custom"]},
                "confirmationStatus": "confirmed"},
        tx=failed_tx(),
        holdings={"lamports": 899_995_000,
                  "tokens": {"MEME": {"raw": 1_000_000,
                                       "decimals": 6}}})
    ex = LiveExecutor(cfg, rpc, KP(), journal=journal)

    assert not run(ex.reconcile(RecoveryBook()))
    assert journal.operations()[op["id"]]["state"] == "broadcast"
    baseline = json.load(open(ex.integrity.path, encoding="utf-8"))
    assert baseline["lamports"] == 1_000_000_000
    assert ex.recovery_required


def test_live_recovery_loop_reconciles_pending_operation_without_restart():
    from memehound import live

    live_recovery_loop = getattr(live, "live_recovery_loop", None)
    assert callable(live_recovery_loop)
    stop = asyncio.Event()
    calls = []

    class Executor:
        recovery_required = True

        async def reconcile(self, trader):
            calls.append(trader)
            self.recovery_required = False
            stop.set()
            return True

    logs = []
    trader = object()
    run(live_recovery_loop(
        Executor(), trader, stop, logs.append, interval_s=0.001))

    assert calls == [trader]
    assert logs == ["live transaction recovery completed"]


def test_live_recovery_loop_does_not_spin_on_integrity_only_block():
    from memehound.live import live_recovery_loop

    stop = asyncio.Event()
    calls = []

    class Journal:
        @staticmethod
        def pending():
            return []

    class Executor:
        recovery_required = True
        journal = Journal()

        async def reconcile(self, _trader):
            calls.append(True)
            return False

    async def exercise():
        task = asyncio.create_task(live_recovery_loop(
            Executor(), object(), stop, interval_s=0.001))
        await asyncio.sleep(0.004)
        stop.set()
        await task

    run(exercise())
    assert calls == []


def test_reconcile_refuses_operation_for_different_wallet(tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(wallet="SOMEONE_ELSE", signature="SIG"))
    journal.transition(op["id"], "confirmed",
                       observed_fill=_fill_evidence())
    ex = LiveExecutor(cfg, RecoveryRpc(
        balances={"token_raw": 1_000_000, "lamports": 900_000_000}),
                      KP(), journal=journal)

    assert not run(ex.reconcile(RecoveryBook()))
    assert journal.operations()[op["id"]]["state"] == "confirmed"


@pytest.mark.parametrize("balances", [None,
                                       {"token_raw": 500_000,
                                        "lamports": 900_000_000},
                                       {"token_raw": 1_000_000,
                                        "lamports": 800_000_000}])
def test_reconcile_requires_current_wallet_balance_consistency(tmp_path, cfg,
                                                               balances):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(signature="SIG"))
    journal.transition(op["id"], "confirmed",
                       observed_fill=_fill_evidence())
    ex = LiveExecutor(cfg, RecoveryRpc(balances=balances), KP(), journal=journal)
    book = RecoveryBook()

    assert not run(ex.reconcile(book))
    assert not book.applied
    assert journal.operations()[op["id"]]["state"] == "confirmed"


@pytest.mark.parametrize(("fill_patch", "balances"), [
    ({"wallet_post_token_raw": True},
     {"token_raw": 1, "lamports": 900_000_000}),
    ({"wallet_post_lamports": 900_000_000.75},
     {"token_raw": 1_000_000, "lamports": 900_000_000}),
    ({"wallet_post_token_raw": 1},
     {"token_raw": True, "lamports": 900_000_000}),
])
def test_reconcile_rejects_lossy_or_boolean_raw_balance_evidence(
        tmp_path, cfg, fill_patch, balances):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared(signature="SIG"))
    journal.transition(
        op["id"], "confirmed",
        observed_fill={**_fill_evidence(), **fill_patch})
    ex = LiveExecutor(cfg, RecoveryRpc(balances=balances), KP(),
                      journal=journal)
    book = RecoveryBook()

    assert not run(ex.reconcile(book))
    assert not book.applied
    assert journal.operations()[op["id"]]["state"] == "confirmed"


class SendRpc(RecoveryRpc):
    def __init__(self, returned, *, block_height=400):
        super().__init__(block_height=block_height)
        self.returned = returned
        self.sent = []

    async def send_raw(self, raw):
        self.sent.append(raw)
        return self.returned


def _fake_solders(monkeypatch, expected="EXPECTED"):
    class Unsigned:
        message = object()

    class Signed:
        signatures = [expected]

        def __bytes__(self):
            return b"signed"

    class VersionedTransaction:
        @classmethod
        def from_bytes(cls, _raw):
            return Unsigned()

        def __new__(cls, _message, _keys):
            return Signed()

    package = types.ModuleType("solders")
    module = types.ModuleType("solders.transaction")
    module.VersionedTransaction = VersionedTransaction
    monkeypatch.setitem(sys.modules, "solders", package)
    monkeypatch.setitem(sys.modules, "solders.transaction", module)


@pytest.mark.parametrize("returned", [None, "DIFFERENT"])
def test_ambiguous_or_mismatched_send_keeps_expected_signature_pending(
        tmp_path, cfg, monkeypatch, returned):
    _fake_solders(monkeypatch)
    monkeypatch.setattr("memehound.live.asyncio.sleep", lambda _s: _async(None))
    monkeypatch.setattr("memehound.sources.jup_swap",
                        lambda _body: _async({"swapTransaction": "eA==",
                                             "lastValidBlockHeight": 500}))
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    ex = LiveExecutor(cfg, SendRpc(returned), KP(), journal=journal)

    ok, _detail = run(ex._swap(op["quote"], op["id"]))

    stored = journal.operations()[op["id"]]
    assert not ok
    assert stored["state"] == "prepared"
    assert stored["signature"] == "EXPECTED"
    assert ex.recovery_required


@pytest.mark.parametrize(
    "last_valid", [None, True, -1, 0, 1.5, "500", 10 ** 100])
def test_swap_without_integer_blockhash_expiry_never_signs_or_broadcasts(
        tmp_path, cfg, monkeypatch, last_valid):
    _fake_solders(monkeypatch)
    response = {"swapTransaction": "eA=="}
    if last_valid is not None:
        response["lastValidBlockHeight"] = last_valid
    monkeypatch.setattr("memehound.sources.jup_swap",
                        lambda _body: _async(response))
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    rpc = SendRpc("SHOULD-NOT-SEND")
    ex = LiveExecutor(cfg, rpc, KP(), journal=journal)

    ok, detail = run(ex._swap(op["quote"], op["id"]))

    assert not ok
    assert "expiry" in detail
    stored = journal.operations()[op["id"]]
    assert stored["state"] == "abandoned"
    assert stored["signature"] == ""
    assert rpc.sent == []


def test_swap_persists_jupiter_blockhash_expiry_before_broadcast(
        tmp_path, cfg, monkeypatch):
    _fake_solders(monkeypatch)
    monkeypatch.setattr("memehound.sources.jup_swap", lambda _body: _async({
        "swapTransaction": "eA==", "lastValidBlockHeight": 12345,
    }))
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    ex = LiveExecutor(cfg, SendRpc(None, block_height=12_300), KP(),
                      journal=journal)

    ok, _detail = run(ex._swap(op["quote"], op["id"]))

    assert not ok
    stored = journal.operations()[op["id"]]
    assert stored["signature"] == "EXPECTED"
    assert stored["last_valid_block_height"] == 12345


def test_swap_build_failure_abandons_unsigned_operation(tmp_path, cfg,
                                                        monkeypatch):
    _fake_solders(monkeypatch)
    monkeypatch.setattr("memehound.sources.jup_swap",
                        lambda _body: _async(None))
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    ex = LiveExecutor(cfg, SendRpc(None), KP(), journal=journal)

    ok, _detail = run(ex._swap(op["quote"], op["id"]))

    assert not ok
    assert journal.operations()[op["id"]]["state"] == "abandoned"
    assert not ex.recovery_required


def test_signed_operation_becomes_abandoned_only_after_blockhash_expiry(
        tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    journal.transition(op["id"], "prepared", signature="SIG",
                       last_valid_block_height=500)
    rpc = RecoveryRpc(status=None, block_height=501)
    ex = LiveExecutor(cfg, rpc, KP(), journal=journal)

    assert run(ex.reconcile(RecoveryBook()))
    stored = journal.operations()[op["id"]]
    assert stored["state"] == "abandoned"
    assert stored["signature"] == "SIG"
    assert stored["observed_block_height"] == 501
    assert not ex.recovery_required
    restarted = LiveOperationJournal(str(tmp_path))
    assert not restarted.blocked_reason
    assert restarted.operations()[op["id"]]["state"] == "abandoned"


def test_signed_operation_stays_pending_before_blockhash_expiry(tmp_path, cfg):
    journal = LiveOperationJournal(str(tmp_path))
    op = journal.prepare(**prepared())
    journal.transition(op["id"], "prepared", signature="SIG",
                       last_valid_block_height=500)
    ex = LiveExecutor(cfg, RecoveryRpc(status=None, block_height=500), KP(),
                      journal=journal)

    assert not run(ex.reconcile(RecoveryBook()))
    assert journal.operations()[op["id"]]["state"] == "prepared"


async def _async(value):
    return value


def _ledger(cfg, kind):
    path = os.path.join(cfg.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [row for line in fh if (row := json.loads(line)).get("kind") == kind]


def test_confirmed_buy_recovery_books_position_and_ledger_once(cfg):
    trader = Trader(cfg, cfg.data_dir)
    operation = {
        "id": "buy-op", "state": "confirmed", "side": "BUY", "mint": "MEME",
        "signature": "BUY-SIG",
        "observed_fill": {"qty": 100.0, "sol": 0.1, "src": "chain",
                          "wallet_pre_token_raw": 0,
                          "wallet_post_token_raw": 100_000_000},
        "context": {
            "symbol": "MEME", "reason": "copy:LEAD", "leader": "LEAD",
            "sol_price": 80.0, "feed_price": 0.1, "price_src": "jup",
            "decimals": 6, "pair_address": "PAIR", "entry_liq": 50_000,
            "entry_score": 80.0, "entry_confluence": 2,
            "entry_confl": "wallet+tape", "size_mult": 1.0,
        },
    }

    assert run(trader.recover_live_operation(operation))
    assert run(trader.recover_live_operation(operation))

    assert trader.positions["MEME"].qty == 100.0
    assert trader.positions["MEME"].entry_price == 0.08
    assert len([r for r in _ledger(cfg, "open")
                if r.get("operation_id") == "buy-op"]) == 1
    restarted = Trader(cfg, cfg.data_dir)
    assert run(restarted.recover_live_operation(operation))
    assert restarted.positions["MEME"].qty == 100.0
    assert len([r for r in _ledger(cfg, "open")
                if r.get("operation_id") == "buy-op"]) == 1


def test_confirmed_sell_recovery_uses_live_fill_once(cfg):
    trader = Trader(cfg, cfg.data_dir)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    pre_raw = int(trader.positions["MEME"].qty * 1_000_000)
    trader.positions["MEME"].evidence["wallet_token_raw"] = pre_raw
    operation = {
        "id": "sell-op", "state": "confirmed", "side": "SELL", "mint": "MEME",
        "signature": "SELL-SIG",
        "requested_raw": pre_raw, "requested_fraction": 1.0,
        "observed_fill": {"qty": trader.positions["MEME"].qty,
                          "sol": 0.2, "src": "chain",
                          "wallet_pre_token_raw": pre_raw,
                          "wallet_post_token_raw": 0},
        "context": {"why": "manual-recovery", "sol_price": 80.0,
                    "fraction": 1.0, "force": False,
                    "price": 0.16, "price_src": "chain"},
    }

    assert run(trader.recover_live_operation(operation))
    assert run(trader.recover_live_operation(operation))

    assert "MEME" not in trader.positions
    rows = [r for r in _ledger(cfg, "close")
            if r.get("operation_id") == "sell-op"]
    assert len(rows) == 1
    assert rows[0]["mode"] == "LIVE"
    restarted = Trader(cfg, cfg.data_dir)
    assert run(restarted.recover_live_operation(operation))
    assert "MEME" not in restarted.positions
    assert len([r for r in _ledger(cfg, "close")
                if r.get("operation_id") == "sell-op"]) == 1


@pytest.mark.parametrize("reported_qty", [float("nan"), 100.0])
def test_real_reconcile_rejects_sell_qty_not_bound_to_raw_delta(
        cfg, reported_qty):
    trader = Trader(cfg, cfg.data_dir)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    pos = trader.positions["MEME"]
    pre_raw = int(pos.qty * 1_000_000)
    pos.evidence["wallet_token_raw"] = pre_raw
    trader.save()
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(
        side="SELL", mint="MEME", requested_raw=pre_raw,
        requested_fraction=1.0, wallet="WALLET", quote={},
        context={"why": "route-stop", "sol_price": 80.0,
                 "fraction": 1.0, "force": True, "price": 0.0,
                 "price_src": "chain"})
    journal.transition(
        op["id"], "confirmed", signature="SELL-SIG",
        observed_fill={"qty": reported_qty, "sol": 0.2, "src": "chain",
                       "wallet_pre_token_raw": pre_raw,
                       "wallet_post_token_raw": pre_raw - 1})
    executor = BookingRecoveryExecutor(
        cfg, RecoveryRpc(), KP(), journal=journal)
    trader.executor = executor

    assert not run(executor.reconcile(trader))

    assert trader.positions["MEME"].qty == pos.qty
    assert not _ledger(cfg, "close")
    assert journal.operations()[op["id"]]["state"] == "confirmed"


def test_real_reconcile_preserves_legitimate_partial_sell_recovery(cfg):
    trader = Trader(cfg, cfg.data_dir)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    pos = trader.positions["MEME"]
    original_qty = pos.qty
    pre_raw = int(original_qty * 1_000_000)
    requested_raw = pre_raw // 2
    filled_raw = requested_raw // 2
    pos.evidence["wallet_token_raw"] = pre_raw
    trader.save()
    journal = LiveOperationJournal(cfg.data_dir)
    op = journal.prepare(
        side="SELL", mint="MEME", requested_raw=requested_raw,
        requested_fraction=0.5, wallet="WALLET", quote={},
        context={"why": "manual-half", "sol_price": 80.0,
                 "fraction": 0.5, "force": False, "price": 0.16,
                 "price_src": "chain"})
    journal.transition(
        op["id"], "confirmed", signature="SELL-SIG",
        observed_fill={"qty": filled_raw / 1_000_000, "sol": 0.05,
                       "src": "chain", "wallet_pre_token_raw": pre_raw,
                       "wallet_post_token_raw": pre_raw - filled_raw})
    executor = BookingRecoveryExecutor(
        cfg, RecoveryRpc(), KP(), journal=journal)
    trader.executor = executor

    assert run(executor.reconcile(trader))

    assert trader.positions["MEME"].qty == pytest.approx(
        original_qty - filled_raw / 1_000_000)
    row = _ledger(cfg, "close")[-1]
    assert row["filled_raw"] == filled_raw
    assert row["filled_qty"] == pytest.approx(filled_raw / 1_000_000)
    assert journal.operations()[op["id"]]["state"] == "booked"


def test_recovered_ledger_and_state_are_fsynced_before_booked(cfg, monkeypatch):
    fsyncs = []
    monkeypatch.setattr(os, "fsync", lambda fd: fsyncs.append(fd))
    trader = Trader(cfg, cfg.data_dir)
    operation = {
        "id": "durable-buy", "state": "confirmed", "side": "BUY",
        "mint": "MEME", "signature": "SIG",
        "observed_fill": {"qty": 10.0, "sol": 0.1, "src": "chain",
                          "wallet_pre_token_raw": 0,
                          "wallet_post_token_raw": 10_000_000},
        "context": {"symbol": "MEME", "reason": "recovered",
                    "sol_price": 80.0, "decimals": 6},
    }

    assert run(trader.recover_live_operation(operation))

    # Ledger file, state temp file, and state directory each cross an fsync
    # boundary before the executor may mark this operation booked.
    assert len(fsyncs) >= 3


class JournalExecutor:
    def __init__(self, journal):
        self.journal = journal
        self.contexts = []

    async def buy(self, tok, sol, *, context):
        self.contexts.append(context)
        op = self.journal.prepare(
            side="BUY", mint=tok.mint, requested_raw=int(sol * 1e9),
            wallet="WALLET", quote={"outAmount": "100000000"},
            context=context)
        fill = {"qty": 100.0, "sol": sol, "src": "chain",
                "wallet_pre_token_raw": 0,
                "wallet_post_token_raw": 100_000_000,
                "wallet_pre_lamports": 1_000_000_000,
                "wallet_post_lamports": 900_000_000}
        self.journal.transition(op["id"], "confirmed", signature="BUY-SIG",
                                observed_fill=fill)
        return True, "BUY-SIG", {**fill, "operation_id": op["id"]}

    async def sell(self, pos, fraction, *, context):
        self.contexts.append(context)
        op = self.journal.prepare(
            side="SELL", mint=pos.mint,
            requested_raw=int(pos.qty * fraction * 1_000_000),
            requested_fraction=fraction,
            wallet="WALLET", quote={"outAmount": "200000000"},
            context=context)
        evidence = pos.evidence if isinstance(pos.evidence, dict) else {}
        pre_raw = evidence.get("wallet_token_raw")
        if not isinstance(pre_raw, int) or isinstance(pre_raw, bool):
            pre_raw = int(pos.qty * 1_000_000)
        filled_raw = int(pre_raw * fraction)
        fill = {"qty": pos.qty * fraction, "sol": 0.2, "src": "chain",
                "wallet_pre_token_raw": pre_raw,
                "wallet_post_token_raw": pre_raw - filled_raw,
                "wallet_pre_lamports": 900_000_000,
                "wallet_post_lamports": 1_000_000_000}
        self.journal.transition(op["id"], "confirmed", signature="SELL-SIG",
                                observed_fill=fill)
        return True, "SELL-SIG", {**fill, "operation_id": op["id"]}

    def mark_booked(self, operation_id):
        self.journal.transition(operation_id, "booked")


def test_normal_buy_and_sell_finish_durable_operation(cfg, monkeypatch):
    async def routed(_mints, **_kwargs):
        return {"MEME": 0.08}

    monkeypatch.setattr("memehound.sources.jup_prices", routed)
    journal = LiveOperationJournal(cfg.data_dir)
    executor = JournalExecutor(journal)
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)

    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    buy = next(iter(journal.operations().values()))
    assert buy["state"] == "booked"
    assert buy["context"]["reason"] == "copy:LEAD"

    assert run(trader.close("MEME", 0.16, "manual-test", 80.0))
    operations = list(journal.operations().values())
    assert [op["state"] for op in operations] == ["booked", "booked"]
    assert operations[-1]["context"]["why"] == "manual-test"


def test_buy_crash_after_ledger_before_state_rolls_forward_once(cfg):
    trader = Trader(cfg, cfg.data_dir)
    operation = {
        "id": "buy-ledger-crash", "state": "confirmed", "side": "BUY",
        "mint": "MEME", "signature": "SIG",
        "observed_fill": {"qty": 100.0, "sol": 0.1, "src": "chain",
                          "wallet_pre_token_raw": 0,
                          "wallet_post_token_raw": 100_000_000},
        "context": {"symbol": "MEME", "reason": "copy:LEAD",
                    "leader": "LEAD", "sol_price": 80.0, "decimals": 6},
    }
    assert run(trader.recover_live_operation(operation))
    os.unlink(os.path.join(cfg.data_dir, "trader_state.json"))

    restarted = Trader(cfg, cfg.data_dir)
    assert run(restarted.recover_live_operation(operation))

    assert restarted.positions["MEME"].qty == 100.0
    assert len([r for r in _ledger(cfg, "open")
                if r.get("operation_id") == operation["id"]]) == 1


def test_sell_crash_after_ledger_before_state_rolls_forward_once(cfg):
    trader = Trader(cfg, cfg.data_dir)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    pre_raw = int(trader.positions["MEME"].qty * 1_000_000)
    trader.positions["MEME"].evidence["wallet_token_raw"] = pre_raw
    trader.save()
    pre_state = os.path.join(cfg.data_dir, "pre-sell-state.json")
    shutil.copyfile(os.path.join(cfg.data_dir, "trader_state.json"), pre_state)
    operation = {
        "id": "sell-ledger-crash", "state": "confirmed", "side": "SELL",
        "mint": "MEME", "signature": "SIG",
        "requested_raw": pre_raw, "requested_fraction": 1.0,
        "observed_fill": {"qty": trader.positions["MEME"].qty,
                          "sol": 0.2, "src": "chain",
                          "wallet_pre_token_raw": pre_raw,
                          "wallet_post_token_raw": 0},
        "context": {"why": "manual-recovery", "sol_price": 80.0,
                    "fraction": 1.0, "price": 0.16, "price_src": "chain"},
    }
    assert run(trader.recover_live_operation(operation))
    shutil.copyfile(pre_state, os.path.join(cfg.data_dir, "trader_state.json"))

    restarted = Trader(cfg, cfg.data_dir)
    assert run(restarted.recover_live_operation(operation))

    assert "MEME" not in restarted.positions
    assert len([r for r in _ledger(cfg, "close")
                if r.get("operation_id") == operation["id"]]) == 1


class CancelledFee:
    async def recommended(self):
        raise asyncio.CancelledError


def test_confirmed_buy_booking_has_no_cancellation_window(cfg, monkeypatch):
    async def routed(_mints, **_kwargs):
        return {"MEME": 0.08}

    monkeypatch.setattr("memehound.sources.jup_prices", routed)
    journal = LiveOperationJournal(cfg.data_dir)
    executor = JournalExecutor(journal)
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    trader.fees = CancelledFee()
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)

    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))

    op = next(iter(journal.operations().values()))
    assert op["state"] == "booked"
    restarted = Trader(cfg, cfg.data_dir)
    assert restarted.positions["MEME"].qty == 100.0
    assert len([r for r in _ledger(cfg, "open")
                if r.get("operation_id") == op["id"]]) == 1


def test_confirmed_partial_sell_booking_has_no_cancellation_window(cfg):
    trader = Trader(cfg, cfg.data_dir)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    original_qty = trader.positions["MEME"].qty
    trader.positions["MEME"].evidence["wallet_token_raw"] = int(
        original_qty * 1_000_000)
    journal = LiveOperationJournal(cfg.data_dir)
    trader.executor = JournalExecutor(journal)
    trader.fees = CancelledFee()

    assert run(trader.close("MEME", 0.16, "manual-half", 80.0,
                            fraction=0.5))

    op = next(iter(journal.operations().values()))
    assert op["state"] == "booked"
    restarted = Trader(cfg, cfg.data_dir)
    assert restarted.positions["MEME"].qty == pytest.approx(original_qty * 0.5)
    assert len([r for r in _ledger(cfg, "close")
                if r.get("operation_id") == op["id"]]) == 1


def test_partial_sell_ledger_crash_heals_exact_quantity_not_rounded_fraction(
        cfg):
    trader = Trader(cfg, cfg.data_dir)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    original_qty = trader.positions["MEME"].qty
    trader.positions["MEME"].evidence["wallet_token_raw"] = int(
        original_qty * 1_000_000)
    trader.save()
    pre_state = os.path.join(cfg.data_dir, "exact-pre-sell.json")
    shutil.copyfile(os.path.join(cfg.data_dir, "trader_state.json"), pre_state)
    journal = LiveOperationJournal(cfg.data_dir)
    trader.executor = JournalExecutor(journal)
    fraction = 0.333_333_333_333

    assert run(trader.close("MEME", 0.16, "manual-third", 80.0,
                            fraction=fraction))
    row = _ledger(cfg, "close")[-1]
    filled_qty = row["filled_qty"]
    shutil.copyfile(pre_state, os.path.join(cfg.data_dir, "trader_state.json"))
    intent_path = os.path.join(cfg.data_dir, "close-intents.jsonl")
    with open(intent_path, encoding="utf-8") as fh:
        unresolved = [line for line in fh if '"done"' not in line]
    with open(intent_path, "w", encoding="utf-8") as fh:
        fh.writelines(unresolved)

    restarted = Trader(cfg, cfg.data_dir)

    assert restarted.positions["MEME"].qty == original_qty - filled_qty
    assert restarted.positions["MEME"].realized_usd == row["pnl_usd_exact"]


def test_partial_sell_state_save_before_intent_done_is_not_applied_twice(cfg):
    trader = Trader(cfg, cfg.data_dir)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    trader.positions["MEME"].evidence["wallet_token_raw"] = int(
        trader.positions["MEME"].qty * 1_000_000)
    journal = LiveOperationJournal(cfg.data_dir)
    trader.executor = JournalExecutor(journal)
    assert run(trader.close("MEME", 0.16, "manual-third", 80.0,
                            fraction=0.333_333_333_333))
    saved_qty = trader.positions["MEME"].qty
    intent_path = os.path.join(cfg.data_dir, "close-intents.jsonl")
    with open(intent_path, encoding="utf-8") as fh:
        unresolved = [line for line in fh if '"done"' not in line]
    with open(intent_path, "w", encoding="utf-8") as fh:
        fh.writelines(unresolved)

    restarted = Trader(cfg, cfg.data_dir)

    assert restarted.positions["MEME"].qty == saved_qty


class AmbiguousExecutor:
    recovery_required = True

    async def sell(self, _pos, _fraction):
        return False, "send outcome unknown", None


def test_force_close_never_writes_off_ambiguous_live_sell(cfg):
    trader = Trader(cfg, cfg.data_dir)
    token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
    original_qty = trader.positions["MEME"].qty
    trader.executor = AmbiguousExecutor()

    assert not run(trader.close("MEME", 0.0, "dead-token", 80.0,
                                force=True))

    assert trader.positions["MEME"].qty == original_qty
    assert not _ledger(cfg, "close")
    assert not os.path.exists(os.path.join(cfg.data_dir,
                                           "token-graveyard.jsonl"))


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_recovery_charges_chain_day_not_restart_day(cfg, monkeypatch, side):
    import memehound.trader as trader_module

    now = 200_000.0
    yesterday = now - 86400
    monkeypatch.setattr(trader_module.time, "time", lambda: now)
    trader = Trader(cfg, cfg.data_dir)
    trader.day = __import__("time").strftime("%Y-%m-%d",
                                             __import__("time").localtime(now))
    if side == "SELL":
        token = Token(mint="MEME", symbol="MEME", price_usd=0.08,
                      liquidity_usd=50_000, decimals=6,
                      mint_renounced=True, freeze_renounced=True)
        assert run(trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0))
        pre_raw = int(trader.positions["MEME"].qty * 1_000_000)
        trader.positions["MEME"].evidence["wallet_token_raw"] = pre_raw
        trader.day_realized_usd = 0.0
        fill = {"qty": trader.positions["MEME"].qty,
                "sol": 0.2, "src": "chain", "block_time": yesterday,
                "wallet_pre_token_raw": pre_raw,
                "wallet_post_token_raw": 0}
        context = {"why": "recovered", "sol_price": 80.0,
                   "fraction": 1.0, "price": 0.16}
    else:
        trader.day_spent_sol = 0.0
        fill = {"qty": 100.0, "sol": 0.1, "src": "chain",
                "block_time": yesterday, "wallet_pre_token_raw": 0,
                "wallet_post_token_raw": 100_000_000}
        context = {"symbol": "MEME", "reason": "recovered",
                   "sol_price": 80.0, "decimals": 6}
    operation = {"id": f"midnight-{side}", "state": "confirmed",
                 "side": side, "mint": "MEME", "signature": "SIG",
                 "confirmed_at": now, "observed_fill": fill,
                 "context": context}
    if side == "SELL":
        operation.update(requested_raw=pre_raw, requested_fraction=1.0)

    assert run(trader.recover_live_operation(operation))

    if side == "BUY":
        assert trader.day_spent_sol == 0.0
    else:
        assert trader.day_realized_usd == 0.0


class AdmissionRpc(RecoveryRpc):
    async def mint_info(self, _mint):
        return {"decimals": 6}


class AdmissionExecutor(LiveExecutor):
    def __init__(self, cfg, journal):
        super().__init__(cfg, AdmissionRpc(), KP(), journal=journal)
        self.integrity_verified = True
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.broadcasts = []
        self.pause_first = True

    def advance_integrity(self, _operation_id):
        # These admission/state-machine tests intentionally isolate the
        # operation journal; whole-wallet baseline ordering has dedicated
        # integration coverage in test_live_state_integrity.py.
        return None

    def validate_integrity_transition(self, _operation_id):
        return None

    async def _swap(self, _quote, operation_id):
        operation = self.journal.operations()[operation_id]
        signature = "SIG-" + operation_id[:8]
        self.journal.transition(operation_id, "broadcast", signature=signature)
        self.journal.transition(operation_id, "confirmed", signature=signature)
        self.broadcasts.append((operation["side"], operation["mint"]))
        self.started.set()
        if self.pause_first:
            self.pause_first = False
            await self.release.wait()
        return True, signature

    async def _fill(self, _sig, _mint, side):
        if side == "BUY":
            return {"qty": 100.0, "sol": 0.1, "src": "chain",
                    "wallet_pre_token_raw": 0,
                    "wallet_post_token_raw": 100_000_000,
                    "wallet_pre_lamports": 1_000_000_000,
                    "wallet_post_lamports": 900_000_000}
        return {"qty": 100.0, "sol": 0.2, "src": "chain",
                "wallet_pre_token_raw": 100_000_000,
                "wallet_post_token_raw": 0,
                "wallet_pre_lamports": 900_000_000,
                "wallet_post_lamports": 1_000_000_000}


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_normal_executor_fill_remains_restart_safe_after_booking(
        cfg, monkeypatch, side):
    async def quote(*_args, **_kwargs):
        return {"outAmount": "100000000", "inAmount": "100000000"}

    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    journal = LiveOperationJournal(cfg.data_dir)
    executor = AdmissionExecutor(cfg, journal)
    executor.pause_first = False
    if side == "BUY":
        token = Token(mint="MEME", symbol="MEME", decimals=6)
        ok, _detail, fill = run(executor.buy(token, 0.1))
    else:
        position = Position(
            mint="MEME", symbol="MEME", entry_price=0.08, qty=100.0,
            sol_in=0.1, usd_in=8.0, opened=1.0, reason="test", decimals=6,
            evidence={"wallet_token_raw": 100_000_000})
        ok, _detail, fill = run(executor.sell(position, 1.0))
    assert ok
    operation_id = fill["operation_id"]
    executor.mark_booked(operation_id)

    restarted = LiveOperationJournal(cfg.data_dir)

    assert not restarted.blocked_reason
    operation = restarted.operations()[operation_id]
    assert operation["state"] == "booked"
    assert "operation_id" not in operation["observed_fill"]


def test_live_buy_cap_is_explicit_in_durable_operation_context(
        cfg, monkeypatch):
    quoted = []

    async def quote(_in_mint, _out_mint, amount, *_args, **_kwargs):
        quoted.append(amount)
        return {"outAmount": "100000000", "inAmount": str(amount)}

    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    cfg.copy._d["max_sol_per_trade"] = 0.05
    journal = LiveOperationJournal(cfg.data_dir)
    executor = AdmissionExecutor(cfg, journal)
    executor.pause_first = False

    ok, _detail, fill = run(executor.buy(
        Token(mint="MEME", symbol="MEME", decimals=6), 0.2,
        context={"reason": "test"}))

    assert ok
    assert quoted == [50_000_000]
    operation = journal.operations()[fill["operation_id"]]
    assert operation["requested_notional_sol"] == 0.05
    assert operation["context"]["live_requested_sol"] == 0.2
    assert operation["context"]["live_executed_sol"] == 0.05
    assert operation["context"]["live_cap_clipped"] is True


def test_concurrent_different_mint_buys_admit_only_one_until_booked(
        cfg, monkeypatch):
    quote_started = asyncio.Event()
    quote_release = asyncio.Event()

    async def prices(mints, **_kwargs):
        return {mint: 0.08 for mint in mints}

    async def quote(*_args, **_kwargs):
        quote_started.set()
        await quote_release.wait()
        return {"outAmount": "100000000", "inAmount": "100000000"}

    monkeypatch.setattr("memehound.sources.jup_prices", prices)
    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    journal = LiveOperationJournal(cfg.data_dir)
    executor = AdmissionExecutor(cfg, journal)
    executor.pause_first = False
    trader = Trader(cfg, cfg.data_dir, executor=executor)
    first = Token(mint="FIRST", symbol="ONE", price_usd=0.08,
                  liquidity_usd=50_000, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    second = Token(mint="SECOND", symbol="TWO", price_usd=0.08,
                   liquidity_usd=50_000, decimals=6,
                   mint_renounced=True, freeze_renounced=True)

    async def race():
        first_task = asyncio.create_task(
            trader.open(first, 0.1, "copy:A", "A", 80.0))
        await quote_started.wait()
        second_task = asyncio.create_task(
            trader.open(second, 0.1, "copy:B", "B", 80.0))
        await asyncio.sleep(0)
        quote_release.set()
        return await first_task, await second_task

    assert run(race()) == (True, False)
    assert executor.broadcasts == [("BUY", "FIRST")]
    assert len(journal.operations()) == 1
    assert next(iter(journal.operations().values()))["state"] == "booked"

    assert run(trader.open(second, 0.1, "copy:B", "B", 80.0))
    assert executor.broadcasts == [("BUY", "FIRST"), ("BUY", "SECOND")]


def test_concurrent_buy_blocks_sell_until_buy_is_booked(cfg, monkeypatch):
    quote_started = asyncio.Event()
    quote_release = asyncio.Event()

    async def prices(mints, **_kwargs):
        return {mint: 0.08 for mint in mints}

    async def quote(*_args, **_kwargs):
        quote_started.set()
        await quote_release.wait()
        return {"outAmount": "100000000", "inAmount": "100000000"}

    monkeypatch.setattr("memehound.sources.jup_prices", prices)
    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    sell_token = Token(mint="SELLME", symbol="SELL", price_usd=0.08,
                       liquidity_usd=50_000, decimals=6,
                       mint_renounced=True, freeze_renounced=True)
    buy_token = Token(mint="BUYME", symbol="BUY", price_usd=0.08,
                      liquidity_usd=50_000, decimals=6,
                      mint_renounced=True, freeze_renounced=True)
    trader = Trader(cfg, cfg.data_dir)
    assert run(trader.open(sell_token, 0.1, "copy:A", "A", 80.0))
    journal = LiveOperationJournal(cfg.data_dir)
    executor = AdmissionExecutor(cfg, journal)
    executor.pause_first = False
    trader.executor = executor
    trader.positions["SELLME"].evidence["wallet_token_raw"] = int(
        trader.positions["SELLME"].qty * 1_000_000)

    async def race():
        buy_task = asyncio.create_task(
            trader.open(buy_token, 0.1, "copy:B", "B", 80.0))
        await quote_started.wait()
        sell_task = asyncio.create_task(trader.close(
            "SELLME", 0.16, "manual-sell", 80.0))
        await asyncio.sleep(0)
        quote_release.set()
        return await buy_task, await sell_task

    assert run(race()) == (True, False)
    assert executor.broadcasts == [("BUY", "BUYME")]
    assert "SELLME" in trader.positions

    assert run(trader.close("SELLME", 0.16, "manual-sell", 80.0))
    assert executor.broadcasts == [("BUY", "BUYME"), ("SELL", "SELLME")]


def test_two_executors_sharing_journal_cannot_prepare_two_operations(
        cfg, monkeypatch):
    both_quoted = asyncio.Event()
    quote_release = asyncio.Event()
    quote_count = 0

    async def quote(*_args, **_kwargs):
        nonlocal quote_count
        quote_count += 1
        if quote_count == 2:
            both_quoted.set()
        await quote_release.wait()
        return {"outAmount": "100000000", "inAmount": "100000000"}

    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    journal = LiveOperationJournal(cfg.data_dir)
    first = AdmissionExecutor(cfg, journal)
    second = AdmissionExecutor(cfg, journal)
    first.pause_first = False
    second.pause_first = False
    one = Token(mint="ONE", symbol="ONE", decimals=6)
    two = Token(mint="TWO", symbol="TWO", decimals=6)

    async def race():
        tasks = [asyncio.create_task(first.buy(one, 0.1)),
                 asyncio.create_task(second.buy(two, 0.1))]
        await both_quoted.wait()
        quote_release.set()
        return await asyncio.gather(*tasks)

    results = run(race())

    assert [result[0] for result in results].count(True) == 1
    assert [result[0] for result in results].count(False) == 1
    assert len(journal.operations()) == 1
    assert len(first.broadcasts) + len(second.broadcasts) == 1
