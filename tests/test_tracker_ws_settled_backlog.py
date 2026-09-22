"""Verbatim contract attack (2026-09-21, record T, promise #39) → build
record U: after a websocket gap a wallet whose WS lane delivers more than
``max_tx_per_poll`` new signatures per poll never re-committed its cursor,
because rows the WS lane had already settled kept occupying the fetch
slots (only the selected six were popped from the backlog) and, past a
page, ``_refresh_gap_head`` restarted the walk. No wallet-ws gap could
reach RECOVERED while one busy wallet was tracked (live: 0 of 29). The
attacker's a9 script is the harness here; red before the fix."""
import asyncio
import time
from copy import deepcopy

import memehound.tracker as tracker_mod
from memehound.config import DEFAULTS, Section
from memehound.tracker import Tracker

WALLET = "WalletAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
MINT = "MintBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **f):
        self.rows.append({"stage": stage, "action": action, **f})


def _cfg(path):
    cfg = Section(deepcopy(DEFAULTS))
    cfg._d["data_dir"] = str(path)
    cfg.tracker._d["max_event_age_s"] = 0
    cfg.tracker._d["sensor_tx_per_day"] = 0
    cfg.tracker._d["sensor_wallet_tx_per_day"] = 0
    cfg.tracker._d["sensor_ladder"] = []
    cfg.tracker._d["max_tx_per_poll"] = 6
    return cfg


def _tx(wallet, mint, bt, sol=1.0, qty=1000.0):
    return {"blockTime": bt,
            "meta": {"err": None, "fee": 5000,
                     "preBalances": [int(2e9)],
                     "postBalances": [int(2e9 - sol * 1e9)],
                     "preTokenBalances": [],
                     "postTokenBalances": [{"owner": wallet, "mint": mint,
                                            "uiTokenAmount": {"uiAmount": qty}}]},
            "transaction": {"message": {"accountKeys": [{"pubkey": wallet}]}}}


class Chain:
    """Newest-first signature pages; every tx fetch answers."""

    def __init__(self):
        self.sigs = []          # newest first
        self.n = 0
        self.tx_calls = 0

    def add(self, k):
        out = []
        for _ in range(k):
            self.n += 1
            sig = f"S{self.n}"
            self.sigs.insert(0, sig)
            out.append(sig)
        return out

    def unavailable(self, method):
        return False

    async def signatures_page(self, addr, limit=25, before=None):
        i = 0
        if before is not None:
            if before not in self.sigs:
                return []
            i = self.sigs.index(before) + 1
        return [{"signature": s, "blockTime": 1_700_000_000 + int(s[1:]),
                 "err": None} for s in self.sigs[i:i + limit]]

    async def signatures(self, addr, limit=25, before=None):
        return await self.signatures_page(addr, limit, before)

    async def transaction(self, sig):
        self.tx_calls += 1
        return _tx(WALLET, MINT, 1_700_000_000 + int(sig[1:]))


def _patch(monkeypatch):
    async def fake():
        return 150.0
    monkeypatch.setattr(tracker_mod.S, "sol_price", fake)
    real_sleep = asyncio.sleep

    async def fast_sleep(s):
        await real_sleep(0)
    monkeypatch.setattr(tracker_mod.asyncio, "sleep", fast_sleep)


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop(
    ).run_until_complete(coro)


async def _busy(cfg, rate, polls=10):
    """Baseline at S1, then ``rate`` new transactions per poll, every one
    delivered live by the WS lane before the poll runs. Returns (polls
    until the cursor committed again or None, events emitted, chain)."""
    ch = Chain()
    ch.add(1)
    tr = Tracker(cfg, ch, audit=Aud())
    emitted = []
    tr.listeners.append(lambda ev: emitted.append(ev.sig))
    tr.track(WALLET, "manual", priority=10)
    await tr.poll_wallet(WALLET)
    assert tr.cursor[WALLET] == "S1"
    since = time.monotonic() + 1e-6
    for k in range(polls):
        for s in ch.add(rate):
            await tr.process_sig(WALLET, s, origin="ws")
        await tr.poll_wallet(WALLET)
        if tr._cursor_committed_at.get(WALLET, -1) >= since:
            return k + 1, emitted, tr, ch
    return None, emitted, tr, ch


def test_p39_busy_wallet_recommits_its_cursor_within_three_polls(
        tmp_path, monkeypatch):
    """#39: 7 / 10 / 30 / 60 new signatures per poll, all WS-settled —
    the backlog must drain and the cursor commit in 1-3 polls (it never
    did for anything above max_tx_per_poll = 6)."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    got = {}
    for rate in (7, 10, 30, 60):
        n, emitted, tr, ch = _run(_busy(cfg, rate))
        got[rate] = n
        # nothing lost, nothing twice: every WS delivery emitted once
        assert sorted(emitted, key=lambda s: int(s[1:])) == sorted(
            set(emitted), key=lambda s: int(s[1:]))
        assert len(emitted) == len(set(emitted))
    assert all(n is not None and n <= 3 for n in got.values()), got


def test_p39_rates_at_or_under_the_fetch_cap_still_commit_on_poll_one(
        tmp_path, monkeypatch):
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    for rate in (3, 6):
        n, _emitted, _tr, _ch = _run(_busy(cfg, rate))
        assert n == 1, (rate, n)


def test_p39_settled_drain_never_pops_an_in_flight_or_owed_row(
        tmp_path, monkeypatch):
    """The drain settles only what the WS lane finished: a claim still in
    flight stays in the backlog (round-1 finding 1), and an owed retry
    keeps the cursor from committing (round-3 A3) — the new drain must
    not weaken either guard."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    ch = Chain()
    ch.add(1)
    tr = Tracker(cfg, ch, audit=Aud())
    tr.track(WALLET, "manual", priority=10)
    _run(tr.poll_wallet(WALLET))
    assert tr.cursor[WALLET] == "S1"
    new = ch.add(8)

    async def drive():
        # seven settled by the WS lane, one claimed but still in flight
        for s in new[:-1]:
            await tr.process_sig(WALLET, s, origin="ws")
        stuck = new[-1]
        tr.seen[(WALLET, stuck)] = None
        tr._fetch_in_flight.add((WALLET, stuck))
        await tr.poll_wallet(WALLET)
        assert tr.cursor[WALLET] == "S1"          # in-flight row holds it
        assert stuck in tr._poll_gap_rows[WALLET]
        # the flight ends in a miss: owed on the retry lane, still no commit
        tr._fetch_in_flight.discard((WALLET, stuck))
        tr.seen.pop((WALLET, stuck), None)
        tr._retry_fetch(WALLET, stuck)
        await tr.poll_wallet(WALLET)
        assert tr.cursor[WALLET] == "S1" or not tr._retries_owed(WALLET)
        # the retry succeeds on a later poll: commit lands past S9
        for _ in range(3):
            await tr.poll_wallet(WALLET)
        assert tr.cursor[WALLET] == "S9"
    _run(drive())
