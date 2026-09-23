"""Live gap stall (2026-09-23, record X): since be7a436 every wallet-ws
gap drained to a handful of wallets and stalled there until the 6 h
catch-up timeout; not one reached RECOVERED. The live evidence
(gap-watch pending rows, data/wallet-cursors.json) shows three shapes
on the poll path plus two restore/idle edges:

- a wallet whose rows the WS lane DID deliver still drained them six a
  poll: the backlog settle test asked only the 800-entry shared ``seen``
  set, and 300 wallets cycle it in minutes, so a row settled an hour ago
  was re-selected (a window hit, no fetch) at max_tx_per_poll per poll —
  4U9s6ktk: backlog 290 -> 165 over ten hours, exactly 6 per poll;
- a deep cursor (restored 27 h old) was walked ONE page per poll —
  EfsH2Nd5: continuation set, backlog growing 25 a poll for 14 hours;
- a wallet with continuous WS-missed inflow (burst guard) never had an
  empty backlog, so the cursor never committed and the gap never
  recovered — DdwfjfVu (752 events / 6 h, 192 burst drops);
- owed rows restored from disk restarted their age anchor in RAM, so
  five rows stayed owed for more than the 6 h cap (EfsH2Nd5);
- a wallet with no on-chain history, or a lagging provider page whose
  head is older than the cursor, could never produce the proof.

Real Tracker, FeedGapStore, App._sweep_wallet_gap_watch and
WalletCursorStore; the chain is a paged stub."""
import asyncio
import json
import math
import os
import time

import memehound.tracker as tracker_mod
from memehound.app import App
from memehound.feedgap import GapState
from memehound.tracker import Tracker
from memehound.wallet_cursor_store import WalletCursorStore

import tests.test_tracker_gap_head_paging as paging
from tests.test_tracker_gap_head_paging import W, World

B = "WalletBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
LIMIT = 6


class Chain(paging.Chain):
    """The paging chain plus fetch misses (``null``) and a fetch log."""

    def __init__(self):
        super().__init__()
        self.null = set()
        self.tx_calls = []

    async def transaction(self, sig):
        self.tx_calls.append(sig)
        if sig in self.null:
            return None
        return {"sig": sig}


def _patch(monkeypatch):
    paging._patch(monkeypatch)
    monkeypatch.setattr(paging, "Chain", Chain)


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
    return gap.id, behind, dispatched


def _sweep(w):
    App._sweep_wallet_gap_watch(w.app, 6 * 3600)


async def _evict_seen(w, n=tracker_mod.SEEN_MAX + 100):
    """Other wallets' WS traffic cycles the shared seen set, as 300 live
    wallets do within minutes."""
    if B not in w.tr.wallets:
        w.tr.track(B, "manual", priority=10)
    for s in w.ch.add(n, addr=B):
        await w.tr.process_sig(B, s, origin="ws")


def _once(w, sigs):
    return [s for s in sigs if w.em.count(s) != 1]


# ------------------------------------------------- item 2: WS-settled rows

def test_ws_settled_rows_evicted_from_seen_settle_in_one_poll(
        tmp_path, monkeypatch):
    """4U9s6ktk's shape: 40 rows the WS lane delivered, then evicted from
    the shared seen set by other wallets' traffic. One poll must settle
    all of them (window hits, no fetch) and commit; the gap it owes is
    RECOVERED on that poll's sweep."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "evict")
        await w.baseline()
        await w.drop()
        gid, behind, _ = _dispatch(w)
        assert behind == [W]
        w.ws_up = True                            # the socket is back
        await w.land(40)                          # WS delivers, live
        await _evict_seen(w)                      # B: tracked after the drop
        assert not any((W, s) in w.tr.seen for s in w.ch.sigs[W][:40])
        tx_before = w.ch.n
        await w.poll()
        assert w.tr.cursor[W] == "S41", w.tr.cursor[W]
        assert w.tr.replay_pending((W,)) == {}
        assert w.app.gapstore.get(gid).state is GapState.RECOVERED
        assert _once(w, w.ch.sigs[W][:40]) == []      # nothing twice
    asyncio.run(drive())


def test_deep_cursor_is_reached_within_one_poll(tmp_path, monkeypatch):
    """EfsH2Nd5's shape: the cursor sits 300 rows down (12 pages). The
    walk used to read one page a poll (12 polls, ~6 h live at the
    sensor cadence); it must reach the cursor in one poll, bounded by
    POLL_GAP_HEAD_PAGES pages."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "deep")
        await w.baseline()
        await w.land(300)                         # WS delivered ...
        await w.drop()
        gid, behind, _ = _dispatch(w)
        await _evict_seen(w)                      # ... and long evicted
        calls = w.ch.page_calls
        await w.poll()
        assert W in w.tr._poll_gap_ready or w.tr.cursor[W] == "S301"
        assert W not in w.tr._poll_gap_before, "walk still paging"
        assert w.ch.page_calls - calls <= tracker_mod.POLL_GAP_HEAD_PAGES
        assert w.tr.cursor[W] == "S301"
        assert w.app.gapstore.get(gid).state is GapState.RECOVERED
        assert _once(w, w.ch.sigs[W][:300]) == []
    asyncio.run(drive())


def test_continuous_missed_inflow_commits_at_the_walk_head(
        tmp_path, monkeypatch):
    """DdwfjfVu's shape: 20 in-gap rows the WS lane missed, then 10 more
    MISSED rows land between every poll (burst guard). The backlog is
    never empty, so the old rule (commit only when the backlog is empty)
    never committed and the gap never recovered. The walk must commit
    at the head it started from once every row at or below that head
    is settled — bound: ceil((in_gap + rate) / max_tx_per_poll) polls
    (+1 for the sweep after the committing poll) — with every in-gap
    row emitted once, and keep committing head by head afterwards."""
    _patch(monkeypatch)
    in_gap, rate = 20, 10

    async def drive():
        w = World(tmp_path, "inflow")
        await w.baseline()
        await w.drop()
        await w.land(in_gap)
        gid, behind, dispatched = _dispatch(w)
        gap_rows = list(w.in_gap)
        w.ws_up = False                           # the guard keeps dropping
        bound = math.ceil((in_gap + rate) / LIMIT) + 1
        polls = 0
        while polls < bound:
            await w.land(rate)
            await w.poll()
            polls += 1
            if w.state(gid) is not GapState.RECOVERY_PENDING:
                break
        assert w.state(gid) is GapState.RECOVERED, (
            f"{w.state(gid).value} after {polls} polls (bound {bound}), "
            f"cursor {w.tr.cursor[W]}, backlog "
            f"{len(w.tr._poll_gap_rows.get(W) or ())}")
        assert _once(w, gap_rows) == []
        committed = w.tr._cursor_committed_at[W]
        assert committed >= dispatched
        head_at_commit = w.tr.cursor[W]
        assert head_at_commit != "S1"
        # the cursor keeps moving head by head while the inflow goes on
        for _ in range(6):
            await w.land(rate)
            await w.poll()
        assert int(w.tr.cursor[W][1:]) > int(head_at_commit[1:])
        assert len(w.em) == len(set(w.em)), "a row emitted twice"
    asyncio.run(drive())


# ------------------------------------------------------ item 1: idle edges

def test_idle_wallet_head_equals_cursor_commits_on_the_first_poll(
        tmp_path, monkeypatch):
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "idle")
        await w.baseline()
        await w.drop()
        gid, behind, dispatched = _dispatch(w)
        await w.poll()
        assert w.tr._cursor_committed_at[W] >= dispatched
        assert w.app.gapstore.get(gid).state is GapState.RECOVERED
    asyncio.run(drive())


def test_wallet_with_no_history_does_not_block_a_gap(tmp_path, monkeypatch):
    """A tracked wallet with no signature on chain (nothing to baseline,
    nothing to commit) is polled every sweep and never produced the
    proof: it held every gap to the catch-up timeout. Reading the chain
    to its end after the dispatch is the proof for such a wallet."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "nohist")
        w.tr.track(W, "manual", priority=10)      # chain empty for W
        await asyncio.sleep(0)
        await w.drop()
        gid, behind, dispatched = _dispatch(w)
        assert behind == [W]
        await w.poll()
        assert w.tr.cursor.get(W) is None
        assert w.tr._cursor_committed_at.get(W, -1) >= dispatched
        assert w.app.gapstore.get(gid).state is GapState.RECOVERED
    asyncio.run(drive())


def test_page_head_older_than_the_cursor_is_not_a_walk(tmp_path, monkeypatch):
    """A provider view behind our cursor (head page older than the
    cursor's block time): the walk used to page down through the whole
    history looking for the cursor, one page a poll (a day for a busy
    wallet), before the cursor-not-found release. The cursor cannot be
    on or below such a page, so it is that consecutive strike at once:
    one audit row, no continuation, no paging, cursor untouched, no
    progress stamp; the next poll against a caught-up provider walks
    normally and resets the strike. Three in a row still release."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "lag")
        w.ch.add(50)
        w.tr.track(W, "manual", priority=10)
        await w.tr.poll_wallet(W)                 # baseline at S50
        assert w.tr.cursor[W] == "S50"
        stamp = w.tr._cursor_committed_at.get(W)
        full = list(w.ch.sigs[W])
        w.ch.sigs[W] = full[20:]                  # the lagging node: S30..S1
        calls = w.ch.page_calls
        await w.tr.poll_wallet(W)
        assert w.ch.page_calls - calls == 1       # no paging down
        assert w.tr.cursor[W] == "S50"
        assert W not in w.tr._poll_gap_before
        assert w.tr._poll_gap_too_large.get(W) == 1
        rows = [r for r in w.tr.audit.rows
                if r.get("reason") == "poll-gap-cursor-not-found"]
        assert len(rows) == 1 and rows[0]["decision"] == "defer"
        assert rows[0]["evidence"]["head_behind_cursor"] is True
        assert rows[0]["evidence"]["boundary"] == "S50"
        assert w.tr._cursor_committed_at.get(W) == stamp
        w.ch.sigs[W] = full
        new = w.ch.add(10)                        # S51..S60
        for _ in range(3):
            await w.tr.poll_wallet(W)
        assert w.tr.cursor[W] == "S60"
        assert w.tr._poll_gap_too_large.get(W) is None
        assert _once(w, new) == []
        assert not [r for r in w.tr.audit.rows
                    if r.get("decision") == "irrecoverable"]
        # three lagging polls in a row: the span is released, audited,
        # and the wallet rebaselines at the head it can see
        w.ch.sigs[W] = list(w.ch.sigs[W])[20:]   # S40..S1
        for _ in range(3):
            await w.tr.poll_wallet(W)
        rel = [r for r in w.tr.audit.rows if r.get("decision") == "irrecoverable"]
        assert len(rel) == 1 and rel[0]["evidence"]["strikes"] == 3
        assert w.tr.cursor[W] == "S40"
    asyncio.run(drive())


# --------------------------------------------- item 3: restored owed rows

def _row(sig, owed, owed_since=None, updated_at=None):
    row = {"sig": sig, "block_time": 1.0, "generation": 1,
           "updated_at": time.time() if updated_at is None else updated_at,
           "recent": [], "owed": list(owed)}
    if owed_since is not None:
        row["owed_since"] = dict(owed_since)
    return row


def _write_store(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"v": 1, "wallets": rows}, fh)


def test_store_keeps_first_miss_time_beside_each_owed_row(tmp_path):
    path = str(tmp_path / "wallet-cursors.json")
    st = WalletCursorStore(path, flush_every_s=0)
    now = time.time()
    st.note(W, "S1", block_time=1.0, at=now)
    st.note_owed(W, "X", True, at=now - 100)
    st.note_owed(W, "X", True, at=now)              # a second miss: unchanged
    st.note_owed(W, "Y", True, at=now - 5)
    st.flush(force=True)
    again = WalletCursorStore(path, flush_every_s=0)
    row = again.restore(W)
    assert row["owed"] == ["X", "Y"]
    assert row["owed_since"] == {"X": now - 100, "Y": now - 5}
    again.note_owed(W, "X", False, at=now)
    again.note(W, "S2", block_time=2.0, at=now)     # a commit keeps it
    again.flush(force=True)
    row = WalletCursorStore(path).restore(W)
    assert row["owed"] == ["Y"] and row["owed_since"] == {"Y": now - 5}
    # an older file without the map still restores (no first-miss known)
    _write_store(path, {W: _row("S1", ["Z"])})
    row = WalletCursorStore(path).restore(W)
    assert row["owed"] == ["Z"] and row["owed_since"] == {}


def test_restored_owed_row_past_the_age_cap_is_released_with_a_row(
        tmp_path, monkeypatch):
    """EfsH2Nd5: five owed rows for more than 6 h. Restored rows counted
    their age from the restart, so a row rarely attempted never hit the
    cap. The persisted first-miss time applies at restore: past the cap
    the row is released with the audited irrecoverable row, on disk too;
    inside the cap it stays owed and its next counted miss judges the
    age from the persisted time, not from the restart."""
    _patch(monkeypatch)
    path = str(tmp_path / "wallet-cursors.json")
    now = time.time()
    old, young = "S9001", "S9002"
    _write_store(path, {W: _row("S1", [old, young], {
        old: now - 7 * 3600, young: now - 5 * 3600})})
    w = World(tmp_path, "owed")
    w.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
    w.ch.add(1)                                   # S1 on chain
    w.tr.track(W, "manual", priority=10)
    assert w.tr.cursor[W] == "S1"
    rel = [r for r in w.tr.audit.rows if r["action"] == "irrecoverable-sig"]
    assert [r["evidence"]["sig"] for r in rel] == [old]
    assert rel[0]["decision"] == "irrecoverable"
    assert rel[0]["evidence"]["restored"] is True
    assert rel[0]["evidence"]["age_s"] >= 7 * 3600 - 5
    assert w.tr.gap_retry_pending([W]) == 1        # YOUNG still owed
    assert w.tr.cursor_store.restore(W)["owed"] == [young]
    # the young row misses again 5 h in: judged from the persisted first
    # miss, not from this process's start
    w.tr.cursor_max_age_s = 4 * 3600.0
    w.ch.null = {young}
    w.ch.sigs[W].insert(0, young)

    async def drive():
        await w.tr.poll_wallet(W)
    asyncio.run(drive())
    rel = [r for r in w.tr.audit.rows if r["action"] == "irrecoverable-sig"]
    assert [r["evidence"]["sig"] for r in rel] == [old, young]
    assert rel[1]["evidence"]["age_s"] >= 5 * 3600 - 5
    assert w.tr.gap_retry_pending([W]) == 0
    assert w.tr.cursor_store.restore(W)["owed"] == []


def test_restored_owed_rows_are_attempted_every_poll(tmp_path, monkeypatch):
    _patch(monkeypatch)
    path = str(tmp_path / "wallet-cursors.json")
    now = time.time()
    owed = ["S9001", "S9002", "S9003"]
    _write_store(path, {W: _row("S1", owed, {s: now - 60 for s in owed})})
    w = World(tmp_path, "attempt")
    w.tr.cursor_store = WalletCursorStore(path, flush_every_s=0)
    w.ch.add(1)
    for s in owed:
        w.ch.sigs[W].insert(0, s)
    w.ch.null = set(owed)
    w.tr.track(W, "manual", priority=10)

    async def drive():
        for _ in range(3):
            calls = len(w.ch.tx_calls)
            await w.tr.poll_wallet(W)
            assert set(w.ch.tx_calls[calls:]) == set(owed)
    asyncio.run(drive())


# ---------------------------------------------- item 4: membership ends

def test_untracked_wallet_leaves_every_proof(tmp_path, monkeypatch):
    """E5: the obligation dies with membership. All four proofs must
    stop naming an untracked wallet even while its state was mid-walk."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "untrack")
        await w.baseline()
        w.tr.track(B, "manual", priority=10)
        w.ch.add(1, addr=B)
        await w.tr.poll_wallet(B)
        w.tr._wallet_polled_at[B] = time.monotonic()
        await w.drop()
        await w.land(30)                          # W busy, missed
        w.ch.null = {w.in_gap[3]}                 # one fetch owed
        gid, behind, dispatched = _dispatch(w)
        assert sorted(behind) == sorted([W, B])
        await w.tr.poll_wallet(W)
        w.tr._wallet_polled_at[W] = time.monotonic()
        assert w.tr.replay_pending((W,)) and w.tr.gap_retry_pending((W,))
        _sweep(w)
        assert w.state(gid) is GapState.RECOVERY_PENDING
        w.tr.untrack(W)
        since = w.since
        assert W not in w.tr.wallets_behind(since, dispatched)
        assert w.tr.cursor_uncommitted((W, B), since, dispatched) == [B]
        assert w.tr.replay_pending((W, B)) == {}
        assert w.tr.gap_retry_pending((W, B)) == 0
        await w.tr.poll_wallet(B)
        w.tr._wallet_polled_at[B] = time.monotonic()
        _sweep(w)
        assert w.state(gid) is GapState.RECOVERED
    asyncio.run(drive())
