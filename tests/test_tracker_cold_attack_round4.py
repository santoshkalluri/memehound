"""Cold attack round 3 → build round 4 (2026-09-21, record J, items
A3.2 / A3.3 / B3.1 / B3.2 / B3.3): the owner's C1-A clause "no wallet
event emitted twice, any irrecoverable release is audited, no livelock"
and C1-B "no wallet graded on a history with a hole", driven against the
REAL Tracker / WalletCursorStore / WalletCache / Trader with a fake
chain. Each test is the attacker's script turned into a guard; each was
red before its fix (red lines in research/audit-2026-09-21/K-build-round-4.md)."""
import asyncio
import json
import os
import time
from copy import deepcopy

import memehound.tracker as tracker_mod
from memehound import wallet_cursor_store as wcs_mod
from memehound.config import DEFAULTS, Section
from memehound.models import WalletEvent
from memehound.tracker import Tracker, wallet_history
from memehound.wallet_cursor_store import WalletCursorStore
from memehound.walletcache import WalletCache

WALLET = "WalletAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
MINT = "MintBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
DAY = 86400


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **f):
        self.rows.append({"stage": stage, "action": action, **f})

    def find(self, **kw):
        return [r for r in self.rows
                if all(r.get(k) == v for k, v in kw.items())]


def _cfg(path):
    cfg = Section(deepcopy(DEFAULTS))
    cfg._d["data_dir"] = str(path)
    cfg.tracker._d["max_event_age_s"] = 0
    cfg.tracker._d["sensor_tx_per_day"] = 0
    cfg.tracker._d["sensor_wallet_tx_per_day"] = 0
    cfg.tracker._d["sensor_ladder"] = []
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
    """Fake RPC: newest-first signature pages, per-sig transactions.
    ``null_bt`` names rows whose blockTime the node reports as null."""

    def __init__(self, wallet=WALLET, mint=MINT):
        self.wallet, self.mint = wallet, mint
        self.rows = []            # oldest..newest (sig, bt)
        self.missing = set()
        self.null_bt = set()
        self.calls = {"pages": 0, "tx": 0}
        self.tx_calls = []

    def add(self, sig, bt):
        self.rows.append((sig, bt))

    def unavailable(self, method):
        return False

    def _bt(self, sig):
        return next((bt for s, bt in self.rows if s == sig), None)

    async def signatures_page(self, addr, limit=20, before=None):
        self.calls["pages"] += 1
        newest = list(reversed(self.rows))
        if before:
            idx = next((i for i, (s, _) in enumerate(newest) if s == before),
                       None)
            newest = newest[idx + 1:] if idx is not None else []
        return [{"signature": s,
                 "blockTime": (None if s in self.null_bt else bt),
                 "err": None}
                for s, bt in newest[:limit]]

    async def signatures(self, addr, limit=20, before=None):
        return await self.signatures_page(addr, limit, before) or []

    async def transaction(self, sig):
        self.calls["tx"] += 1
        self.tx_calls.append(sig)
        if sig in self.missing:
            return None
        bt = self._bt(sig)
        return None if bt is None else _tx(self.wallet, self.mint, bt)

    async def transactions(self, sigs, chunk_size=20):
        return [await self.transaction(s) for s in sigs]


class HeliusChain(Chain):
    """The fast path: full transactions newest-first."""

    def __init__(self, *a, empty_dict=False, **k):
        super().__init__(*a, **k)
        self.empty_dict = empty_dict

    async def transactions_for_address(self, addr, limit=100,
                                       pagination_token=None):
        if self.empty_dict:
            return [], None          # what Rpc hands back for a `{}` reply
        items = []
        for s, bt in reversed(self.rows):
            tx = _tx(self.wallet, self.mint, bt)
            tx["transaction"]["signatures"] = [s]
            if s in self.null_bt:
                tx["blockTime"] = None
            items.append(tx)
        return items, None


def _patch(monkeypatch):
    async def fake():
        return 150.0
    monkeypatch.setattr(tracker_mod.S, "sol_price", fake)
    real_sleep = asyncio.sleep

    async def fast_sleep(s):
        await real_sleep(0)
    monkeypatch.setattr(tracker_mod.asyncio, "sleep", fast_sleep)


def _boot(cfg, chain, store_path):
    aud = Aud()
    tr = Tracker(cfg, chain, audit=aud)
    tr.cursor_store = WalletCursorStore(store_path)
    tr.seen_checkpoint_min_s = 0.0
    tr.track(WALLET, "manual", priority=0)
    seen = []
    tr.listeners.append(lambda ev: seen.append(ev.sig))
    return tr, seen, aud


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


# ---------------------------------------------------------------- A3.2

def test_a3_2_restart_after_frozen_checkpoints_baselines_and_audits(
        tmp_path, monkeypatch):
    """Fault: the store cannot checkpoint (ENOSPC on the atomic replace)
    while the WS lane emits ten swaps; the process dies; a fresh Tracker
    restores from the same file. The old cursor and old window replayed
    all ten — a second copy-trade each. Now the frozen mark makes the
    wallet baseline, audited once."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    path = str(tmp_path / "wallet-cursors.json")
    chain = Chain()
    now = time.time()
    chain.add("s0", now - 100)
    tr, seen, aud = _boot(cfg, chain, path)
    _run(tr.poll_wallet(WALLET))
    tr.cursor_store.flush(force=True)
    assert tr.cursor[WALLET] == "s0"

    real_replace = wcs_mod.os.replace

    def enospc(src, dst, *a, **k):
        if dst == path:
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *a, **k)
    monkeypatch.setattr(wcs_mod.os, "replace", enospc)
    for i in range(1, 11):
        chain.add(f"s{i}", now - 100 + i)
        _run(tr.process_sig(WALLET, f"s{i}", origin="ws"))
    assert seen == [f"s{i}" for i in range(1, 11)]
    assert tr.cursor_store.failed_flushes >= 1
    monkeypatch.setattr(wcs_mod.os, "replace", real_replace)

    tr2, seen2, aud2 = _boot(cfg, chain, path)
    for _ in range(6):
        _run(tr2.poll_wallet(WALLET))
    dup = [s for s in seen2 if s in seen]
    assert not dup, f"re-emitted after a frozen-checkpoint restart: {dup}"
    rows = aud2.find(stage="ingest", action="cursor-store",
                     reason="stale-window")
    assert len(rows) == 1, aud2.rows
    assert rows[0]["decision"] == "baseline"
    assert rows[0]["evidence"]["wallets"] == 1
    assert rows[0]["evidence"]["sample"] == [WALLET]
    # the wallet is polling again from the head; the marks are gone
    assert tr2.cursor[WALLET] == "s10"
    assert not os.path.exists(path + ".frozen")
    assert not os.path.exists(tr2.cursor_store._stamp_path())


def test_a3_2_store_marks_name_only_the_frozen_wallets(tmp_path):
    """The store alone: two wallets on disk, one of them moves while the
    disk is full. Only that one is dropped at the next load; the other's
    cursor is still restored. A successful checkpoint clears the marks."""
    path = str(tmp_path / "wallet-cursors.json")
    st = WalletCursorStore(path, flush_every_s=0.0, flush_every_n=1)
    st.note("W1", "a1")
    st.note("W2", "b1")
    assert st.failed_flushes == 0
    real_replace = os.replace

    def enospc(src, dst, *a, **k):
        if dst == path:
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *a, **k)
    wcs_mod.os.replace = enospc
    try:
        st.note_seen("W1", "a2")
        st.note("W1", "a3")
    finally:
        wcs_mod.os.replace = real_replace
    assert st.failed_flushes == 2
    mark = json.load(open(path + ".frozen"))
    assert mark["wallets"] == ["W1"]
    assert json.load(open(st._stamp_path()))["wallets"] == ["W1"]

    st2 = WalletCursorStore(path, flush_every_s=0.0, flush_every_n=1)
    assert st2.restore("W1") is None
    assert st2.restore("W2")["sig"] == "b1"
    assert st2.stale_windows and st2.stale_windows[0]["wallets"] == ["W1"]
    assert not os.path.exists(path + ".frozen")
    assert not os.path.exists(st2._stamp_path())
    st3 = WalletCursorStore(path)
    assert st3.stale_windows == []
    assert st3.restore("W2")["sig"] == "b1"


def test_a3_2_unreadable_sidecar_means_every_row_is_suspect(tmp_path):
    """The full-disk shape: the sidecar's inode was created but its
    bytes never landed. Nothing says which rows are stale, so all of
    them baseline — audited as all_rows."""
    path = str(tmp_path / "wallet-cursors.json")
    st = WalletCursorStore(path, flush_every_s=0.0, flush_every_n=1)
    st.note("W1", "a1")
    st.note("W2", "b1")
    open(path + ".frozen", "w").close()
    st2 = WalletCursorStore(path)
    assert st2.restore("W1") is None and st2.restore("W2") is None
    assert st2.stale_windows[0]["all_rows"] is True
    assert sorted(st2.stale_windows[0]["wallets"]) == ["W1", "W2"]


def test_a3_2_trader_books_a_chain_signature_once(cfg):
    """The belt under the seen window: the same (wallet, sig, mint, side)
    delivered twice — in one process, then again after a state save and
    reload — is evaluated once; the repeat is a typed skip row."""
    from memehound.trader import Trader

    class Tok:
        pass

    async def resolve(_mint):
        return None                      # nothing opens; bookkeeping runs

    aud = Aud()
    t = Trader(cfg, cfg.data_dir, resolve_token=resolve, audit=aud)
    ev = WalletEvent(wallet="W", side="BUY", mint="M", token_amount=1.0,
                     sol_amount=1.0, sig="SIG1", ts=time.time())
    _run(t.on_wallet_event(ev, 150.0))
    _run(t.on_wallet_event(ev, 150.0))
    evaluated = [r for r in aud.find(stage="wallet", action="event")
                 if r.get("decision") in ("evaluate", "observe-only")]
    skipped = aud.find(stage="wallet", action="event",
                       reason="duplicate-signature")
    assert len(evaluated) == 1 and len(skipped) == 1
    t._save_state()
    t2 = Trader(cfg, cfg.data_dir, resolve_token=resolve, audit=aud)
    _run(t2.on_wallet_event(ev, 150.0))
    assert len(aud.find(stage="wallet", action="event",
                        reason="duplicate-signature")) == 2
    # a different leg of the same transaction is its own event
    other = WalletEvent(wallet="W", side="SELL", mint="M2", token_amount=1.0,
                        sol_amount=1.0, sig="SIG1", ts=time.time())
    _run(t2.on_wallet_event(other, 150.0))
    assert len([r for r in aud.find(stage="wallet", action="event")
                if r.get("decision") in ("evaluate", "observe-only")]) == 2


def test_a3_2_trader_unbooks_an_event_whose_evaluation_raised(cfg):
    """A2 (round 2) re-delivers a swap whose listener raised; the belt
    must not turn that retry into a 'duplicate'."""
    from memehound.trader import Trader

    calls = {"n": 0}

    async def resolve(_mint):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("price lookup died")
        return None

    aud = Aud()
    t = Trader(cfg, cfg.data_dir, resolve_token=resolve, audit=aud)
    ev = WalletEvent(wallet="W", side="BUY", mint="M", token_amount=1.0,
                     sol_amount=1.0, sig="SIG1", ts=time.time())
    try:
        _run(t.on_wallet_event(ev, 150.0))
    except RuntimeError:
        pass
    assert not t._booked_events
    _run(t.on_wallet_event(ev, 150.0))
    assert not aud.find(reason="duplicate-signature")
    assert list(t._booked_events) == ["W|SIG1|M|BUY"]


# ---------------------------------------------------------------- A3.3

def test_a3_3_empty_page_below_the_cursor_is_a_strike_then_an_audited_resync(
        tmp_path, monkeypatch):
    """Fault: the wallet's cursor is a signature this provider's history
    does not hold. The exact walker paged down until the chain ran out
    and then froze on that empty page forever: no strike, no audit, the
    head never re-read, a later swap (WS frame lost) never emitted."""
    _patch(monkeypatch)
    chain = Chain()
    now = time.time()
    for i in range(1, 31):
        chain.add(f"s{i}", now - 3000 + i)
    aud = Aud()
    tr = Tracker(_cfg(tmp_path), chain, audit=aud)
    tr.track(WALLET, "manual", priority=0)
    seen = []
    tr.listeners.append(lambda ev: seen.append(ev.sig))
    tr.cursor[WALLET] = "GHOST_SIG_NOT_IN_HISTORY"
    for i in range(12):
        _run(tr.poll_wallet(WALLET))
        if i == 10:
            chain.add("s31", now)
    strikes = aud.find(stage="ingest", action="miss",
                       reason="poll-gap-cursor-not-found", decision="defer")
    resync = aud.find(stage="ingest", action="miss",
                      reason="poll-gap-cursor-not-found",
                      decision="irrecoverable")
    assert len(strikes) == tracker_mod.POLL_GAP_RESYNC_AFTER - 1
    assert len(resync) == 1
    assert resync[0]["evidence"]["boundary"] == "GHOST_SIG_NOT_IN_HISTORY"
    assert resync[0]["evidence"]["rebaselined_to"] == "s30"
    assert seen == ["s31"], "the swap above the resync head was not emitted"
    assert tr.cursor[WALLET] == "s31"
    assert WALLET not in tr._poll_gap_before


def test_a3_3_an_empty_first_page_is_still_nothing_to_do(tmp_path,
                                                          monkeypatch):
    """No strike for a wallet whose history is simply empty (before=None):
    that is the legacy 'nothing this poll'."""
    _patch(monkeypatch)
    chain = Chain()
    aud = Aud()
    tr = Tracker(_cfg(tmp_path), chain, audit=aud)
    tr.track(WALLET, "manual", priority=0)
    tr.cursor[WALLET] = "s0"
    for _ in range(5):
        _run(tr.poll_wallet(WALLET))
    assert not aud.rows
    assert tr._poll_gap_too_large.get(WALLET) is None


# ---------------------------------------------------------------- B3.1

def _history(rpc, cache, **kw):
    kw.setdefault("max_swaps", 50)
    kw.setdefault("max_tx", 50)
    kw.setdefault("max_age_s", 3 * DAY)
    return _run(wallet_history(rpc, WALLET, cache=cache, **kw))


def test_b3_1_null_blocktime_row_is_a_hole_not_the_horizon(tmp_path,
                                                            monkeypatch):
    """Fault: six swaps two hours old, the third-newest row's blockTime
    reported null. `float(None or 0)` read as year 1970 = horizon
    reached: the walk stopped after two rows and the cache marked the
    window complete; every later grade was served the two."""
    _patch(monkeypatch)
    now = time.time()
    for label, cls in (("classic", Chain), ("helius", HeliusChain)):
        cache = WalletCache(str(tmp_path / f"{label}.db"))
        chain = cls()
        for i in range(1, 7):
            chain.add(f"s{i}", now - 1000 * (7 - i))
        chain.null_bt = {"s4"}
        out1 = _history(chain, cache)
        cur = cache.cursor(WALLET)
        assert cur is not None
        assert cur[2] > now - 3 * DAY + 5, (
            f"[{label}] a null blockTime row marked the window complete")
        assert cur[1] > 0, f"[{label}] cursor stamped at time 0"
        assert len(out1) == 5, f"[{label}] {len(out1)} events"
        chain2 = cls()
        chain2.rows = list(chain.rows)
        chain2.null_bt = {"s4"}
        out2 = _history(chain2, cache)
        assert cache.hits == 0, f"[{label}] served the hole from cache"
        assert len(out2) == 5


def test_b3_1_warm_path_refuses_a_null_blocktime_row(tmp_path, monkeypatch):
    """The top-up sees a fresh row above the cursor with a null time:
    the cold walk decides; the cursor is never stamped at time 0."""
    _patch(monkeypatch)
    now = time.time()
    cache = WalletCache(str(tmp_path / "w.db"))
    chain = Chain()
    chain.add("s1", now - 3000)
    chain.add("s2", now - 2000)
    _history(chain, cache)
    assert cache.cursor(WALLET)[0] == "s2"
    chain.add("s3", now - 1000)
    chain.null_bt = {"s3"}
    out = _history(chain, cache)
    assert cache.hits == 0
    assert cache.cursor(WALLET)[1] > 0
    assert [e.sig for e in out] == ["s2", "s1"]


# ---------------------------------------------------------------- B3.2

def test_b3_2_empty_history_cursor_does_not_bypass_the_one_page_guard(
        tmp_path, monkeypatch):
    """Fault: a proven-empty walk (or Helius answering `{}`) stored the
    cursor ('', 0, 0). 120 trades later the top-up took the newest 50,
    kept floor 0 and served the newest 50 as the whole history forever."""
    _patch(monkeypatch)
    now = time.time()
    for label, first in (("proven-empty", Chain()),
                         ("helius-empty-dict", HeliusChain(empty_dict=True))):
        cache = WalletCache(str(tmp_path / f"{label}.db"))
        out0 = _history(first, cache, max_swaps=500, max_tx=500,
                        max_age_s=30 * DAY)
        assert out0 == []
        assert cache.cursor(WALLET) == ("", 0.0, 0.0), label
        chain = Chain()
        for i in range(1, 121):
            chain.add(f"s{i:03d}", now - 3600 * (130 - i))
        out1 = _history(chain, cache, max_swaps=500, max_tx=500,
                        max_age_s=30 * DAY)
        assert len(out1) == 120, f"[{label}] {len(out1)} of 120 served"
        chain2 = Chain()
        chain2.rows = list(chain.rows)
        out2 = _history(chain2, cache, max_swaps=500, max_tx=500,
                        max_age_s=30 * DAY)
        assert len(out2) == 120 and chain2.tx_calls == []
        assert cache.cursor(WALLET)[2] == 0.0


def test_b3_2_fast_path_empty_first_page_is_not_a_proven_bottom(
        tmp_path, monkeypatch):
    """Helius `{}` -> ([], None) on the first page: the classic walk must
    decide. Here it finds two swaps the fast path never showed."""
    _patch(monkeypatch)
    now = time.time()
    cache = WalletCache(str(tmp_path / "w.db"))
    chain = HeliusChain(empty_dict=True)
    chain.add("s1", now - 3000)
    chain.add("s2", now - 2000)
    out = _history(chain, cache)
    assert [e.sig for e in out] == ["s2", "s1"]
    assert cache.cursor(WALLET)[0] == "s2"


def test_b3_2_dormant_wallet_with_a_short_page_is_still_served_warm(
        tmp_path, monkeypatch):
    """The guard fires on a FULL page only: a few rows above an empty
    cursor are a cheap top-up, as before."""
    _patch(monkeypatch)
    now = time.time()
    cache = WalletCache(str(tmp_path / "w.db"))
    _history(Chain(), cache)
    chain = Chain()
    chain.add("s1", now - 3000)
    out = _history(chain, cache)
    assert [e.sig for e in out] == ["s1"] and cache.hits == 1


# ---------------------------------------------------------------- B3.3

def test_b3_3_capped_walk_above_the_old_head_keeps_its_own_floor(
        tmp_path, monkeypatch):
    """Fault: grade 1 walked 40 swaps to the bottom (floor 0); the bot
    traded 120 more; grade 2 (scout depth) was capped at 30 fetches well
    above the old head, yet set_cursor merged floor = min(new, old) = 0.
    Grade 3 (30-day window) was served 60 of 160 from cache, no RPC."""
    _patch(monkeypatch)
    now = time.time()
    cache = WalletCache(str(tmp_path / "w.db"))
    rows = [(f"s{i:03d}", now - 10 * DAY + 3600 * i) for i in range(1, 41)]
    c1 = Chain()
    c1.rows = list(rows)
    out1 = _history(c1, cache, max_swaps=500, max_tx=500, max_age_s=30 * DAY)
    assert len(out1) == 40 and cache.cursor(WALLET)[2] == 0.0
    rows2 = rows + [(f"s{i:03d}", now - 3 * DAY + 600 * (i - 40))
                    for i in range(41, 161)]
    c2 = Chain()
    c2.rows = list(rows2)
    out2 = _history(c2, cache, max_swaps=20, max_tx=30, max_age_s=30 * DAY)
    cur2 = cache.cursor(WALLET)
    assert len(out2) == 20
    assert cur2[0] == "s160"
    assert cur2[2] > 0.0, "capped walk inherited the old deep floor over a hole"
    c3 = Chain()
    c3.rows = list(rows2)
    out3 = _history(c3, cache, max_swaps=500, max_tx=500, max_age_s=30 * DAY)
    assert len(out3) == 160, f"{len(out3)} of 160 served"
    assert cache.cursor(WALLET)[2] == 0.0


def test_b3_3_horizon_reached_above_the_old_head_is_not_contiguous_either(
        tmp_path, monkeypatch):
    """The same merge through the other stop: a 3-day walk that reaches
    its horizon above a head walked 10 days ago leaves (old head, horizon)
    unfetched; the floor must not claim it."""
    _patch(monkeypatch)
    now = time.time()
    cache = WalletCache(str(tmp_path / "w.db"))
    rows = [(f"o{i}", now - 10 * DAY + 3600 * i) for i in range(1, 6)]
    c1 = Chain()
    c1.rows = list(rows)
    _history(c1, cache, max_swaps=500, max_tx=500, max_age_s=30 * DAY)
    assert cache.cursor(WALLET)[2] == 0.0
    # more than a page of new rows: the cold walk runs (the warm top-up
    # would have fetched a short span contiguously and rightly kept 0)
    rows2 = rows + [(f"m{i:02d}", now - 6 * DAY + 60 * i) for i in range(1, 61)]
    rows2 += [(f"n{i}", now - 1 * DAY + 3600 * i) for i in range(1, 6)]
    c2 = Chain()
    c2.rows = list(rows2)
    _history(c2, cache, max_swaps=500, max_tx=500, max_age_s=3 * DAY)
    assert cache.cursor(WALLET)[2] > now - 6 * DAY, "floor claims the m-rows"
    c3 = Chain()
    c3.rows = list(rows2)
    out3 = _history(c3, cache, max_swaps=500, max_tx=500, max_age_s=30 * DAY)
    assert len(out3) == 70


def test_b3_3_walk_that_reaches_the_old_head_still_deepens_the_floor(
        tmp_path, monkeypatch):
    """The legacy merge stays for a contiguous walk: a rewalk that meets
    the old cursor row keeps the deeper floor and serves warm after."""
    _patch(monkeypatch)
    now = time.time()
    cache = WalletCache(str(tmp_path / "w.db"))
    rows = [(f"s{i:03d}", now - 5 * DAY + 3600 * i) for i in range(1, 41)]
    c1 = Chain()
    c1.rows = list(rows)
    _history(c1, cache, max_swaps=500, max_tx=500, max_age_s=30 * DAY)
    rows2 = rows + [(f"s{i:03d}", now - 1 * DAY + 600 * (i - 40))
                    for i in range(41, 101)]
    c2 = Chain()
    c2.rows = list(rows2)
    _history(c2, cache, max_swaps=500, max_tx=70, max_age_s=30 * DAY)
    assert cache.cursor(WALLET)[2] == 0.0
    c3 = Chain()
    c3.rows = list(rows2)
    out3 = _history(c3, cache, max_swaps=500, max_tx=500, max_age_s=30 * DAY)
    assert len(out3) == 100 and c3.tx_calls == []
