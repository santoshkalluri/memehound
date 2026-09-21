"""Cold attack 2026-09-21 (record F, items A1/A2/A3/A5): the owner's
C1-A clause "no wallet event lost, none emitted twice" driven against the
REAL Tracker with stubbed RPC. Each test is the attacker's script turned
into a guard; each was red before its fix."""
import asyncio
import os
from types import SimpleNamespace

import memehound.tracker as T
from memehound.wallet_cursor_store import WalletCursorStore

A = "WALLET_A"


def _cfg(tmp):
    return SimpleNamespace(data_dir=str(tmp), tracker=SimpleNamespace(
        max_tx_per_poll=6, min_sol_amount=0.1, sensor_tx_per_day=0,
        sensor_wallet_tx_per_day=0, sensor_ladder=[], max_event_age_s=0))


class _Rpc:
    """signature pages per wallet (newest first); transaction() answers
    from the page rows; a sig in `null` is None (permanent miss); a sig
    with a gate waits for it first."""

    def __init__(self):
        self.pages = {}
        self.null = set()
        self.page_calls = []
        self.tx_calls = []
        self.gates = {}
        self.n_events = {}

    async def signatures_page(self, addr, limit=25, before=None):
        self.page_calls.append((addr, before))
        rows = list(self.pages.get(addr, []))
        if before:
            idx = [r["signature"] for r in rows].index(before)
            rows = rows[idx + 1:]
        return rows[:limit]

    async def transaction(self, sig):
        self.tx_calls.append(sig)
        gate = self.gates.get(sig)
        if gate is not None:
            await gate.wait()
        if sig in self.null:
            return None
        return {"sig": sig, "n_events": self.n_events.get(sig, 1)}


def _row(sig, bt):
    return {"signature": sig, "blockTime": bt, "err": None}


async def _sol_price():
    return 100.0


def _parse(tx, wallet, solp):
    if not tx:
        return []
    return [{"side": "BUY", "mint": f"MINT{i}", "token_amount": 1.0,
             "sol_amount": 1.0, "ts": 200.0}
            for i in range(tx.get("n_events", 1))]


class _Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append((stage, action, kw))


def _patch(monkeypatch):
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _parse)
    real_sleep = asyncio.sleep

    async def fast_sleep(s):
        return await real_sleep(min(s, 0.01))
    monkeypatch.setattr(T.asyncio, "sleep", fast_sleep)


def _tracker(tmp, rpc, store=None):
    tr = T.Tracker(_cfg(tmp), rpc, audit=_Audit())
    tr.cursor_store = store
    return tr


# ---------------------------------------------------------------- A1

def test_a1_global_seen_eviction_never_re_emits(tmp_path, monkeypatch):
    asyncio.run(_a1(tmp_path, monkeypatch))


async def _a1(tmp_path, monkeypatch):
    """800 WS claims for OTHER wallets land between two polls of wallet A;
    the WS-emitted S1 falls out of the global seen set. A's poll must
    not emit it a second time."""
    _patch(monkeypatch)
    rpc = _Rpc()
    rpc.pages[A] = [_row("S0", 100)]
    tr = _tracker(tmp_path, rpc)
    emitted = []
    tr.listeners.append(lambda ev: emitted.append(ev.sig))
    tr.track(A, "manual", priority=0)
    await tr.poll_wallet(A)
    assert tr.cursor[A] == "S0"
    await tr.process_sig(A, "S1", origin="ws")
    assert emitted == ["S1"]
    for i in range(T.SEEN_MAX):
        tr._mark_seen(f"W{i % 50}", f"X{i}")
    assert (A, "S1") not in tr.seen, "attack precondition: S1 was evicted"
    rpc.pages[A] = [_row("S1", 200), _row("S0", 100)]
    await tr.poll_wallet(A)
    assert emitted.count("S1") == 1, f"S1 emitted twice: {emitted}"
    assert tr.cursor[A] == "S1"


# ---------------------------------------------------------------- A2

async def _a2_case(tmp_path, monkeypatch, break_fn, restore_fn):
    _patch(monkeypatch)
    rpc = _Rpc()
    rpc.pages[A] = [_row("S0", 100)]
    tr = _tracker(tmp_path, rpc)
    emitted = []
    tr.listeners.append(lambda ev: emitted.append((ev.sig, ev.mint)))
    tr.track(A, "manual", priority=0)
    await tr.poll_wallet(A)
    break_fn(tr, rpc, monkeypatch)
    try:
        await tr.process_sig(A, "S1", origin="ws")
    except Exception:
        pass
    # the claim is released and the fetch is owed (visible), never
    # "claimed but silent"
    assert (A, "S1") not in tr.seen, "claim kept after a processing error"
    assert tr.gap_retry_pending([A]) == 1, "the sig is not owed"
    assert any(r[2].get("reason") == "transaction-process-error"
               for r in tr.audit.rows), tr.audit.rows
    restore_fn(tr, rpc, monkeypatch)
    rpc.pages[A] = [_row("S1", 200), _row("S0", 100)]
    await tr.poll_wallet(A)
    await tr.poll_wallet(A)
    assert ("S1", "MINT0") in emitted, f"S1 lost: {emitted}"
    assert tr.cursor[A] == "S1"
    assert tr.gap_retry_pending([A]) == 0
    return emitted


def test_a2_sol_price_raises_leaves_sig_owed_then_emitted(tmp_path, monkeypatch):
    async def bad_price():
        raise RuntimeError("jup scheduler down")

    def brk(tr, rpc, mp):
        mp.setattr(T.S, "sol_price", bad_price)

    def rst(tr, rpc, mp):
        mp.setattr(T.S, "sol_price", _sol_price)
    asyncio.run(_a2_case(tmp_path, monkeypatch, brk, rst))


def test_a2_listener_raises_leaves_sig_owed_then_emitted(tmp_path, monkeypatch):
    def bad(ev):
        if ev.mint == "MINT0":
            raise ValueError("trader bug on this mint")

    def brk(tr, rpc, mp):
        rpc.n_events["S1"] = 2
        tr.listeners.insert(0, bad)

    def rst(tr, rpc, mp):
        tr.listeners.remove(bad)
    emitted = asyncio.run(_a2_case(tmp_path, monkeypatch, brk, rst))
    assert ("S1", "MINT1") in emitted


# ---------------------------------------------------------------- A3

def test_a3_owed_sig_does_not_stop_the_poller_looking(tmp_path, monkeypatch):
    asyncio.run(_a3(tmp_path, monkeypatch))


async def _a3(tmp_path, monkeypatch):
    """One permanently-null signature is owed; the WS lane drops S2. The
    poller must keep fetching the page (S2 emitted while S1 is still
    owed), and after the miss cap S1 is released with an audited
    irrecoverable row so the cursor can move."""
    _patch(monkeypatch)
    rpc = _Rpc()
    rpc.pages[A] = [_row("S0", 100)]
    tr = _tracker(tmp_path, rpc)
    emitted = []
    tr.listeners.append(lambda ev: emitted.append(ev.sig))
    tr.track(A, "manual", priority=0)
    await tr.poll_wallet(A)
    rpc.null.add("S1")
    await tr.process_sig(A, "S1", origin="ws")
    rpc.pages[A] = [_row("S1", 200), _row("S0", 100)]
    await tr.poll_wallet(A)
    assert tr.gap_retry_pending([A]) == 1 and tr.cursor[A] == "S0"
    pages_before = len(rpc.page_calls)
    rpc.pages[A] = [_row("S2", 300), _row("S1", 200), _row("S0", 100)]
    await tr.poll_wallet(A)
    await tr.poll_wallet(A)
    assert len(rpc.page_calls) > pages_before, (
        "no signature page fetched while a retry was owed")
    assert "S2" in emitted, "S2 never emitted while S1 was owed"
    assert tr.cursor[A] == "S0", "cursor moved past the owed S1"
    # keep polling: the miss cap releases S1 with an audit row
    for _ in range(T.FETCH_MISS_MAX + 2):
        await tr.poll_wallet(A)
    rows = [r for r in tr.audit.rows if r[1] == "irrecoverable-sig"]
    assert rows and rows[0][2]["evidence"]["sig"] == "S1", tr.audit.rows[-3:]
    assert tr.gap_retry_pending([A]) == 0
    assert tr.cursor[A] == "S2"
    assert emitted.count("S2") == 1


# ---------------------------------------------------------------- A5

def test_a5_baseline_waits_for_in_flight_and_owed_survives_restart(tmp_path, monkeypatch):
    asyncio.run(_a5(tmp_path, monkeypatch))


async def _a5(tmp_path, monkeypatch):
    _patch(monkeypatch)
    path = os.path.join(str(tmp_path), "wallet-cursors.json")
    rpc = _Rpc()
    rpc.pages[A] = [_row("S1", 200), _row("S0", 100)]
    rpc.gates["S0"] = asyncio.Event()
    rpc.null.add("S0")
    tr = _tracker(tmp_path, rpc, WalletCursorStore(path))
    em = []
    tr.listeners.append(lambda ev: em.append(ev.sig))
    tr.track(A, "manual", priority=0)
    ws = asyncio.create_task(tr.process_sig(A, "S0", origin="ws"))
    await asyncio.sleep(0.05)
    assert (A, "S0") in tr._fetch_in_flight
    await tr.poll_wallet(A)                      # baseline poll
    assert tr.cursor.get(A) is None, (
        "baseline committed while a WS claim was in flight")
    rpc.gates["S0"].set()
    await ws
    assert (A, "S0") in tr._fetch_retry
    tr.cursor_store.flush(force=True)            # clean stop
    # a second poll before the stop would have baselined; the owed sig
    # must be on disk either way
    tr2 = _tracker(tmp_path, rpc, WalletCursorStore(path))
    em2 = []
    tr2.listeners.append(lambda ev: em2.append(ev.sig))
    tr2.track(A, "manual", priority=0)
    assert tr2.gap_retry_pending([A]) == 1, "owed sig not restored"
    rpc.null.discard("S0")
    rpc.pages[A] = [_row("S2", 300), _row("S1", 200), _row("S0", 100)]
    for _ in range(3):
        await tr2.poll_wallet(A)
    assert "S0" in em2, f"S0 lost across the restart: {em2}"
    assert tr2.gap_retry_pending([A]) == 0


def test_a5_owed_sig_persists_beside_a_committed_cursor(tmp_path, monkeypatch):
    asyncio.run(_a5_committed(tmp_path, monkeypatch))


async def _a5_committed(tmp_path, monkeypatch):
    """The stranded case: cursor already committed, then a WS miss below
    it. The retry must be on disk, and restored on restart."""
    _patch(monkeypatch)
    path = os.path.join(str(tmp_path), "wallet-cursors.json")
    rpc = _Rpc()
    rpc.pages[A] = [_row("S1", 200), _row("S0", 100)]
    tr = _tracker(tmp_path, rpc, WalletCursorStore(path))
    tr.track(A, "manual", priority=0)
    await tr.poll_wallet(A)
    assert tr.cursor[A] == "S1"
    rpc.null.add("S0")
    await tr.process_sig(A, "S0", origin="ws")
    assert (A, "S0") in tr._fetch_retry
    tr.cursor_store.flush(force=True)
    store2 = WalletCursorStore(path)
    assert store2.restore(A)["owed"] == ["S0"]
    tr2 = _tracker(tmp_path, rpc, store2)
    tr2.track(A, "manual", priority=0)
    assert tr2.gap_retry_pending([A]) == 1
    em2 = []
    tr2.listeners.append(lambda ev: em2.append(ev.sig))
    rpc.null.discard("S0")
    for _ in range(2):
        await tr2.poll_wallet(A)
    assert em2 == ["S0"]
    tr2.cursor_store.flush(force=True)
    assert WalletCursorStore(path).restore(A)["owed"] == []
