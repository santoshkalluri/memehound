"""Category 3 part 5 (2026-09-25): never lose a leader's trade.

The burst guard (12 signatures a minute a wallet, the rest dropped for
good) and the one shared 500-slot signature queue treated a copy leader
like a sensor bot. Live, 7 days: 1,755 leader / slow-roster signatures
dropped, 1,570 of them ``signature-queue-full`` (a sensor flood filled
the shared queue) and the rest ``wallet-burst-guard`` (three leaders at
~24 signatures a minute for two minutes). Every one is a trade the copy
lane never saw.

Copy leaders (roster tier leader / slow: tracker priority below
POLL_BACKGROUND_PRIORITY_MIN) now ride their OWN fetch lane: a separate
queue with a dedicated worker and a higher per-minute limit
(tracker.leader_fetch_per_min). Over that limit, or when the leader
queue is full, the signature is DELAYED: owed to the wallet through the
existing retry lane (miss and age caps unchanged), fetched by the poll,
audited ``ingest/defer leader-burst-delayed`` — never settled as dropped.
Sensor / watch / own-ws wallets keep today's guard, caps and the sampled
rule. Real Tracker (real ``enqueue_sig``, both real queues, real
``process_sig`` and ``poll_wallet``), real FeedGapStore and App sweep;
the chain is the paged stub under a controllable clock."""
import asyncio
import math

import memehound.tracker as tracker_mod
from memehound.feedgap import GapState
from memehound.tracker import POLL_BACKGROUND_PRIORITY_MIN

from tests.test_tracker_live_gap_stall import LIMIT, W, World, _dispatch, _once
from tests.test_tracker_cursor_debt import POLL_S, _patch
from tests.test_feed_gap_sampled_wallets import _poll, _sweep, _watch_rows

GUARD = 12                       # the shared lane's burst deque, per 60 s
RATE = 200                       # the bursting wallet: signatures a minute
# a copy leader's poll cadence live: ~204 copy-tier wallets, 1.2 s a
# poll, five priority polls to one background poll -> about 5 minutes
# (POLL_S, 16 min, is the SENSOR cadence)
LEADER_POLL_S = 5 * 60.0
DEFER = "leader-burst-delayed"
S = "WalletSENSORSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSSS"


def _leader_limit(tr):
    return int(getattr(tr.cfg.tracker, "leader_fetch_per_min", None)
               or getattr(tracker_mod, "LEADER_FETCH_PER_MIN", 0))


async def _drain_lane(tr, queue, origin="ws"):
    """One lane's workers: every queued signature is fetched and
    delivered. Returns the (wallet, sig) pairs the lane carried."""
    out = []
    while not queue.empty():
        wallet, sig, generation = queue.get_nowait()
        out.append((wallet, sig))
        await tr.process_sig(wallet, sig, generation, origin=origin)
    return out


async def _offer(w, addr, k):
    """``k`` rows land for ``addr`` in one instant and the WS feed offers
    each to the real ``enqueue_sig``; nothing is drained here."""
    sigs = w.ch.add(k, addr=addr)
    for s in sigs:
        w.tr.enqueue_sig(addr, s)
    return sigs


def _rows(w, action, reason, wallet=None):
    return [r for r in w.tr.audit.rows
            if r.get("action") == action and r.get("reason") == reason
            and (wallet is None or r.get("wallet") == wallet)]


def _owed(tr, wallet):
    n = sum(1 for wl, _s in tr._fetch_retry if wl == wallet)
    return n + len(tr._fetch_retry_overflow.get(wallet) or ())


async def _leader_world(tmp_path, tag, priority=10):
    """W is a copy leader (priority 10 = the slow roster; 0 = leader)
    with a cursor at S1; S is a sensor-tier wallet with a cursor."""
    w = World(tmp_path, tag)
    await w.baseline()
    w.tr.priorities[W] = priority
    w.ch.add(1, addr=S)
    w.tr.track(S, "sensor", priority=POLL_BACKGROUND_PRIORITY_MIN + 10)
    await w.tr.poll_wallet(S)
    w.tr._note_polled(S)
    return w


# ------------------------------------------------ 1. the leader's own lane

def test_leader_burst_is_never_dropped_and_never_touches_the_shared_queue(
        tmp_path, monkeypatch):
    """A leader at 200 signatures a minute while the shared queue is
    FULL: zero ``wallet-burst-guard`` / ``signature-queue-full`` drops
    for it, the first ``leader_fetch_per_min`` ride the leader queue,
    the overflow is owed (one ``ingest/defer leader-burst-delayed`` row
    each, never a drop), and the shared queue is exactly as full as the
    sensors left it."""
    _patch(monkeypatch)

    async def drive():
        w = await _leader_world(tmp_path, "lane")
        limit = _leader_limit(w.tr)
        assert 0 < limit < RATE
        w.tr.sigq = asyncio.Queue(maxsize=3)
        for s in w.ch.add(3, addr=S):                   # sensors fill it
            w.tr.enqueue_sig(S, s)
        assert w.tr.sigq.full()
        sigs = await _offer(w, W, RATE)
        assert _rows(w, "drop", "wallet-burst-guard", W) == []
        assert _rows(w, "drop", "signature-queue-full", W) == []
        deferred = _rows(w, "defer", DEFER, W)
        assert len(deferred) == RATE - limit, len(deferred)
        assert {r["evidence"]["sig"] for r in deferred} == set(sigs[limit:])
        assert all(r.get("decision") == "defer" for r in deferred)
        assert _owed(w.tr, W) == RATE - limit
        # not one deferred row is settled as decided: each is still owed
        assert not any((W, s) in w.tr.seen for s in sigs[limit:])
        assert w.tr.leaderq.qsize() == limit
        assert w.tr.sigq.qsize() == 3                   # untouched
        carried = await _drain_lane(w.tr, w.tr.leaderq)
        assert [s for _w, s in carried] == sigs[:limit]
        assert _once(w, sigs[:limit]) == []
    asyncio.run(drive())


def test_leader_overflow_is_fetched_by_the_owed_lane_within_the_bound(
        tmp_path, monkeypatch):
    """The deferred rows are fetched by the poll's owed lane: within
    ceil(deferred / max_tx_per_poll) polls every one of the 200 swaps
    is emitted exactly once and the cursor stands at the head."""
    clock = _patch(monkeypatch)

    async def drive():
        w = await _leader_world(tmp_path, "owed")
        limit = _leader_limit(w.tr)
        sigs = await _offer(w, W, RATE)
        await _drain_lane(w.tr, w.tr.leaderq)
        owed = RATE - limit
        assert _owed(w.tr, W) == owed
        bound = math.ceil(owed / LIMIT)
        polls = 0
        while polls < bound and _owed(w.tr, W):
            clock.tick(POLL_S)
            await w.tr.poll_wallet(W)
            w.tr._note_polled(W)
            polls += 1
        assert _owed(w.tr, W) == 0, (polls, _owed(w.tr, W))
        assert polls <= bound
        assert w.tr.cursor[W] == sigs[-1], w.tr.cursor[W]
        assert _once(w, sigs) == [], _once(w, sigs)
        assert len(w.em) == len(set(w.em))
        assert _rows(w, "drop", "wallet-burst-guard", W) == []
        assert _rows(w, "drop", "signature-queue-full", W) == []
        assert _rows(w, "irrecoverable-sig", "transaction-fetch-miss-cap", W) == []
    asyncio.run(drive())


def test_a_duplicate_frame_of_a_deferred_row_is_not_deferred_twice(
        tmp_path, monkeypatch):
    _patch(monkeypatch)

    async def drive():
        w = await _leader_world(tmp_path, "dup")
        limit = _leader_limit(w.tr)
        sigs = await _offer(w, W, limit + 1)
        last = sigs[-1]
        assert len(_rows(w, "defer", DEFER, W)) == 1
        w.tr.enqueue_sig(W, last)                       # the same frame again
        w.tr.enqueue_sig(W, last)
        assert len(_rows(w, "defer", DEFER, W)) == 1
        assert _owed(w.tr, W) == 1
    asyncio.run(drive())


def test_a_full_leader_queue_delays_too_and_never_drops(
        tmp_path, monkeypatch):
    _patch(monkeypatch)

    async def drive():
        w = await _leader_world(tmp_path, "qfull")
        w.tr.leaderq = asyncio.Queue(maxsize=2)
        sigs = await _offer(w, W, 5)                    # under the limit
        assert w.tr.leaderq.qsize() == 2
        assert _rows(w, "drop", "signature-queue-full", W) == []
        assert _rows(w, "drop", "wallet-burst-guard", W) == []
        deferred = _rows(w, "defer", DEFER, W)
        assert [r["evidence"]["sig"] for r in deferred] == sigs[2:]
        assert {r["evidence"]["cause"] for r in deferred} == {"leader-queue-full"}
        assert _owed(w.tr, W) == 3
        assert w.tr.sigq.empty()                        # never the shared one
    asyncio.run(drive())


def test_a_delayed_leader_row_survives_a_restart_and_is_fetched_once(
        tmp_path, monkeypatch):
    """The delay is owed durably (the cursor store's owed list): the
    next process restores it and its poll fetches it, once."""
    from memehound.wallet_cursor_store import WalletCursorStore
    clock = _patch(monkeypatch)
    path = str(tmp_path / "wallet-cursors.json")

    async def drive():
        w = World(tmp_path, "r1")
        w.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
        await w.baseline()
        limit = _leader_limit(w.tr)
        sigs = await _offer(w, W, limit + 3)
        await _drain_lane(w.tr, w.tr.leaderq)
        assert _owed(w.tr, W) == 3
        w.tr.cursor_store.flush(force=True)
        # the next process, same chain, same store file
        w2 = World(tmp_path, "r2")
        w2.ch = w.ch
        w2.tr.rpc = w.ch
        w2.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
        w2.tr.track(W, "manual", priority=10)
        assert _owed(w2.tr, W) == 3, "the delayed rows were not restored"
        clock.tick(LEADER_POLL_S)
        await w2.tr.poll_wallet(W)
        assert _owed(w2.tr, W) == 0
        assert w2.tr.cursor[W] == sigs[-1]
        assert sorted(w2.em) == sorted(sigs[limit:])    # only the owed three
        assert _once(w, sigs[:limit]) == []
    asyncio.run(drive())


# ------------------------------------------------ 2. sensors are unchanged

def test_sensor_at_the_same_rate_still_drops_and_is_sampled(
        tmp_path, monkeypatch):
    """A sensor at 200 a minute: today's guard (12 pass, the rest
    dropped and settled), today's queue-full drop, nothing owed, and the
    sampled rule names it after one poll."""
    clock = _patch(monkeypatch)

    async def drive():
        w = await _leader_world(tmp_path, "sensor")
        base = w.tr.fetch_budget_state(S)
        sigs = await _offer(w, S, RATE)
        drops = _rows(w, "drop", "wallet-burst-guard", S)
        assert len(drops) == RATE - GUARD
        assert _rows(w, "defer", DEFER, S) == []
        assert _owed(w.tr, S) == 0
        assert all((S, s) in w.tr.seen for s in sigs[GUARD:])   # settled
        assert w.tr.leaderq.empty()
        assert w.tr.sigq.qsize() == GUARD
        await _drain_lane(w.tr, w.tr.sigq)
        clock.tick(61)
        w.tr.sigq = asyncio.Queue(maxsize=2)
        more = await _offer(w, S, 5)
        assert [r["evidence"]["sig"] for r in
                _rows(w, "drop", "signature-queue-full", S)] == more[2:]
        await _drain_lane(w.tr, w.tr.sigq)
        clock.tick(POLL_S)
        await w.tr.poll_wallet(S)
        w.tr._note_polled(S)
        over = w.tr.sampled_since((S,), {S: base})
        assert S in over and over[S]["tier"] == "sensor"
        assert over[S]["drops"] == RATE - GUARD + 3
        assert over[S].get("deferred", 0) == 0
    asyncio.run(drive())


def test_queue_full_drops_for_other_wallets_do_not_rise_when_a_leader_bursts(
        tmp_path, monkeypatch):
    """The shared queue holds 3; a leader bursts 200 first; a sensor's
    3 signatures then all fit — no ``signature-queue-full`` for anyone."""
    _patch(monkeypatch)

    async def drive():
        w = await _leader_world(tmp_path, "others")
        w.tr.sigq = asyncio.Queue(maxsize=3)
        await _offer(w, W, RATE)                        # the leader burst
        for s in w.ch.add(3, addr=S):
            w.tr.enqueue_sig(S, s)
        assert _rows(w, "drop", "signature-queue-full") == []
        assert w.tr.sigq.qsize() == 3
        assert _rows(w, "drop", "wallet-burst-guard") == []
    asyncio.run(drive())


# ------------------------------------------------ 3. tier moves at runtime

def test_a_wallet_demoted_mid_run_moves_lanes_on_its_next_signature(
        tmp_path, monkeypatch):
    """Part 4 demotes a leader to sensor with ``tracker.track(w, ...,
    priority=50)`` and promotes it back with ``priority=0``: the very
    next signature takes the other lane, no restart."""
    clock = _patch(monkeypatch)

    async def drive():
        w = await _leader_world(tmp_path, "move", priority=0)
        generation = w.tr._wallet_generation[W]
        first = await _offer(w, W, 20)
        assert w.tr.leaderq.qsize() == 20 and w.tr.sigq.empty()
        await _drain_lane(w.tr, w.tr.leaderq)
        w.tr.track(W, "copy-grade sensor", priority=50)      # copygrade.py
        second = await _offer(w, W, 20)
        assert w.tr.leaderq.empty()
        assert w.tr.sigq.qsize() == GUARD
        dropped = _rows(w, "drop", "wallet-burst-guard", W)
        assert [r["evidence"]["sig"] for r in dropped] == second[GUARD:]
        assert _rows(w, "defer", DEFER, W) == []
        await _drain_lane(w.tr, w.tr.sigq)
        clock.tick(61)
        w.tr.track(W, "copy-grade comeback", priority=0)      # the way back
        third = await _offer(w, W, 20)
        assert w.tr.leaderq.qsize() == 20 and w.tr.sigq.empty()
        assert len(_rows(w, "drop", "wallet-burst-guard", W)) == 20 - GUARD
        await _drain_lane(w.tr, w.tr.leaderq)
        assert _once(w, first + second[:GUARD] + third) == []
        assert w.tr._wallet_generation[W] == generation    # same membership
    asyncio.run(drive())


# ------------------------------------------------ 4. the gap proof

async def _gap_world(tmp_path, tag, clock):
    """W (leader) and S (sensor) with cursors; the socket drops, one
    in-gap row each lands unseen, the reconnect dispatch names both."""
    w = await _leader_world(tmp_path, tag)
    await w.drop()
    w_gap = w.ch.add(1)
    s_gap = w.ch.add(1, addr=S)
    gid, behind, dispatched = _dispatch(w)
    assert sorted(behind) == sorted([S, W]), behind
    _sweep(w)
    return w, gid, w_gap, s_gap


def test_delayed_leader_rows_hold_the_gap_until_they_drain_then_recovered(
        tmp_path, monkeypatch):
    """A leader burst after the reconnect: the deferred rows are owed,
    so the gap stays pending on the leader (named over-budget) and ends
    RECOVERED once the owed lane drains them — every in-gap and burst
    row emitted once."""
    clock = _patch(monkeypatch)

    async def drive():
        w, gid, w_gap, s_gap = await _gap_world(tmp_path, "recover", clock)
        limit = _leader_limit(w.tr)
        sigs = await _offer(w, W, RATE)                 # the socket is back
        await _drain_lane(w.tr, w.tr.leaderq)
        clock.tick(POLL_S)
        await _poll(w, S)                               # S commits
        await _poll(w, W)                               # W: 6 owed fetched
        assert w.state(gid) is GapState.RECOVERY_PENDING, w.state(gid).value
        pend = _watch_rows(w, "pending")
        ev = pend[-1]["evidence"]
        assert ev["cursor_uncommitted"] == [W]
        assert ev["retry_pending"] == _owed(w.tr, W) > 0
        assert not ev.get("sampled")
        lead = ev.get("over_budget_leader") or {}
        assert W in lead, ev
        assert lead[W]["deferred"] == RATE - limit
        assert lead[W]["drops"] == 0
        assert lead[W]["tier"] == "copy"
        polls = 1
        bound = math.ceil((RATE - limit) / LIMIT) + 1
        while w.state(gid) is GapState.RECOVERY_PENDING and polls < bound:
            clock.tick(LEADER_POLL_S)
            await _poll(w, W)
            polls += 1
        assert w.state(gid) is GapState.RECOVERED, (
            f"{w.state(gid).value} after {polls} polls, owed {_owed(w.tr, W)}")
        gap = w.app.gapstore.get(gid)
        assert "sampled" not in gap.boundary
        assert _once(w, w_gap + s_gap + sigs) == []
        assert len(w.em) == len(set(w.em))
    asyncio.run(drive())


def test_delayed_leader_rows_that_cannot_drain_end_partial_over_budget_leader(
        tmp_path, monkeypatch):
    clock = _patch(monkeypatch)

    async def drive():
        w, gid, w_gap, s_gap = await _gap_world(tmp_path, "partial", clock)
        await _offer(w, W, RATE)
        await _drain_lane(w.tr, w.tr.leaderq)
        clock.tick(POLL_S)
        await _poll(w, S)
        await _poll(w, W)
        assert w.state(gid) is GapState.RECOVERY_PENDING
        clock.tick(6 * 3600 + 1)                        # nothing drains
        _sweep(w)
        assert w.state(gid) is GapState.PARTIAL
        assert w.app.gapstore.get(gid).reason == "over-budget-leader"
        part = [r for r in _watch_rows(w, "partial")
                if r.get("reason") == "over-budget-leader"]
        assert part and W in part[-1]["evidence"]["over_budget_leader"]
    asyncio.run(drive())


# ------------------------------------------------ 5. the workers, live

def test_the_dedicated_leader_worker_drains_the_leader_queue_under_a_sensor_flood(
        tmp_path, monkeypatch):
    """Tracker.run's workers: the shared queue is packed with sensor
    rows whose fetch is slow; a leader signature enqueued behind them is
    delivered without waiting for the flood."""
    import time as _time
    from collections import deque

    async def solp():
        return 100.0
    monkeypatch.setattr(tracker_mod.S, "sol_price", solp)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda tx, wallet, s: (
        [{"side": "BUY", "mint": "MINT", "token_amount": 1.0,
          "sol_amount": 1.0, "ts": _time.time()}] if tx else []))

    async def drive():
        w = await _leader_world(tmp_path, "worker")
        slow = w.ch.add(40, addr=S)
        real_tx = w.ch.transaction

        async def transaction(sig):
            if sig in slow:
                await asyncio.sleep(0.05)
            return await real_tx(sig)
        w.ch.transaction = transaction
        w.tr._burst[S] = deque(maxlen=10 ** 6)          # no guard here

        async def no_poll(addr):                        # workers only
            return []
        w.tr.poll_wallet = no_poll
        w.tr.cfg.tracker.poll_interval_s = 0.02
        w.tr.cfg.tracker.poll_floor_s = 0.02
        stop = asyncio.Event()
        run = asyncio.create_task(w.tr.run(stop))
        await asyncio.sleep(0)
        for s in slow:
            w.tr.enqueue_sig(S, s)
        [lead] = w.ch.add(1)
        w.tr.enqueue_sig(W, lead)
        for _ in range(50):
            await asyncio.sleep(0.01)
            if lead in w.em:
                break
        sensors_done = sum(1 for s in slow if s in w.em)
        stop.set()
        await run
        assert lead in w.em
        assert sensors_done < len(slow), sensors_done
    asyncio.run(drive())
