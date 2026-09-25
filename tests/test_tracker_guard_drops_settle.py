"""Record AA (2026-09-23): a signature the bot decided NOT to fetch is a
decided row. Live, after record X's fix drained a natural wallet-ws gap
from 276 to 2 uncommitted wallets in 20 minutes, the last two sat for
hours: DdwfjfVu (388 events/h, ~100 ``wallet-burst-guard`` drops per
poll) and CEUA7zVo (151 rows guard-dropped in ONE 5-minute burst at
10:40 UTC, its cursor at 10:34 right below them). The guard returned
BEFORE the row was marked seen, so a dropped row was neither seen nor
fetched: the poll's walk found it unsettled and fetched it as one of
max_tx_per_poll rows — six a poll against a hundred new drops a poll
(DdwfjfVu never commits) or 151 old drops (CEUA7z: 25 polls, every
fetch a 10-swap dust transaction the bot had already decided to skip).
The full-queue drop and the two sensor-cap drops have the same shape.

Every audited drop now settles the row (live set, wallet window,
durable window): the walk counts it, no fetch slot is spent on it, a
restart does not resurrect it. Real Tracker, real ``enqueue_sig`` (the
real burst guard and the real queue), real gap store and sweep; the
chain is the paged stub."""
import asyncio
import math
import time

import memehound.tracker as tracker_mod
from memehound.feedgap import GapState
from memehound.wallet_cursor_store import WalletCursorStore

from tests.test_tracker_live_gap_stall import (
    LIMIT, W, World, _dispatch, _evict_seen, _once, _patch)

GUARD = 12                         # enqueue_sig's burst deque, per 60 s
SENSOR = 60                        # a sensor-tier priority (>= 50)


def _sensor_tier(w):
    """Part 5 (2026-09-25): the guard and the shared queue are the
    sensor / watch / own-ws wallets' lane; a copy leader rides its own
    lane and is never dropped. Every shape in this file is a sensor
    wallet (DdwfjfVu, CEUA7z), so W is one here."""
    w.tr.priorities[W] = SENSOR


async def _drain(tr):
    """The WS workers: every queued signature is fetched and delivered
    (both lanes since part 5)."""
    for queue in (tr.sigq, getattr(tr, "leaderq", tr.sigq)):
        while not queue.empty():
            wallet, sig, generation = queue.get_nowait()
            await tr.process_sig(wallet, sig, generation, origin="ws")


async def _ws_burst(w, k):
    """``k`` signatures land on chain in one instant and the WS feed
    offers every one to the real ``enqueue_sig``; the workers drain what
    the guard let through. Returns (passed, dropped)."""
    sigs = w.ch.add(k)
    before = {r["evidence"]["sig"] for r in w.tr.audit.rows
              if r.get("reason") == "wallet-burst-guard"}
    for s in sigs:
        w.tr.enqueue_sig(W, s)
    await _drain(w.tr)
    dropped = [r["evidence"]["sig"] for r in w.tr.audit.rows
               if r.get("reason") == "wallet-burst-guard"
               and r["evidence"]["sig"] not in before]
    passed = [s for s in sigs if s not in set(dropped)]
    return passed, dropped


def _drop_rows(w, reason):
    return [r for r in w.tr.audit.rows if r.get("reason") == reason]


# ------------------------------------------------ DdwfjfVu: continuous drops

def test_wallet_at_400_events_per_hour_commits_on_the_first_poll(
        tmp_path, monkeypatch):
    """DdwfjfVu's shape: ~107 signatures per 16-minute poll interval, the
    guard lets 12 per 60 s through and drops the rest with an audit row.
    Every row is then decided before the poll runs, so the walk must
    find them all settled and commit at the head on the FIRST poll after
    the dispatch (bound: 1 poll + the sweep), fetch none of the dropped
    rows, and keep committing every poll while the drops go on."""
    _patch(monkeypatch)
    rate = 107

    async def drive():
        w = World(tmp_path, "d400")
        await w.baseline()
        _sensor_tier(w)
        await w.drop()
        gid, behind, dispatched = _dispatch(w)
        assert behind == [W]
        fetched_before = len(w.ch.tx_calls)
        all_passed, all_dropped = await _ws_burst(w, rate)
        await w.poll()                              # the ONE poll
        assert len(all_dropped) == rate - GUARD, len(all_dropped)
        assert w.state(gid) is GapState.RECOVERED, (
            f"{w.state(gid).value}, cursor {w.tr.cursor[W]}, backlog "
            f"{len(w.tr._poll_gap_rows.get(W) or ())}")
        assert w.tr.cursor[W] == w.ch.sigs[W][0]
        assert w.tr._cursor_committed_at[W] >= dispatched
        # the dropped rows cost no fetch: only the 12 the guard passed
        fetched = w.ch.tx_calls[fetched_before:]
        assert not set(fetched) & set(all_dropped), fetched
        assert len(fetched) == GUARD
        assert _once(w, all_passed) == []
        # every dropped row is still audited as dropped, once
        assert len(_drop_rows(w, "wallet-burst-guard")) == rate - GUARD
        # the drops go on (the deque stays full inside 60 s): the cursor
        # follows the head every poll, the backlog never builds
        for _ in range(6):
            passed, dropped = await _ws_burst(w, rate)
            all_dropped += dropped
            await w.poll()
            assert w.tr.cursor[W] == w.ch.sigs[W][0]
            assert not w.tr._poll_gap_rows.get(W)
        assert not set(w.ch.tx_calls[fetched_before:]) & set(all_dropped)
        assert len(w.em) == len(set(w.em))
    asyncio.run(drive())


# ------------------------------------------------ CEUA7z: one old burst

def test_one_burst_of_dust_drops_does_not_hold_the_cursor_for_hours(
        tmp_path, monkeypatch):
    """CEUA7z's shape: 150 signatures in one burst (a dust bot: every
    transaction is ten swaps under the dust bar), 12 delivered and
    dust-filtered, 138 guard-dropped. A gap dispatched hours later must
    find the wallet committed on its first poll, and the poll must not
    fetch one of the 138 (each fetch used to buy ten dust rows and
    nothing else, six a poll for four hours)."""
    _patch(monkeypatch)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda tx, wallet, s: [
        {"side": "BUY", "mint": f"M{i}", "token_amount": 1.0,
         "sol_amount": 0.002, "ts": time.time()} for i in range(10)])

    async def drive():
        w = World(tmp_path, "dust")
        await w.baseline()
        _sensor_tier(w)
        passed, dropped = await _ws_burst(w, 150)
        assert len(dropped) == 150 - GUARD
        assert len(_drop_rows(w, "dust-filter")) == GUARD * 10
        assert w.em == []
        # hours later: a 2-second socket drop with nothing in the gap
        await w.drop()
        gid, behind, dispatched = _dispatch(w)
        fetched_before = len(w.ch.tx_calls)
        await w.poll()
        assert w.state(gid) is GapState.RECOVERED, (
            f"{w.state(gid).value}, cursor {w.tr.cursor[W]}, backlog "
            f"{len(w.tr._poll_gap_rows.get(W) or ())}")
        assert w.tr.cursor[W] == "S151"
        assert w.ch.tx_calls[fetched_before:] == []
        assert len(_drop_rows(w, "dust-filter")) == GUARD * 10
    asyncio.run(drive())


# ------------------------------------------------ the full signature queue

def test_queue_full_drop_is_settled_too(tmp_path, monkeypatch):
    """The ``signature-queue-full`` drop just below the guard has the
    same shape: an audited drop the poll then re-fetched. Settled."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "qfull")
        await w.baseline()
        _sensor_tier(w)
        w.tr.sigq = asyncio.Queue(maxsize=3)
        sigs = w.ch.add(8)                          # under the guard's 12
        for s in sigs:
            w.tr.enqueue_sig(W, s)
        rows = _drop_rows(w, "signature-queue-full")
        assert [r["evidence"]["sig"] for r in rows] == sigs[3:]
        await _drain(w.tr)
        await w.drop()
        gid, _behind, _at = _dispatch(w)
        fetched_before = len(w.ch.tx_calls)
        await w.poll()
        assert w.state(gid) is GapState.RECOVERED, w.state(gid).value
        assert w.tr.cursor[W] == "S9"
        assert w.ch.tx_calls[fetched_before:] == []
        assert _once(w, sigs[:3]) == []
    asyncio.run(drive())


# ------------------------------------------------ the sensor caps

def test_sensor_cap_drops_are_decided_across_a_restart(
        tmp_path, monkeypatch):
    """A sensor-tier row dropped at the fetch cap was marked seen in the
    shared set (and, on eviction, the wallet's window) but never in the
    durable window: the next process's walk found it unsettled and
    re-decided it six a poll (a slot and a second drop row each). A
    decided row is decided on disk too: the next process commits on its
    first poll with no new drop row and no fetch attempt."""
    _patch(monkeypatch)
    path = str(tmp_path / "wallet-cursors.json")

    def sensor(w):
        w.tr.cfg.tracker.sensor_tx_per_day = 1
        monkeypatch.setattr(w.tr, "_sensor_allowance", lambda now=None: 0.0)

    async def drive():
        w = World(tmp_path, "cap1")
        w.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
        sensor(w)
        w.ch.add(1)
        w.tr.track(W, "manual", priority=60)         # sensor tier
        await w.tr.poll_wallet(W)
        assert w.tr.cursor[W] == "S1"
        sigs = w.ch.add(20)
        for s in sigs:
            await w.tr.process_sig(W, s, origin="ws")
        assert len(_drop_rows(w, "sensor-fetch-cap")) == 20
        w.tr.cursor_store.flush(force=True)
        # the next process
        w2 = World(tmp_path, "cap2")
        w2.ch = w.ch
        w2.tr.rpc = w.ch
        w2.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
        sensor(w2)
        w2.tr.track(W, "manual", priority=60)
        assert w2.tr.cursor[W] == "S1"
        await w2.drop()
        gid, _behind, _at = _dispatch(w2)
        fetched_before = len(w.ch.tx_calls)
        await w2.poll()
        assert w2.state(gid) is GapState.RECOVERED, (
            f"{w2.state(gid).value}, cursor {w2.tr.cursor[W]}, backlog "
            f"{len(w2.tr._poll_gap_rows.get(W) or ())}")
        assert w2.tr.cursor[W] == "S21"
        assert _drop_rows(w2, "sensor-fetch-cap") == []
        assert w.ch.tx_calls[fetched_before:] == []
    asyncio.run(drive())


# ------------------------------------------------ restart

def test_guard_dropped_rows_survive_a_restart(tmp_path, monkeypatch):
    """CEUA7z's actual history: the burst was dropped by the previous
    process; the restart at 13:14 rebuilt the seen set from the durable
    window, which did not hold the drops, and the new process fetched
    them six a poll. A decided row is in the durable window too: the
    next process's first poll commits without fetching one of them."""
    _patch(monkeypatch)
    path = str(tmp_path / "wallet-cursors.json")

    async def drive():
        w = World(tmp_path, "r1")
        w.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
        await w.baseline()
        _sensor_tier(w)
        passed, dropped = await _ws_burst(w, 60)
        assert len(dropped) == 60 - GUARD
        w.tr.cursor_store.flush(force=True)
        # the next process, same chain, same store file
        w2 = World(tmp_path, "r2")
        w2.ch = w.ch
        w2.tr.rpc = w.ch
        w2.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
        w2.tr.track(W, "manual", priority=SENSOR)
        assert w2.tr.cursor[W] == "S1"
        await w2.drop()
        gid, _behind, _at = _dispatch(w2)
        fetched_before = len(w.ch.tx_calls)
        await w2.poll()
        assert w2.state(gid) is GapState.RECOVERED, (
            f"{w2.state(gid).value}, cursor {w2.tr.cursor[W]}, backlog "
            f"{len(w2.tr._poll_gap_rows.get(W) or ())}")
        assert w2.tr.cursor[W] == "S61"
        assert w.ch.tx_calls[fetched_before:] == []
        assert w2.em == []                          # nothing emitted twice
    asyncio.run(drive())


# ------------------------------------------------ the bound, stated

def test_in_gap_rows_still_drain_at_the_fetch_cap_and_inflow_adds_nothing(
        tmp_path, monkeypatch):
    """The bound after this record: a wallet whose rows the WS lane
    delivered or dropped commits within ONE poll of the dispatch; G rows
    the WS lane never saw (a real outage) still cost ceil(G / LIMIT)
    polls, and guard-dropped inflow no longer adds to that."""
    _patch(monkeypatch)
    in_gap, rate = 20, 107

    async def drive():
        w = World(tmp_path, "bound")
        await w.baseline()
        _sensor_tier(w)
        await w.drop()
        await w.land(in_gap)                        # never WS-delivered
        gid, _behind, _at = _dispatch(w)
        gap_rows = list(w.in_gap)
        bound = math.ceil(in_gap / LIMIT)
        polls = 0
        while polls < bound + 1:
            await _ws_burst(w, rate)                # 12 pass, 95 dropped
            await w.poll()
            polls += 1
            if w.state(gid) is not GapState.RECOVERY_PENDING:
                break
        assert w.state(gid) is GapState.RECOVERED, (
            f"{w.state(gid).value} after {polls} polls (bound {bound})")
        assert polls <= bound, (polls, bound)
        assert _once(w, gap_rows) == []
    asyncio.run(drive())
