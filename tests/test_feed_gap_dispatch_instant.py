"""Re-attack V (2026-09-22), E8: a poll that ran DURING the outage walked
the few rows on chain at that moment and committed; more rows landed
after that commit and before the reconnect (the WS lane was down, the
poll had not come round again). ``wallets_behind(drop)`` read "committed
since the drop" as done, the dispatch named nobody, and the first sweep
wrote RECOVERED with those rows unemitted (they land on the next poll,
up to ~16 min later live). The proof instant is now the DISPATCH: a
commit must be at-or-after the reconnect dispatch to count as replay,
while membership (who owes the gap) stays keyed on the drop."""
import asyncio
import os
import time
from types import SimpleNamespace

from memehound.app import App
from memehound.feedgap import FeedGapStore, GapState

from tests.test_tracker_gap_head_paging import W, World, _patch


def _dispatch(w):
    """app.py _dispatch_gap_recovery, wallet-ws branch, verbatim."""
    gap = w.app.gapstore.open_gap("wallet-ws", "wallet feed",
                                  disconnected_mono=w.since)
    w.app.gapstore.close_transport(gap.id)
    since = float(gap.boundary["disconnected_mono"])
    dispatched = time.monotonic()
    behind = w.tr.wallets_behind(since, dispatched)
    if behind:
        w.tr.enqueue_gap_catchup(behind, gap.boundary)
    w.app._wallet_gap_watch[gap.id] = {
        "since_mono": since, "behind": len(behind),
        "wallets": tuple(behind), "dispatch_mono": dispatched}
    return gap.id, behind


def _sweep(w):
    App._sweep_wallet_gap_watch(w.app, 6 * 3600)


def test_commit_during_the_outage_is_not_recovery(tmp_path, monkeypatch):
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "e8")
        await w.baseline()
        await w.drop()
        await w.land(3)                           # S2..S4, WS down
        await w.tr.poll_wallet(W)                 # the outage-time poll
        w.tr._wallet_polled_at[W] = time.monotonic()
        assert w.tr.cursor[W] == "S4"
        assert w.tr._cursor_committed_at[W] >= w.since
        await w.land(4)                           # S5..S8 land, WS still down
        gid, behind = _dispatch(w)
        assert behind == [W], "committed during the outage: still behind"
        _sweep(w)                                 # first sweep, before any poll
        st = w.app.gapstore.get(gid)
        unemitted = [s for s in w.in_gap if s not in w.em]
        assert st.state is GapState.RECOVERY_PENDING, (
            f"{st.state.value} with {unemitted} unemitted")
        (row,) = [r for r in w.app.audit.rows
                  if r.get("reason") == "replay-incomplete"]
        assert row["evidence"]["cursor_uncommitted"] == [W]
        await w.poll()                            # the next poll delivers
        assert w.app.gapstore.get(gid).state is GapState.RECOVERED
        assert sorted(w.em, key=lambda s: int(s[1:])) == w.in_gap
    asyncio.run(drive())


def test_idle_wallet_still_recovers_on_its_first_poll_after_the_dispatch(
        tmp_path, monkeypatch):
    """Every pre-drop wallet is behind at the dispatch (the truth); one
    poll that commits the head clears it. Not over-strict."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "idle")
        await w.baseline()
        await w.drop()
        gid, behind = _dispatch(w)
        assert behind == [W]
        _sweep(w)
        assert w.app.gapstore.get(gid).state is GapState.RECOVERY_PENDING
        await w.poll()
        g = w.app.gapstore.get(gid)
        assert g.state is GapState.RECOVERED
        assert g.boundary["cursor"] == "committed"
    asyncio.run(drive())


def test_baseline_during_the_outage_is_still_partial_not_recovered(
        tmp_path, monkeypatch):
    """Pinned from 9deb4be: a wallet tracked before the drop whose FIRST
    poll baselined during the outage replayed nothing behind that
    baseline. The dispatch instant must not launder it: the sweep still
    ends the gap partial / baseline-no-cursor. (Had the dispatch instant
    applied to baselines too, ZZ would be "behind" until its next real
    commit — which pops the baseline stamp — and the gap would go
    RECOVERED over a span nobody fetched.)"""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "base")
        await w.baseline()
        w.ch.add(1, "ZZ")                         # a second wallet's chain
        w.tr.track("ZZ", "manual", priority=10)   # tracked, never polled
        await asyncio.sleep(0)
        await w.drop()
        w.ch.add(1, "ZZ")
        await w.tr.poll_wallet("ZZ")              # outage-time BASELINE
        w.tr._wallet_polled_at["ZZ"] = time.monotonic()
        assert w.tr._baseline_polled_at["ZZ"] >= w.since
        gid, behind = _dispatch(w)
        assert behind == [W]                      # ZZ: nothing to catch up
        for _ in range(3):
            await w.poll()
            await w.tr.poll_wallet("ZZ")
            w.tr._wallet_polled_at["ZZ"] = time.monotonic()
            _sweep(w)
        g = w.app.gapstore.get(gid)
        assert (g.state, g.reason) == (GapState.PARTIAL, "baseline-no-cursor")
    asyncio.run(drive())
