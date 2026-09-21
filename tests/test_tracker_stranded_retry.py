"""Audit 2026-09-21 finding 1: a poll must not advance the cursor past a
WebSocket fetch that is still in flight. When that fetch then misses, its
retry sat in _fetch_retry below the cursor and was never fetched again —
the leader's swap was lost for good. Drives the real Tracker; only RPC
I/O is stubbed."""
import asyncio
from types import SimpleNamespace


import memehound.tracker as T

ADDR = "WALLET_A"


class _Rpc:
    def __init__(self):
        self.page = [{"signature": "S1", "blockTime": 200, "err": None},
                     {"signature": "S0", "blockTime": 100, "err": None}]
        self.gate = asyncio.Event()      # the WS fetch blocks here
        self.fail_s1 = True
        self.tx_calls = []

    async def signatures_page(self, addr, limit=25, before=None):
        return list(self.page)

    async def transaction(self, sig):
        self.tx_calls.append(sig)
        if sig == "S1":
            await self.gate.wait()
            if self.fail_s1:
                return None
        return {"sig": sig}


async def _sol_price():
    return 100.0


def _fake_parse(tx, wallet, solp):
    if not tx:
        return []
    return [{"side": "BUY", "mint": "MINT", "token_amount": 1.0,
             "sol_amount": 1.0, "ts": 200.0}]


def _cfg(tmp_path):
    return SimpleNamespace(data_dir=str(tmp_path), tracker=SimpleNamespace(
        max_tx_per_poll=6, min_sol_amount=0.1, sensor_tx_per_day=0,
        sensor_wallet_tx_per_day=0, sensor_ladder=[], max_event_age_s=0))


def test_poll_does_not_commit_past_an_in_flight_ws_fetch(tmp_path, monkeypatch):
    asyncio.run(_test_poll_does_not_commit_past_an_in_flight_ws_fetch(tmp_path, monkeypatch))


async def _test_poll_does_not_commit_past_an_in_flight_ws_fetch(tmp_path, monkeypatch):
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _fake_parse)
    rpc = _Rpc()
    tr = T.Tracker(_cfg(tmp_path), rpc)
    tr.track(ADDR, priority=0)
    tr.cursor[ADDR] = "S0"            # a wallet with an established cursor
    emitted = []
    tr.listeners.append(lambda ev: emitted.append(ev.sig))

    # 1. WS pushes S1; the worker claims it and blocks in rpc.transaction
    ws = asyncio.create_task(tr.process_sig(ADDR, "S1", origin="ws"))
    await asyncio.sleep(0.05)
    assert (ADDR, "S1") in tr.seen and rpc.tx_calls == ["S1"]

    # 2. the poll sweep runs while the WS fetch is still in flight
    await tr.poll_wallet(ADDR)
    assert tr.cursor[ADDR] == "S0", (
        "cursor advanced past S1 while its fetch was still in flight")

    # 3. the WS fetch comes back empty (confirmed-commitment lag / 429)
    rpc.gate.set()
    await ws
    assert (ADDR, "S1") not in tr.seen
    assert (ADDR, "S1") in tr._fetch_retry

    # 4. the tx is fetchable again; later polls must retry and emit it
    rpc.fail_s1 = False
    calls_before = len(rpc.tx_calls)
    for _ in range(3):
        await tr.poll_wallet(ADDR)
    rpc.page.insert(0, {"signature": "S2", "blockTime": 300, "err": None})
    for _ in range(3):
        await tr.poll_wallet(ADDR)
    new_calls = rpc.tx_calls[calls_before:]
    assert "S1" in new_calls, "S1 was never retried"
    assert "S1" in emitted, "S1's swap was never emitted"
    assert (ADDR, "S1") not in tr._fetch_retry
    assert tr.gap_retry_pending([ADDR]) == 0
    assert tr.cursor[ADDR] == "S2"


def test_poll_still_pops_a_signature_processed_by_ws(tmp_path, monkeypatch):
    asyncio.run(_test_poll_still_pops_a_signature_processed_by_ws(tmp_path, monkeypatch))


async def _test_poll_still_pops_a_signature_processed_by_ws(tmp_path, monkeypatch):
    """The guard must not freeze the cursor when the WS lane FINISHED the
    fetch: a processed signature leaves the backlog as before."""
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _fake_parse)
    rpc = _Rpc()
    rpc.gate.set()
    rpc.fail_s1 = False
    tr = T.Tracker(_cfg(tmp_path), rpc)
    tr.track(ADDR, priority=0)
    tr.cursor[ADDR] = "S0"
    emitted = []
    tr.listeners.append(lambda ev: emitted.append(ev.sig))
    await tr.process_sig(ADDR, "S1", origin="ws")
    assert emitted == ["S1"]
    await tr.poll_wallet(ADDR)
    assert tr.cursor[ADDR] == "S1"
    assert emitted == ["S1"]          # not fetched twice
