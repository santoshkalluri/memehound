"""Audit 2026-09-21 finding 1D: RECOVERED needs the cursor to have MOVED.

The wallet-ws gap sweep asked three questions (every behind wallet polled
since the drop? no retry owed? no walk half done?) and none of them was
"did the cursor commit past the gap?". Two polls answer all three with
"fine" while moving nothing: an empty head page from the provider for a
wallet that has a cursor, and the A3 head-rewalk reset that clears a
draining backlog when more than a page of new rows lands. Both wrote
RECOVERED with 25-45 rows still owed and the catch-up queue empty; the
rows arrived hours later through the ordinary rotation.

Real Tracker, FeedGapStore, App._sweep_wallet_gap_watch, WalletCursorStore;
the RPC is a paged signature chain (a real provider's shape); the
wallet-ws dispatch closure (app.py _dispatch_gap_recovery) is inlined.
"""
import asyncio
import os
import time
from copy import deepcopy
from types import SimpleNamespace

import pytest

from memehound import tracker as tracker_mod
from memehound.app import App
from memehound.config import DEFAULTS, Section
from memehound.feedgap import FeedGapStore, GapState
from memehound.tracker import Tracker
from memehound.wallet_cursor_store import WalletCursorStore

W = "DWGwotkVwBg3HFfCL9Yb3jnZwUtmoJVKZ2Bt5rerB674"
W2 = "7uZXvZyVtedt8yv7KovZhxW7pZ9DP5pqGryndyMjpump"
MINT = "7uZXvZyVtedt8yv7KovZhxW7pZ9DP5pqGryndyMjpump"
S = [f"S{i}" for i in range(1, 26)]           # the 25 in-gap signatures


class _Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **f):
        self.rows.append({"stage": stage, "action": action, **f})


def _tx(wallet, mint, bt):
    return {"blockTime": bt,
            "transaction": {"message": {"accountKeys": [wallet, "o"]}},
            "meta": {"err": None, "fee": 5000,
                     "preBalances": [int(10e9), 0],
                     "postBalances": [int(9e9), 0], "preTokenBalances": [],
                     "postTokenBalances": [{"owner": wallet, "mint": mint,
                                            "uiTokenAmount":
                                                {"uiAmount": 1000.0}}]}}


class _PagedRpc:
    """chain[addr] newest-first; pages like a real provider."""

    def __init__(self):
        self.chain = {}
        self.txs = {}

    async def transaction(self, sig):
        return self.txs.get(sig)

    async def signatures_page(self, addr, limit=20, before=None):
        c = self.chain.get(addr, [])
        start = 0
        if before is not None:
            idx = next((i for i, r in enumerate(c)
                        if r["signature"] == before), None)
            if idx is None:
                return []
            start = idx + 1
        return [dict(r) for r in c[start:start + limit]]

    def unavailable(self, _method):
        return False

    def push(self, addr, sigs, bt):
        for s in sigs:
            self.chain[addr].insert(
                0, {"signature": s, "blockTime": bt, "err": None})
            self.txs[s] = _tx(addr, MINT, bt)


def _cfg(path):
    c = Section(deepcopy(DEFAULTS))
    c._d["data_dir"] = str(path)
    c.tracker._d["max_event_age_s"] = 10 ** 9     # in-gap rows are old
    return c


@pytest.fixture
def world(tmp_path, monkeypatch):
    async def price():
        return 150.0
    monkeypatch.setattr(tracker_mod.S, "sol_price", price)
    now = time.time()
    rpc = _PagedRpc()
    rpc.chain[W] = [{"signature": "OLD", "blockTime": now - 900,
                     "err": None}]
    tr = Tracker(_cfg(tmp_path), rpc, audit=_Aud())
    tr.cursor_store = WalletCursorStore(
        os.path.join(str(tmp_path), "wallet-cursors.json"))
    got = []
    tr.listeners.append(lambda ev: got.append(ev.sig))
    tr.track(W, "manual", 0)
    tr.cursor[W] = "OLD"
    since = time.monotonic() + 0.001              # the socket dropped here
    rpc.push(W, S, now - 300)                     # in-gap rows above OLD
    gs = FeedGapStore(os.path.join(str(tmp_path), "feed-gaps.json"))
    gap = gs.open_gap("wallet-ws", "wallet feed", at=now - 60,
                      disconnected_mono=since)
    gs.close_transport(gap.id)
    app = SimpleNamespace(gapstore=gs, tracker=tr, audit=_Aud(),
                          _wallet_gap_watch={})
    # app.py _dispatch_gap_recovery, wallet-ws branch (wallet_catchup on)
    behind = tr.wallets_behind(float(since))
    if behind:
        tr.enqueue_gap_catchup(behind, gap.boundary)
    app._wallet_gap_watch[gap.id] = {"since_mono": float(since),
                                     "behind": len(behind),
                                     "wallets": tuple(behind)}
    tr.next_poll_slice([W], True)                 # the urgent slice
    return SimpleNamespace(now=now, rpc=rpc, tr=tr, gs=gs, gap=gap,
                           app=app, got=got, since=since)


async def _poll(tr, addr=W):
    """One poll exactly as Tracker.run stamps it."""
    try:
        evs = await tr.poll_wallet(addr)
    except tracker_mod.PollIncomplete:
        return None
    tr._wallet_polled_at[addr] = time.monotonic()
    return len(evs)


def _sweep(w):
    App._sweep_wallet_gap_watch(w.app, 21600.0)
    return w.gs.get(w.gap.id).state


def test_empty_head_page_is_not_recovery_until_the_cursor_commits(world):
    """Shape [D]: the provider answers an EMPTY page (not an error) for a
    wallet that has a cursor and 25 in-gap rows. The poll completes,
    nothing is pending — and the cursor is still OLD."""
    w = world
    chain = w.rpc.chain[W]
    w.rpc.chain[W] = []                           # one empty answer
    assert asyncio.run(_poll(w.tr)) == 0
    w.rpc.chain[W] = chain                        # history is back
    assert w.tr.cursor[W] == "OLD"
    assert w.tr.replay_pending((W,)) == {}
    # residual 1D (2026-09-22): the poll stamp is no longer progress —
    # W is behind until its cursor commits past the drop
    assert w.tr.wallets_behind(w.since) == [W]
    state = _sweep(w)
    assert state is GapState.RECOVERY_PENDING, (
        f"recovered with the cursor at OLD and {len(S)} rows undelivered")
    assert w.gap.id in w.app._wallet_gap_watch
    (row,) = [r for r in w.app.audit.rows
              if r.get("reason") == "replay-incomplete"]
    assert row["evidence"]["cursor_uncommitted"] == [W]
    # the ordinary polls deliver the span; only then is the gap recovered
    for _ in range(12):
        asyncio.run(_poll(w.tr))
        if _sweep(w) is GapState.RECOVERED:
            break
    assert w.gs.get(w.gap.id).state is GapState.RECOVERED
    assert w.tr.cursor[W] == "S25"
    assert sorted(w.got) == sorted(S)


def test_head_rewalk_reset_is_not_recovery(world):
    """Shape [B]: the walk found the cursor, the backlog drains, then
    more than a page of new rows lands above the head. Until re-attack
    V (2026-09-22) the A3 refresh handed the span back to the walker
    (backlog cleared, nothing pending, cursor still OLD) and this test
    pinned that the sweep still did not write RECOVERED. Now the
    refresh pages down to the old head and keeps the drained backlog,
    so the poll goes on fetching; the cursor is still OLD and the
    backlog is pending. Record X (2026-09-23): the walk reads its
    pages in ONE poll (so the first poll already fetches), and the
    cursor commits at the in-gap head S25 once every row under it is
    delivered — the gap is recovered THEN, with the N rows still
    draining under their own head (they are the next span's job);
    the cursor reaches N26 afterwards, every row once."""
    w = world
    assert asyncio.run(_poll(w.tr)) == 6          # walk to OLD + 6 fetched
    assert _sweep(w) is GapState.RECOVERY_PENDING
    assert asyncio.run(_poll(w.tr)) == 6          # backlog drains
    assert _sweep(w) is GapState.RECOVERY_PENDING
    fresh = [f"N{i}" for i in range(1, 27)]       # > one 25-row page
    w.rpc.push(W, fresh, w.now)
    assert asyncio.run(_poll(w.tr)) == 6          # paged refresh, drain on
    assert w.tr.cursor[W] == "OLD"
    assert w.tr.replay_pending((W,))[W]["backlog"] == 51 - 18
    assert w.tr._poll_gap_latest[W] == "N26"
    undelivered = [s for s in S + fresh if s not in w.got]
    assert len(undelivered) == 51 - 18
    assert _sweep(w) is GapState.RECOVERY_PENDING, (
        f"recovered with {len(undelivered)} rows undelivered and the cursor at OLD")
    for _ in range(20):
        asyncio.run(_poll(w.tr))
        if _sweep(w) is GapState.RECOVERED:
            break
    assert w.gs.get(w.gap.id).state is GapState.RECOVERED
    assert w.tr.cursor[W] == "S25"                # the in-gap head
    assert sorted(s for s in w.got if s in S) == sorted(S)
    for _ in range(20):
        asyncio.run(_poll(w.tr))
        if w.tr.cursor[W] == "N26":
            break
    assert w.tr.cursor[W] == "N26"
    assert sorted(w.got) == sorted(S + fresh)


def test_plain_catch_up_still_recovers_when_the_cursor_commits(world):
    """Shape [A], the honest path, must be unchanged: recovered on the
    poll that commits the cursor past the last in-gap row, not later."""
    w = world
    states = []
    for _ in range(12):
        asyncio.run(_poll(w.tr))
        states.append((_sweep(w), w.tr.cursor[W]))
        if states[-1][0] is not GapState.RECOVERY_PENDING:
            break
    assert states[-1] == (GapState.RECOVERED, "S25")
    assert all(s is GapState.RECOVERY_PENDING for s, _ in states[:-1])
    assert len(w.got) == 25
    row = w.gs.get(w.gap.id)
    assert row.boundary.get("cursor") == "committed"


def test_untracked_wallet_and_nothing_in_gap_wallet_do_not_block(world):
    """A wallet untracked after the drop owes nothing; a wallet with no
    in-gap rows commits its head on the first poll (cheap proof)."""
    w = world
    w.tr.track(W2, "manual", 0)
    w.tr.cursor[W2] = "OLD2"
    w.rpc.chain[W2] = [{"signature": "OLD2", "blockTime": w.now - 900,
                        "err": None}]
    info = w.app._wallet_gap_watch[w.gap.id]
    info["wallets"] = (W, W2)
    info["behind"] = 2
    assert asyncio.run(_poll(w.tr, W2)) == 0      # head == cursor: commits
    assert w.tr.cursor_uncommitted((W, W2), w.since) == [W]
    w.tr.untrack(W)                               # W leaves the roster
    assert w.tr.cursor_uncommitted((W, W2), w.since) == []
    assert _sweep(w) is GapState.RECOVERED


def test_wallet_polled_during_the_outage_is_still_watched(world):
    """Residual 1D (2026-09-22): a poll that ran DURING the outage and
    reached nothing (empty page, cursor still OLD, 25 rows owed) stamps
    the wallet polled AFTER the drop. wallets_behind() read that stamp
    as progress, so the reconnect dispatch watched nobody, queued no
    urgent catch-up, and the very first sweep wrote RECOVERED with the
    cursor at OLD. A wallet whose cursor has not committed since the
    drop is behind, whatever its poll stamp says."""
    w = world
    chain = w.rpc.chain[W]
    w.rpc.chain[W] = []                           # the outage-time poll
    assert asyncio.run(_poll(w.tr)) == 0
    w.rpc.chain[W] = chain
    assert w.tr._wallet_polled_at[W] > w.since    # polled after the drop
    assert w.tr.cursor[W] == "OLD"
    # reconnect: app.py _dispatch_gap_recovery, wallet-ws branch, again
    behind = w.tr.wallets_behind(w.since)
    assert behind == [W], "polled during the outage but the cursor never moved"
    assert w.tr.enqueue_gap_catchup(behind, w.gap.boundary) == 1
    w.app._wallet_gap_watch[w.gap.id] = {"since_mono": float(w.since),
                                         "behind": len(behind),
                                         "wallets": tuple(behind)}
    assert _sweep(w) is GapState.RECOVERY_PENDING, (
        f"recovered with the cursor at OLD and {len(S)} rows undelivered")
    (row,) = [r for r in w.app.audit.rows
              if r.get("reason") == "replay-incomplete"]
    assert row["evidence"]["cursor_uncommitted"] == [W]
    assert row["evidence"]["wallets_behind"] == 1
    for _ in range(12):
        asyncio.run(_poll(w.tr))
        if _sweep(w) is GapState.RECOVERED:
            break
    assert w.gs.get(w.gap.id).state is GapState.RECOVERED
    assert w.tr.cursor[W] == "S25"
    assert sorted(w.got) == sorted(S)


def test_wallet_that_falls_behind_after_dispatch_is_named_by_the_sweep(world):
    """The sweep's pending row names every wallet still behind the drop,
    not only the ones the dispatch saw: W2 was tracked before the drop
    and its outage-time poll never moved the cursor either."""
    w = world
    w.tr.track(W2, "manual", 0)
    w.tr._wallet_tracked_at[W2] = w.since - 1      # tracked before the drop
    w.tr.cursor[W2] = "OLD2"
    w.rpc.chain[W2] = []
    assert asyncio.run(_poll(w.tr, W2)) == 0       # empty page, no commit
    assert w.tr.cursor[W2] == "OLD2"
    assert _sweep(w) is GapState.RECOVERY_PENDING
    (row,) = [r for r in w.app.audit.rows
              if r.get("reason") == "replay-incomplete"]
    assert row["evidence"]["wallets_behind"] == 2
    assert row["evidence"]["cursor_uncommitted"] == sorted([W, W2])
