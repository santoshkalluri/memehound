"""Re-attack V (2026-09-22), E1.30 / E1.60 / E1.threshold: in a real
outage the in-gap rows are the rows the websocket lane did NOT deliver,
so the poll fetches them at ``max_tx_per_poll`` per poll. While it
drains, ``_refresh_gap_head`` read ONE 25-row head page looking for the
head the walk started from; once more than 24 rows had landed since, it
was not found, the drained backlog was cleared and the walk restarted
from a head that moves faster than one page per poll — never catching
up, never audited. The attacker's a4b/a4c shapes are the harness here:
in-gap rows never WS-delivered, ``after`` WS-delivered rows per poll."""
import asyncio
import os
import time
from types import SimpleNamespace

import memehound.tracker as tracker_mod
from memehound.app import App
from memehound.feedgap import FeedGapStore, GapState
from memehound.tracker import Tracker

W = "WalletAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **f):
        self.rows.append({"stage": stage, "action": action, **f})

    def close(self):
        pass


class Chain:
    """Newest-first signature list per wallet; transaction() always
    answers."""

    def __init__(self):
        self.sigs: dict[str, list[str]] = {W: []}
        self.n = 0
        self.page_calls = 0

    def add(self, k, addr=W):
        out = []
        for _ in range(k):
            self.n += 1
            sig = f"S{self.n}"
            self.sigs.setdefault(addr, []).insert(0, sig)
            out.append(sig)
        return out

    def unavailable(self, method):
        return False

    async def signatures_page(self, addr, limit=25, before=None):
        self.page_calls += 1
        rows = list(self.sigs.get(addr, ()))
        if before is not None:
            if before not in rows:
                return []
            rows = rows[rows.index(before) + 1:]
        return [{"signature": s, "blockTime": 1_700_000_000 + int(s[1:]),
                 "err": None} for s in rows[:limit]]

    async def transaction(self, sig):
        return {"sig": sig}


def _cfg(path, limit=6):
    return SimpleNamespace(data_dir=str(path), tracker=SimpleNamespace(
        max_tx_per_poll=limit, min_sol_amount=0.1, sensor_tx_per_day=0,
        sensor_wallet_tx_per_day=0, sensor_ladder=[], max_event_age_s=0,
        fallback_poll_s=180, poll_interval_s=15, poll_floor_s=3.0))


def _patch(monkeypatch):
    async def solp():
        return 100.0
    monkeypatch.setattr(tracker_mod.S, "sol_price", solp)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda tx, wallet, s: (
        [{"side": "BUY", "mint": "MINT", "token_amount": 1.0,
          "sol_amount": 1.0, "ts": time.time()}] if tx else []))
    real_sleep = asyncio.sleep

    async def fast_sleep(s):
        await real_sleep(0)
    monkeypatch.setattr(tracker_mod.asyncio, "sleep", fast_sleep)


class World:
    """Real Tracker + FeedGapStore + App._sweep_wallet_gap_watch. A drop
    stops the WS lane; the chain keeps adding rows; reconnect runs the
    wallet-ws dispatch (app.py) and the sweep runs after every poll."""

    def __init__(self, path, tag):
        self.ch = Chain()
        self.tr = Tracker(_cfg(path), self.ch, audit=Aud())
        self.em = []
        self.tr.listeners.append(lambda ev: self.em.append(ev.sig))
        self.app = SimpleNamespace(
            tracker=self.tr, audit=Aud(),
            gapstore=FeedGapStore(os.path.join(str(path), f"gaps-{tag}.json")),
            _wallet_gap_watch={})
        self.ws_up = True
        self.in_gap = []

    async def baseline(self):
        self.ch.add(1)
        self.tr.track(W, "manual", priority=10)
        await self.tr.poll_wallet(W)
        self.tr._wallet_polled_at[W] = time.monotonic()
        assert self.tr.cursor[W] == "S1"

    async def land(self, k):
        for s in self.ch.add(k):
            if self.ws_up:
                await self.tr.process_sig(W, s, origin="ws")
            else:
                self.in_gap.append(s)

    async def drop(self):
        self.ws_up = False
        await asyncio.sleep(0)
        self.since = time.monotonic() + 1e-6

    def reconnect(self):
        self.ws_up = True
        gap = self.app.gapstore.open_gap("wallet-ws", "wallet feed",
                                         disconnected_mono=self.since)
        self.app.gapstore.close_transport(gap.id)
        behind = self.tr.wallets_behind(self.since)
        self.tr.enqueue_gap_catchup(behind, gap.boundary)
        self.app._wallet_gap_watch[gap.id] = {
            "since_mono": float(self.since), "behind": len(behind),
            "wallets": tuple(behind), "dispatch_mono": time.monotonic()}
        return gap.id

    async def poll(self):
        try:
            await self.tr.poll_wallet(W)
            self.tr._wallet_polled_at[W] = time.monotonic()
        except tracker_mod.PollIncomplete:
            pass
        App._sweep_wallet_gap_watch(self.app, 6 * 3600)

    def state(self, gid):
        return self.app.gapstore.get(gid).state


async def _shape(path, in_gap, after, max_polls=40):
    w = World(path, f"{in_gap}-{after}")
    await w.baseline()
    await w.drop()
    await w.land(in_gap)
    gid = w.reconnect()
    polls = resets = 0
    was_ready = False
    while polls < max_polls:
        await w.land(after)
        await w.poll()
        polls += 1
        ready = W in w.tr._poll_gap_ready
        if was_ready and not ready and w.tr.cursor[W] == "S1":
            resets += 1
        was_ready = ready
        if w.state(gid) is not GapState.RECOVERY_PENDING:
            break
    unemitted = [s for s in w.in_gap if w.em.count(s) == 0]
    twice = [s for s in w.in_gap if w.em.count(s) > 1]
    return SimpleNamespace(state=w.state(gid), polls=polls, resets=resets,
                           unemitted=unemitted, twice=twice, world=w)


def test_busy_wallet_recovers_from_a_real_outage_at_every_shape(
        tmp_path, monkeypatch):
    """The attacker's failing shapes (in-gap rows never WS-delivered,
    more than 24 new rows landing between the start of the walk and the
    end of the drain): every one must reach RECOVERED with every in-gap
    row emitted exactly once and no silent walk reset."""
    _patch(monkeypatch)
    bad = {}
    for in_gap, after in ((10, 16), (30, 16), (60, 10), (60, 12),
                          (60, 16), (60, 30), (30, 24)):
        r = asyncio.run(_shape(tmp_path, in_gap, after))
        if (r.state is not GapState.RECOVERED or r.unemitted or r.twice
                or r.resets):
            bad[(in_gap, after)] = (r.state.value, r.polls, r.resets,
                                    len(r.unemitted), len(r.twice))
    assert not bad, bad


def test_quiet_shapes_still_recover_in_the_same_number_of_polls(
        tmp_path, monkeypatch):
    _patch(monkeypatch)
    for in_gap, after in ((7, 7), (30, 0), (30, 10)):
        r = asyncio.run(_shape(tmp_path, in_gap, after))
        assert r.state is GapState.RECOVERED, (in_gap, after, r.state)
        assert not r.unemitted and not r.twice and not r.resets
        assert r.polls <= (in_gap + 5) // 6 + 1, (in_gap, after, r.polls)


def test_head_refresh_prepends_new_rows_and_keeps_the_drained_backlog(
        tmp_path, monkeypatch):
    """Direct look at the mechanism: after the walk is ready with a
    partly drained backlog, 40 rows land above the old head (more than
    one page). The refresh must page down to the old head, PREPEND the
    40 rows (newest first) ahead of the old rows, stamp the new head,
    and leave the backlog's old rows where they were."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "mech")
        await w.baseline()
        await w.drop()
        await w.land(20)                          # S2..S21 never WS-delivered
        w.reconnect()
        await w.tr.poll_wallet(W)                 # walk to S1, fetch 6
        assert W in w.tr._poll_gap_ready
        old = list(w.tr._poll_gap_rows[W])
        assert len(old) == 14 and w.tr._poll_gap_latest[W] == "S21"
        w.ws_up = False
        new = w.ch.add(40)                        # S22..S61, not delivered
        calls = w.ch.page_calls
        assert await w.tr._refresh_gap_head(W, w.tr._wallet_generation[W],
                                            w.tr._poll_gap_rows[W]) is True
        assert w.ch.page_calls - calls == 2       # one head page + one below
        assert w.tr._poll_gap_latest[W] == "S61"
        assert W in w.tr._poll_gap_ready
        assert list(w.tr._poll_gap_rows[W]) == list(reversed(new)) + old
        reset = [r for r in w.tr.audit.rows
                 if r.get("reason", "").startswith("poll-gap-head")]
        assert reset == []
    asyncio.run(drive())


def test_head_vanished_from_history_walks_to_the_cursor_inline(
        tmp_path, monkeypatch):
    """The old head is nowhere in this provider's history: the paging
    reaches the CURSOR instead. That is a complete walk — the backlog is
    rebuilt from what was read (in order, the cursor row itself never
    included), the wallet stays ready, one audit row says so, and every
    row above the cursor is emitted exactly once."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "vanish")
        await w.baseline()
        await w.drop()
        await w.land(20)
        w.reconnect()
        await w.tr.poll_wallet(W)                 # ready, backlog 14
        head = w.tr._poll_gap_latest[W]
        w.ch.sigs[W].remove(head)                 # the head is gone
        new = w.ch.add(30)
        assert await w.tr._refresh_gap_head(W, w.tr._wallet_generation[W],
                                            w.tr._poll_gap_rows[W]) is True
        assert W in w.tr._poll_gap_ready
        assert w.tr._poll_gap_latest[W] == "S51"
        expect = [s for s in w.in_gap if s != head]
        assert list(w.tr._poll_gap_rows[W]) == (
            list(reversed(new)) + list(reversed(expect)))
        (row,) = [r for r in w.tr.audit.rows
                  if r.get("reason") == "poll-gap-head-rewalk"]
        assert row["wallet"] == W and row["evidence"]["cursor_found"] is True
        assert row["evidence"]["fresh"] == 49
        assert w.tr.cursor[W] == "S1"
        for _ in range(20):
            await w.tr.poll_wallet(W)
            if w.tr.cursor[W] != "S1":
                break
        assert w.tr.cursor[W] == "S51"
        assert sorted(w.em, key=lambda s: int(s[1:])) == expect + new
    asyncio.run(drive())


def test_head_beyond_the_page_bound_is_handed_to_the_walker_with_a_row(
        tmp_path, monkeypatch):
    """More than POLL_GAP_HEAD_PAGES pages landed above the old head in
    one poll interval. The refresh must not pretend, and must not
    restart from the moving head: the rows it read are kept in front,
    the walk resumes BELOW the last page it read (a fixed point), one
    audit row says so, the cursor does not commit, and the walker's
    next page reaches the cursor with the backlog in order."""
    _patch(monkeypatch)

    async def drive():
        w = World(tmp_path, "bound")
        await w.baseline()
        await w.drop()
        await w.land(20)
        w.reconnect()
        await w.tr.poll_wallet(W)                 # ready, backlog 14
        pages = tracker_mod.POLL_GAP_HEAD_PAGES * tracker_mod.POLL_SIGNATURE_PAGE
        w.ch.add(pages + 1)                       # S22..S1022, WS down
        assert await w.tr._refresh_gap_head(W, w.tr._wallet_generation[W],
                                            w.tr._poll_gap_rows[W]) is False
        assert W not in w.tr._poll_gap_ready
        assert w.tr._poll_gap_before.get(W) == "S23"   # 1000 read: S1022..S23
        assert w.tr._poll_gap_latest[W] == f"S{pages + 22}"
        assert len(w.tr._poll_gap_rows[W]) == pages
        (row,) = [r for r in w.tr.audit.rows
                  if r.get("reason") == "poll-gap-head-rewalk"]
        assert row["evidence"]["cursor_found"] is False
        assert row["evidence"]["continue_below"] == "S23"
        assert w.tr.cursor[W] == "S1"
        await w.tr.poll_wallet(W)                 # the walker's next page
        assert W in w.tr._poll_gap_ready          # cursor found below S23
        order = list(w.tr._poll_gap_rows[W])
        # newest-first, no row twice, the rows already fetched popped
        assert order == sorted(set(order), key=lambda s: -int(s[1:]))
        assert order[:2] == [f"S{pages + 22}", f"S{pages + 21}"]
        assert not any(s in order for s in w.em)
        assert len(order) == pages + 21 - len(w.em)
        assert w.tr.cursor[W] == "S1"
    asyncio.run(drive())
