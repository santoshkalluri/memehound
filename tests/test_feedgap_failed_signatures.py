"""Audit 2026-09-21 finding 6: TapeGapReconciler._replay_mint (and the
PumpGapReconciler page loop) called rpc.signatures(), which maps a FAILED
call (None from signatures_page) to []; the empty list was read as the
proven history bottom, so an RPC outage marked the gap RECOVERED with 0
rows. Drives the real Rpc class with only the JSON-RPC transport stubbed
to fail."""
import time

import asyncio


from memehound.feedgap import (FeedGapStore, GapState, PumpGapReconciler,
                               RecoveryBudget, TapeGapReconciler)
from memehound.rpc import Rpc


class _DeadRpc(Rpc):
    """Every JSON-RPC call fails (transport down / circuit open)."""
    async def call(self, method, params):
        return None


class _EmptyRpc(Rpc):
    """The RPC answers, and the history really is empty."""
    async def call(self, method, params):
        return []


def _lane(tmp_path):
    store = FeedGapStore(str(tmp_path / "feed-gaps.json"))
    budget = RecoveryBudget(str(tmp_path / "spent.json"), per_day=1000)
    return store, budget


def test_tape_gap_with_dead_rpc_is_partial_not_recovered(tmp_path):
    asyncio.run(_test_tape_gap_with_dead_rpc_is_partial_not_recovered(tmp_path))


async def _test_tape_gap_with_dead_rpc_is_partial_not_recovered(tmp_path):
    rpc = _DeadRpc("http://127.0.0.1:9", fallback_url="")
    assert await rpc.signatures_page("M") is None
    store, budget = _lane(tmp_path)
    emitted = []
    rec = TapeGapReconciler(rpc, store, budget, emitted.append, print)
    now = time.time()
    gap = store.open_gap("tape", "0", at=now - 120)
    gap = store.close_transport(gap.id, at=now - 60)
    out = await rec.recover(gap, ["CriticalMintA", "CriticalMintB"], now=now)
    assert out.state is GapState.PARTIAL, out.state
    assert out.reason == "signatures-error"
    assert out.recovered_rows == 0 and emitted == []


def test_tape_gap_with_a_real_empty_history_is_recovered(tmp_path):
    asyncio.run(_test_tape_gap_with_a_real_empty_history_is_recovered(tmp_path))


async def _test_tape_gap_with_a_real_empty_history_is_recovered(tmp_path):
    rpc = _EmptyRpc("http://127.0.0.1:9", fallback_url="")
    assert await rpc.signatures_page("M") == []
    store, budget = _lane(tmp_path)
    rec = TapeGapReconciler(rpc, store, budget, lambda e: None, print)
    now = time.time()
    gap = store.open_gap("tape", "0", at=now - 120)
    gap = store.close_transport(gap.id, at=now - 60)
    out = await rec.recover(gap, ["CriticalMintA"], now=now)
    assert out.state is GapState.RECOVERED
    assert out.recovered_rows == 0


def test_pump_gap_with_dead_rpc_names_the_signatures_error(tmp_path):
    asyncio.run(_test_pump_gap_with_dead_rpc_names_the_signatures_error(tmp_path))


async def _test_pump_gap_with_dead_rpc_names_the_signatures_error(tmp_path):
    rpc = _DeadRpc("http://127.0.0.1:9", fallback_url="")
    store, budget = _lane(tmp_path)
    rec = PumpGapReconciler(rpc, store, budget, lambda *a, **k: True, print)
    now = time.time()
    gap = store.open_gap("pumpportal", "0", at=now - 120)
    gap = store.close_transport(gap.id, at=now - 60)
    out = await rec.recover(gap, now=now)
    assert out.state is GapState.PARTIAL
    assert out.reason == "signatures-error"
