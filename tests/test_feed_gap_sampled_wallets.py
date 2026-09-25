"""Record AB (2026-09-24): a sampled wallet in the gap proof.

A wallet whose inflow exceeds what the bot chooses to fetch — the
sensor cap or the burst guard dropping most of its rows by policy — is
never "caught up" in the sense the four proofs ask; it is sampled. Live,
DdwfjfVu (sensor tier, ~3,900 events a day, 881 sensor-cap and 687
burst-guard drops in 24 h) held eight natural wallet-ws gaps to the 6 h
catch-up timeout, each of them PARTIAL for that one wallet. The sweep
now classifies a watched wallet as ``sampled`` when, since the dispatch,
its policy drops exceed its fetch budget for the window:

    drops(since dispatch) > max_tx_per_poll x polls(since dispatch),
    with at least one completed poll since the dispatch

and a sensor-tier wallet so classified is excluded from the four proofs;
the gap ends RECOVERED with ``sampled`` in its evidence (never a bare
RECOVERED, never PARTIAL for that reason alone). A copy-lane LEADER over
the same budget is not excluded — its missed trades are money — it
blocks under its own reason, ``over-budget-leader``, and the timeout
names that reason. Real Tracker (real burst guard), real FeedGapStore,
real App._sweep_wallet_gap_watch; the chain is the paged stub."""
import asyncio
import time

from memehound.feedgap import GapState
import memehound.tracker as tracker_mod
from memehound.tracker import POLL_BACKGROUND_PRIORITY_MIN

from tests.test_tracker_live_gap_stall import W, World, _dispatch
from tests.test_tracker_cursor_debt import POLL_S, _burst, _patch
from tests.test_tracker_guard_drops_settle import _drop_rows

A = "WalletLEADERLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLL"
GUARD = 12
LIMIT = 6


def _stamp(w, addr):
    note = getattr(w.tr, "_note_polled", None)
    if note is not None:
        note(addr)
    else:
        w.tr._wallet_polled_at[addr] = time.monotonic()


async def _poll(w, addr):
    """One completed poll of ``addr`` (Tracker.run's stamp) + the sweep."""
    await w.tr.poll_wallet(addr)
    _stamp(w, addr)
    _sweep(w)


def _sweep(w):
    """The sweep, with its 5-minute pending-row throttle lifted so every
    sweep here writes what it saw."""
    from memehound.app import App
    for info in w.app._wallet_gap_watch.values():
        info["pending_audit_mono"] = None
    App._sweep_wallet_gap_watch(w.app, 6 * 3600)


def _watch_rows(w, decision):
    return [r for r in w.app.audit.rows
            if r.get("action") == "gap-watch" and r.get("decision") == decision]


async def _world(tmp_path, tag, w_priority):
    """W (the busy wallet, ``w_priority``) and A (a copy-lane leader),
    both tracked and baselined before the drop; then the drop, one
    in-gap row for each that the WS lane never delivered — W's fetch
    keeps missing (an owed row holds its cursor), A's answers."""
    w = World(tmp_path, tag)
    await w.baseline()                                 # W at S1
    w.tr.priorities[W] = w_priority
    w.ch.add(1, addr=A)
    w.tr.track(A, "manual", priority=10)
    await w.tr.poll_wallet(A)
    _stamp(w, A)
    await w.drop()
    [held] = w.ch.add(1)                               # W's in-gap row
    w.ch.null.add(held)
    a_gap = w.ch.add(1, addr=A)                        # A's in-gap row
    gid, behind, dispatched = _dispatch(w)
    assert sorted(behind) == sorted([A, W]), behind
    assert w.tr.priorities[W] == w_priority
    _sweep(w)                    # the sweep tick right after the dispatch
    return w, gid, held, a_gap


def _sampled_evidence(row):
    return row["evidence"].get("sampled")


# ------------------------------------------------- sensor tier: sampled

def test_sensor_wallet_over_budget_is_sampled_and_the_gap_recovers(
        tmp_path, monkeypatch):
    clock = _patch(monkeypatch)

    async def drive():
        w, gid, held, a_gap = await _world(
            tmp_path, "sampled", POLL_BACKGROUND_PRIORITY_MIN + 10)
        # before any poll since the dispatch nothing is classified, even
        # with drops on the books: the rule needs a completed poll
        await _burst(w, 44)                            # 12 pass, 32 dropped
        _sweep(w)
        pend = _watch_rows(w, "pending")
        assert pend and not _sampled_evidence(pend[-1])
        assert pend[-1]["evidence"]["cursor_uncommitted"] == sorted([A, W])
        clock.tick(POLL_S)
        await _poll(w, W)                              # held: miss, owed
        assert w.tr.cursor[W] == "S1"
        assert w.state(gid) is GapState.RECOVERY_PENDING   # A still behind
        pend = _watch_rows(w, "pending")
        info = _sampled_evidence(pend[-1])
        assert info and W in info, pend[-1]["evidence"]
        assert info[W]["drops"] == 32 and info[W]["polls"] == 1
        assert info[W]["budget"] == LIMIT
        assert info[W]["by"] == {"wallet-burst-guard": 32}
        assert pend[-1]["evidence"]["cursor_uncommitted"] == [A]
        await _poll(w, A)                              # A commits
        assert w.state(gid) is GapState.RECOVERED, w.state(gid).value
        gap = w.app.gapstore.get(gid)
        assert gap.boundary.get("sampled_count") == 1
        assert W[:8] in str(gap.boundary.get("sampled"))
        assert "32" in str(gap.boundary.get("sampled"))
        rec = _watch_rows(w, "recovered")
        assert rec and rec[-1]["reason"] == "sampled"
        assert list(_sampled_evidence(rec[-1])) == [W]
        assert w.tr.cursor[W] == "S1"                  # never waited for
        assert gid not in w.app._wallet_gap_watch
    asyncio.run(drive())


def test_sensor_wallet_under_budget_still_blocks_to_the_timeout(
        tmp_path, monkeypatch):
    """Drops at or under the fetch budget are not a sampled wallet: the
    poll had the slots to catch up and did not — the proof stands and
    the timeout names the ordinary reason."""
    clock = _patch(monkeypatch)

    async def drive():
        w, gid, held, a_gap = await _world(
            tmp_path, "under", POLL_BACKGROUND_PRIORITY_MIN + 10)
        await _burst(w, GUARD + LIMIT)                 # 6 dropped = budget
        clock.tick(POLL_S)
        await _poll(w, W)
        await _poll(w, A)
        assert w.state(gid) is GapState.RECOVERY_PENDING
        pend = _watch_rows(w, "pending")
        assert not _sampled_evidence(pend[-1])
        assert pend[-1]["evidence"]["cursor_uncommitted"] == [W]
        clock.tick(6 * 3600 + 1)
        _sweep(w)
        assert w.state(gid) is GapState.PARTIAL
        assert w.app.gapstore.get(gid).reason == "catchup-timeout"
    asyncio.run(drive())


# ------------------------------------------------- copy lane: it blocks

def test_copy_leader_over_budget_blocks_under_its_own_reason(
        tmp_path, monkeypatch):
    """Part 5 (2026-09-25): a leader's rows over its lane limit are
    DELAYED (owed), never dropped; the delayed rows count against the
    budget the same way, so the leader still blocks under its own
    reason and the gap never reads catchup-timeout for it."""
    clock = _patch(monkeypatch)

    async def drive():
        w, gid, held, a_gap = await _world(tmp_path, "leader", 10)
        limit = int(getattr(w.tr.cfg.tracker, "leader_fetch_per_min", None)
                    or getattr(tracker_mod, "LEADER_FETCH_PER_MIN", 0))
        assert limit > 0
        await _burst(w, limit + 32)                    # 32 delayed > 6
        assert _drop_rows(w, "wallet-burst-guard") == []
        clock.tick(POLL_S)
        await _poll(w, W)                              # held: miss, owed
        await _poll(w, A)                              # A commits
        assert w.state(gid) is GapState.RECOVERY_PENDING, w.state(gid).value
        pend = _watch_rows(w, "pending")
        ev = pend[-1]["evidence"]
        assert not ev.get("sampled")
        assert ev.get("over_budget_leader") and W in ev["over_budget_leader"]
        assert ev["over_budget_leader"][W]["deferred"] == 32
        assert ev["over_budget_leader"][W]["drops"] == 0
        assert ev["cursor_uncommitted"] == [W]
        clock.tick(6 * 3600 + 1)
        _sweep(w)
        assert w.state(gid) is GapState.PARTIAL
        assert w.app.gapstore.get(gid).reason == "over-budget-leader"
    asyncio.run(drive())


def test_copy_leader_over_budget_recovers_once_its_cursor_commits(
        tmp_path, monkeypatch):
    """The leader is never excluded, but it is not condemned either: the
    drain fetches its in-gap row, the cursor commits, the gap is a bare
    RECOVERED with nothing sampled."""
    clock = _patch(monkeypatch)

    async def drive():
        w, gid, held, a_gap = await _world(tmp_path, "leader2", 10)
        await _burst(w, 44)
        clock.tick(POLL_S)
        await _poll(w, W)
        await _poll(w, A)
        assert w.state(gid) is GapState.RECOVERY_PENDING
        w.ch.null.discard(held)
        clock.tick(POLL_S)
        await _poll(w, W)
        assert w.state(gid) is GapState.RECOVERED, w.state(gid).value
        gap = w.app.gapstore.get(gid)
        assert "sampled" not in gap.boundary
        assert w.em.count(held) == 1
    asyncio.run(drive())
