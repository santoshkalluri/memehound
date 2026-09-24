"""Record AB (2026-09-24): why DdwfjfVu never committed after record AA.

Live, after the 08:47 PDT deploy of record AA, eight natural wallet-ws
gaps each drained to ONE uncommitted wallet within the hour and then sat
on it to the 6 h catch-up timeout. Record AA holds for every row this
process decided (not one of its 1,356 drops was ever fetched by the
poll). What holds the cursor is the span BELOW the deploy: the wallet's
cursor is a rebaseline head from 08:30 UTC (an old-process
``poll-gap-irrecoverable`` resync at 10:49), and between it and the
restart sit ~340 rows nobody decided — 214 the OLD code's burst guard
dropped without settling, and ~130 the old process had delivered and
emitted whose settled marks that rebaseline TRIMMED away (the window
shrinks to 64 rows at every commit, whatever sits above the committed
head). The walk drains them oldest-first at max_tx_per_poll (6) a poll,
this wallet polls every 16..35 min, every head read since the deploy
stacks above that span, and every one of those rows is 17 h old when it
is fetched — marked stale and skipped by every lane. Two mechanisms,
both fixed here:

- a backlog row older than ``cursor_max_age_s`` (the same bar the
  restore path and the owed-row release already apply) is released by
  policy, audited, never fetched: a cursor is never held for hours by
  rows the bot will discard on arrival;
- a commit at an OLDER head (record X, newer heads still draining) or a
  resync rebaseline trims nothing: the settled rows above the committed
  head keep their marks, live and durable. Trimming at such a commit
  un-settled hundreds of delivered rows, which the next walk fetched six
  a poll and emitted a second time.

Real Tracker, real FeedGapStore and App sweep, real WalletCursorStore,
real ``enqueue_sig`` (burst guard) and ``process_sig`` (sensor cap);
the chain is the paged stub with a controllable clock."""
import asyncio
import math
import time

import memehound.tracker as tracker_mod
from memehound.feedgap import GapState
from memehound.wallet_cursor_store import WalletCursorStore

import tests.test_tracker_gap_head_paging as paging
import tests.test_tracker_live_gap_stall as stall
from tests.test_tracker_live_gap_stall import (
    LIMIT, W, World, _dispatch, _evict_seen, _once)
from tests.test_tracker_guard_drops_settle import _drain, _drop_rows

MAX_AGE = 6 * 3600.0
POLL_S = 16 * 60.0                 # the live sensor cadence (16..35 min)


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0
        self.mono = 10_000.0

    def tick(self, s):
        self.now += float(s)
        self.mono += float(s)


class Chain(stall.Chain):
    """Rows carry the wall clock as block time; ``age`` moves a row's
    block time into the past (rows an earlier process never decided)."""

    def __init__(self):
        super().__init__()
        self.bt: dict[str, float] = {}

    def add(self, k, addr=W):
        out = super().add(k, addr)
        base = time.time()
        for i, sig in enumerate(out):
            self.bt[sig] = base + i * 0.001
        return out

    def age(self, sigs, seconds):
        for sig in sigs:
            self.bt[sig] = self.bt[sig] - float(seconds)

    async def signatures_page(self, addr, limit=25, before=None):
        rows = await super().signatures_page(addr, limit=limit,
                                             before=before)
        for row in rows:
            row["blockTime"] = self.bt.get(row["signature"],
                                           row["blockTime"])
        return rows


def _patch(monkeypatch):
    stall._patch(monkeypatch)
    monkeypatch.setattr(paging, "Chain", Chain)
    clock = Clock()
    monkeypatch.setattr(time, "time", lambda: clock.now)
    monkeypatch.setattr(time, "monotonic", lambda: clock.mono)
    return clock


async def _burst(w, k):
    """``k`` rows land and the WS feed offers each to the real
    ``enqueue_sig``; the workers drain what the guard let through (the
    sensor cap then drops what is over the wallet's ration)."""
    sigs = w.ch.add(k)
    for s in sigs:
        w.tr.enqueue_sig(W, s)
    await _drain(w.tr)
    return sigs


def _aged_rows(w):
    return [r for r in w.tr.audit.rows
            if r.get("reason") == "poll-gap-rows-older-than-max-age"]


def _sensor(w, per_day):
    """DdwfjfVu's tier: watch-only, with the per-wallet daily ration."""
    w.tr.priorities[W] = 60
    w.tr.cfg.tracker.sensor_wallet_tx_per_day = per_day


# ------------------------------------------------- the live shape, exact

def test_live_shape_undecided_old_rows_are_released_by_age_not_drained(
        tmp_path, monkeypatch):
    """DdwfjfVu after the deploy: cursor at a 7 h old head, ~300 rows
    above it that no process decided (old-code guard drops, trimmed
    marks), then the live inflow — 44 rows a 16-minute poll interval,
    the burst guard passing 12 a minute, the sensor cap dropping the
    rest once the ration is spent — and a gap dispatched now. The walk
    used to fetch six of the old rows a poll (every one 7 h+ old, marked
    stale on arrival) and no head read since the dispatch could commit
    before all of them were gone: ceil(300 / 6) = 50 polls at 16..35
    min, longer than the 6 h catch-up timeout, every gap PARTIAL.
    Rows older than cursor_max_age_s are released by policy on the
    first poll (one audit row, the count), none is fetched, the cursor
    commits at the head read after the dispatch, the gap is RECOVERED
    on that sweep, and the cursor keeps following the head while the
    drops go on."""
    clock = _patch(monkeypatch)
    debt, rate = 300, 44

    async def drive():
        w = World(tmp_path, "live")
        await w.baseline()                             # S1
        old = w.ch.add(debt)                           # never decided
        w.ch.age(old + ["S1"], 7 * 3600)
        _sensor(w, per_day=20)
        await w.drop()
        gid, behind, dispatched = _dispatch(w)
        assert behind == [W]
        fetched_before = len(w.ch.tx_calls)
        await _burst(w, rate)
        clock.tick(POLL_S)
        await w.poll()                                 # the ONE poll
        fetched = w.ch.tx_calls[fetched_before:]
        assert w.state(gid) is GapState.RECOVERED, (
            f"{w.state(gid).value} after 1 poll: cursor {w.tr.cursor[W]}, "
            f"backlog {len(w.tr._poll_gap_rows.get(W) or ())}, old rows "
            f"fetched {len(set(fetched) & set(old))} of {debt} "
            f"(oldest-first: {[s for s in fetched if s in old][:6]})")
        assert w.tr.cursor[W] == w.ch.sigs[W][0]
        assert w.tr._cursor_committed_at[W] >= dispatched
        assert not set(fetched) & set(old), "an aged row was fetched"
        rows = _aged_rows(w)
        assert len(rows) == 1 and rows[0]["decision"] == "irrecoverable"
        assert rows[0]["evidence"]["released"] == debt
        assert rows[0]["evidence"]["max_age_s"] == MAX_AGE
        # record AA still holds: no dropped row was fetched either
        dropped = {r["evidence"]["sig"] for r in w.tr.audit.rows
                   if r.get("action") == "drop"}
        assert dropped and not set(fetched) & dropped
        assert not [s for s in old if s in w.em], "an aged row emitted"
        for _ in range(6):
            await _burst(w, rate)
            clock.tick(POLL_S)
            await w.poll()
            assert w.tr.cursor[W] == w.ch.sigs[W][0]
        assert len(w.em) == len(set(w.em))
    asyncio.run(drive())


def test_a_backlog_row_never_holds_the_cursor_longer_than_the_age_cap(
        tmp_path, monkeypatch):
    """The bound, stated: rows the WS lane missed (a real outage, G rows)
    still drain at max_tx_per_poll a poll and are emitted once — but a
    row that turns cursor_max_age_s old while it waits is released, so
    the cursor is held for at most max_age + one poll after the rows
    landed, never ceil(G / LIMIT) polls. 200 rows one hour old: the
    drain alone needs 34 polls (9 h at 16 min); the release lands at
    5 h. Every row fetched before that is emitted exactly once."""
    clock = _patch(monkeypatch)
    in_gap, age = 200, 3600.0

    async def drive():
        w = World(tmp_path, "bound")
        await w.baseline()
        await w.drop()
        await w.land(in_gap)                           # WS never saw them
        gap_rows = list(w.in_gap)
        w.ch.age(gap_rows + ["S1"], age)
        gid, behind, dispatched = _dispatch(w)
        bound = math.ceil((MAX_AGE - age) / POLL_S) + 1
        polls = 0
        while polls < bound:
            await w.land(1)                            # the head moves
            clock.tick(POLL_S)
            await w.poll()
            polls += 1
            if w.state(gid) is not GapState.RECOVERY_PENDING:
                break
        assert w.state(gid) is GapState.RECOVERED, (
            f"{w.state(gid).value} after {polls} polls (bound {bound}), "
            f"cursor {w.tr.cursor[W]}, backlog "
            f"{len(w.tr._poll_gap_rows.get(W) or ())}")
        fetched = [s for s in w.ch.tx_calls if s in set(gap_rows)]
        assert fetched == gap_rows[:len(fetched)], "not oldest-first"
        assert _once(w, fetched) == []
        released = sum(r["evidence"]["released"] for r in _aged_rows(w))
        assert len(fetched) + released == in_gap, (len(fetched), released)
        assert not set(gap_rows[len(fetched):]) & set(w.em)
    asyncio.run(drive())


def test_rows_inside_the_age_cap_are_still_fetched_and_emitted_once(
        tmp_path, monkeypatch):
    """Nothing under the bar changes: 20 rows the WS lane missed, all
    younger than the cap, drain at LIMIT a poll, each emitted once, no
    release row written."""
    clock = _patch(monkeypatch)
    in_gap = 20

    async def drive():
        w = World(tmp_path, "young")
        await w.baseline()
        await w.drop()
        await w.land(in_gap)
        gap_rows = list(w.in_gap)
        gid, _behind, _at = _dispatch(w)
        polls = 0
        while polls < math.ceil(in_gap / LIMIT) + 1:
            clock.tick(POLL_S)
            await w.poll()
            polls += 1
            if w.state(gid) is not GapState.RECOVERY_PENDING:
                break
        assert w.state(gid) is GapState.RECOVERED, w.state(gid).value
        assert _once(w, gap_rows) == []
        assert _aged_rows(w) == []
    asyncio.run(drive())


# ---------------------------------- the trim at a commit below the head

def test_a_commit_at_an_older_head_keeps_the_settled_rows_above_it(
        tmp_path, monkeypatch):
    """Record X commits at the newest head whose rows are all settled
    while newer heads still drain. The commit then trimmed the wallet's
    window to its 64-row tail and the durable window with it, as if
    everything settled were behind the cursor — but 200 delivered rows
    sat ABOVE that head. Once the shared seen set cycled (300 wallets do
    it in minutes) they were settled nowhere: a rewalk re-fetched them,
    and the next process (restored at that head) fetched them six a
    poll and emitted every one a second time."""
    _patch(monkeypatch)
    path = str(tmp_path / "wallet-cursors.json")

    async def drive():
        w = World(tmp_path, "older")
        w.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
        await w.baseline()                             # S1
        await w.land(48)                               # S2..S49 delivered
        [s50] = w.ch.add(1)                            # missed, and the
        w.ch.null.add(s50)                             # fetch misses too
        await w.land(51)                               # S51..S101
        await w.tr.poll_wallet(W)                      # head H1 = S101
        assert w.tr.cursor[W] == "S1"                  # S50 owed
        await w.land(98)                               # S102..S199
        [s200] = w.ch.add(1)
        w.ch.null.add(s200)
        await w.land(101)                              # S201..S301
        await w.tr.poll_wallet(W)                      # head H2 = S301
        assert w.tr.cursor[W] == "S1"
        above = [f"S{i}" for i in range(102, 302) if i != 200]
        assert _once(w, above) == []
        await _evict_seen(w)                           # the shared set cycles:
        assert all(w.tr._settled(W, s) for s in above)  # window-settled
        w.ch.null.discard(s50)
        await w.tr.poll_wallet(W)                      # S50 lands: H1 done
        assert w.tr.cursor[W] == "S101", w.tr.cursor[W]
        lost = [s for s in above if not w.tr._settled(W, s)]
        assert lost == [], f"{len(lost)} settled rows above S101 forgotten: {lost[:4]}.."
        w.tr.cursor_store.flush(force=True)
        durable = set(WalletCursorStore(path).restore(W)["recent"])
        missing = [s for s in above if s not in durable]
        assert missing == [], f"{len(missing)} not durable: {missing[:4]}.."
        # the next process, restored at S101, must fetch S200 and nothing
        # else, and emit nothing a second time
        w2 = World(tmp_path, "older2")
        w2.ch = w.ch
        w2.tr.rpc = w.ch
        w2.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
        w2.tr.track(W, "manual", priority=10)
        assert w2.tr.cursor[W] == "S101"
        w.ch.null.discard(s200)
        fetched_before = len(w.ch.tx_calls)
        await w2.tr.poll_wallet(W)
        fetched = w.ch.tx_calls[fetched_before:]
        assert fetched == [s200], fetched
        assert w2.tr.cursor[W] == "S301"
        assert w2.em == [s200]
    asyncio.run(drive())


def test_a_resync_rebaseline_keeps_the_settled_rows_above_it(
        tmp_path, monkeypatch):
    """DdwfjfVu's own history (09-23 10:49 UTC): three too-large strikes
    released the span and rebaselined at the head the walk started
    from, two hours earlier. The rows the WS lane had delivered above
    that head meanwhile were settled — and the baseline commit trimmed
    their marks to the 64-row tail. The next walk found them unsettled
    and fetched them six a poll, hours old, emitting each again; that
    is where a third of the live debt came from."""
    _patch(monkeypatch)
    monkeypatch.setattr(tracker_mod, "POLL_GAP_MAX", 100)

    async def drive():
        w = World(tmp_path, "resync")
        await w.baseline()                             # S1
        await w.land(150)                              # deeper than the cap
        await _evict_seen(w)
        await w.land(30)
        h0 = w.ch.sigs[W][0]                           # the walk's start head
        above = []
        for _ in range(tracker_mod.POLL_GAP_RESYNC_AFTER):
            await w.tr.poll_wallet(W)                  # a strike each
            await w.land(30)                           # inflow, delivered
            above = w.ch.sigs[W][:30] + above
        rel = [r for r in w.tr.audit.rows
               if r.get("reason") == "poll-gap-irrecoverable"]
        assert len(rel) == 1 and rel[0]["evidence"]["rebaselined_to"] == h0
        assert w.tr.cursor[W] == h0
        assert len(above) == 90 and _once(w, above) == []
        await _evict_seen(w)
        lost = [s for s in above if not w.tr._settled(W, s)]
        assert lost == [], f"{len(lost)} settled rows above the baseline forgotten"
        fetched_before = len(w.ch.tx_calls)
        await w.tr.poll_wallet(W)
        assert w.ch.tx_calls[fetched_before:] == []
        assert w.tr.cursor[W] == above[0], (w.tr.cursor[W], above[0])
        assert _once(w, above) == []
    asyncio.run(drive())
