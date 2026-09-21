"""Audit 2026-09-21 finding 5: journal.prepare() opens a BUY as 'prepared'
with signature '' before buy() awaits the Jupiter swap build; the
in-process recovery loop calls reconcile() every 5s while anything is
pending and abandoned that active, not-yet-signed order. Drives the real
LiveExecutor.buy/_swap/reconcile with Jupiter, RPC and solders stubbed."""
import asyncio
from types import SimpleNamespace


import memehound.live as L
from memehound import sources as S


class _KP:
    def pubkey(self):
        return "WALLET_PUB"


class _Rpc:
    def __init__(self):
        self.sent = []

    async def block_height(self):
        return 50

    async def send_raw(self, b64):
        self.sent.append(b64)
        return "SIG_DETERMINISTIC"

    async def signature_status(self, sig):
        return {"confirmationStatus": "confirmed", "err": None}


class _FakeSig:
    def __str__(self):
        return "SIG_DETERMINISTIC"


class _FakeVT:                      # stands in for solders VersionedTransaction
    def __init__(self, message=None, signers=None):
        self.message = message
        self.signatures = [_FakeSig()]

    @classmethod
    def from_bytes(cls, raw):
        return cls()

    def __bytes__(self):
        return b"\x00"


def _cfg(tmp_path):
    return SimpleNamespace(data_dir=str(tmp_path), live_trading=True,
                           copy=SimpleNamespace(max_sol_per_trade=0.1,
                                                slippage_bps=100))


def test_reconcile_leaves_the_in_process_active_order_alone(tmp_path, monkeypatch):
    asyncio.run(_test_reconcile_leaves_the_in_process_active_order_alone(tmp_path, monkeypatch))


async def _test_reconcile_leaves_the_in_process_active_order_alone(tmp_path, monkeypatch):
    swap_gate = asyncio.Event()

    async def jup_quote(*a, **k):
        return {"outAmount": "1000", "inAmount": "100000000"}

    async def jup_swap(body):
        await swap_gate.wait()       # Jupiter is slow; recovery tick fires now
        return {"swapTransaction": "AAAA", "lastValidBlockHeight": 100}

    monkeypatch.setattr(S, "jup_quote", jup_quote)
    monkeypatch.setattr(S, "jup_swap", jup_swap)
    import solders.transaction as ST
    monkeypatch.setattr(ST, "VersionedTransaction", _FakeVT)
    rpc = _Rpc()
    ex = L.LiveExecutor(_cfg(tmp_path), rpc, _KP())
    ex.integrity_verified = True     # startup verification passed
    fills = []

    async def _fill(sig, mint, side):
        fills.append(sig)
        return {"filled_raw": 1000, "sol": 0.05}
    monkeypatch.setattr(ex, "_fill", _fill)
    trader = SimpleNamespace()
    tok = SimpleNamespace(mint="MINT_X")

    buy = asyncio.create_task(ex.buy(tok, 0.05))
    await asyncio.sleep(0.05)
    pend = ex.journal.pending()
    assert [(p["state"], p["signature"]) for p in pend] == [("prepared", "")]
    assert ex._operation_active is True

    # live_recovery_loop tick: pending -> reconcile, while buy() owns the op
    ok = await ex.reconcile(trader)
    op = ex.journal.operations()[pend[0]["id"]]
    assert op["state"] == "prepared", (
        f"recovery abandoned the active order: {op.get('terminal_reason')}")
    assert ok is False

    swap_gate.set()                  # Jupiter answers; buy signs and sends
    res = await buy
    assert res[0] is True, res
    assert rpc.sent == ["AAAA"] or len(rpc.sent) == 1
    assert fills == ["SIG_DETERMINISTIC"]


def test_startup_reconcile_still_abandons_an_orphan_unsigned_order(tmp_path):
    asyncio.run(_test_startup_reconcile_still_abandons_an_orphan_unsigned_order(tmp_path))


async def _test_startup_reconcile_still_abandons_an_orphan_unsigned_order(tmp_path):
    """No in-process owner (fresh process): the never-signed row is dead."""
    ex = L.LiveExecutor(_cfg(tmp_path), _Rpc(), _KP())
    row = ex.journal.prepare(
        side="BUY", mint="MINT_X", requested_raw=1, requested_notional_sol=0.0,
        wallet="WALLET_PUB", quote={}, context={})
    assert ex._operation_active is False
    ok = await ex.reconcile(SimpleNamespace())
    assert ex.journal.operations()[row["id"]]["state"] == "abandoned"
    assert ok is True


def test_owner_task_dying_before_signing_abandons_and_releases(
        tmp_path, monkeypatch):
    asyncio.run(_test_owner_task_dying_before_signing_abandons_and_releases(
        tmp_path, monkeypatch))


async def _test_owner_task_dying_before_signing_abandons_and_releases(
        tmp_path, monkeypatch):
    """The in-process skip must not turn a DEAD owner into a permanent
    admission lock: a cancelled buy() abandons its own unsigned row, and
    recovery then has nothing to hold."""
    swap_gate = asyncio.Event()

    async def jup_quote(*a, **k):
        return {"outAmount": "1000", "inAmount": "100000000"}

    async def jup_swap(body):
        await swap_gate.wait()

    monkeypatch.setattr(S, "jup_quote", jup_quote)
    monkeypatch.setattr(S, "jup_swap", jup_swap)
    ex = L.LiveExecutor(_cfg(tmp_path), _Rpc(), _KP())
    ex.integrity_verified = True
    buy = asyncio.create_task(ex.buy(SimpleNamespace(mint="MINT_X"), 0.05))
    await asyncio.sleep(0.05)
    op_id = ex.journal.pending()[0]["id"]
    buy.cancel()
    try:
        await buy
    except asyncio.CancelledError:
        pass
    assert ex.journal.operations()[op_id]["state"] == "abandoned"
    assert ex._operation_active is False
    assert ex.journal.pending() == []
    assert await ex.reconcile(SimpleNamespace()) is True
    assert ex._admit_operation() is True
