"""Cold attack round 4 → build round 5 (2026-09-21, record L, items
A4.1 / A4.2(b) / B4.1 / B4.2): the owner's C1-A clause "no wallet event
lost, none twice, any release audited" and C1-B "no wallet graded on a
history with a hole", driven against the REAL Tracker / WalletCursorStore
/ WalletCache with a fake chain. Each test is the attacker's script
turned into a guard; each was red before its fix (red lines in
research/audit-2026-09-21/M-build-round-5.md)."""
import asyncio
import json
import os
import time
from copy import deepcopy

import memehound.tracker as tracker_mod
from memehound import walletcache as wc
from memehound.config import DEFAULTS, Section
from memehound.tracker import Tracker, wallet_history
from memehound.wallet_cursor_store import WalletCursorStore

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
    ``missing`` = getTransaction returns None; ``tx_null_bt`` = the
    fetched TRANSACTION reports blockTime null while the signature row
    still carries the time (B4.2); ``empty_on`` = the n-th page call
    answers [] once (A4.2(b))."""

    def __init__(self, wallet=WALLET, mint=MINT):
        self.wallet, self.mint = wallet, mint
        self.rows = []            # oldest..newest (sig, bt)
        self.missing = set()
        self.tx_null_bt = set()
        self.empty_on = set()
        self.page_calls = 0
        self.calls = {"pages": 0, "tx": 0}

    def add(self, sig, bt):
        self.rows.append((sig, bt))

    def unavailable(self, method):
        return False

    def _bt(self, sig):
        return next((bt for s, bt in self.rows if s == sig), None)

    async def signatures_page(self, addr, limit=20, before=None):
        self.calls["pages"] += 1
        self.page_calls += 1
        if self.page_calls in self.empty_on:
            return []                         # a transient empty page
        newest = list(reversed(self.rows))
        if before:
            idx = next((i for i, (s, _) in enumerate(newest) if s == before),
                       None)
            newest = newest[idx + 1:] if idx is not None else []
        return [{"signature": s, "blockTime": bt, "err": None}
                for s, bt in newest[:limit]]

    async def signatures(self, addr, limit=20, before=None):
        return await self.signatures_page(addr, limit, before) or []

    async def transaction(self, sig):
        self.calls["tx"] += 1
        if sig in self.missing:
            return None
        bt = self._bt(sig)
        if bt is None:
            return None
        tx = _tx(self.wallet, self.mint, bt)
        if sig in self.tx_null_bt:
            tx["blockTime"] = None            # "null if not available"
        return tx

    async def transactions(self, sigs, chunk_size=20):
        return [await self.transaction(s) for s in sigs]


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


# ---------------------------------------------------------------- A4.1

def test_a4_1_cursorless_wallet_owed_past_the_cap_is_rewalked_after_a_restart(
        tmp_path, monkeypatch):
    """70 misses on a wallet that never baselined; the durable owed list
    holds 64. After the restart every one of the 70 is emitted (or still
    owed), and the overflow was said ONCE."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    chain = Chain()
    path = str(tmp_path / "wallet-cursors.json")
    now = time.time()
    tr, seen, aud = _boot(cfg, chain, path)
    sigs = [f"s{i:03d}" for i in range(70)]

    async def crash_with_70_owed():
        for i, s in enumerate(sigs):
            chain.add(s, now - 200 + i)
            chain.missing.add(s)
            await tr.process_sig(WALLET, s, origin="ws")
    _run(crash_with_70_owed())
    tr.cursor_store.flush(force=True)
    row = json.load(open(path))["wallets"][WALLET]
    assert len(row["owed"]) == 64 and row["sig"] is None
    overflow = aud.find(stage="ingest", action="cursor-store",
                        reason="owed-overflow")
    assert len(overflow) == 1, "the cap was hit and not said once"
    assert overflow[0]["evidence"]["anchor"] == "s000"
    assert row.get("anchor") == "s000", "the oldest dropped sig is the anchor"

    chain.missing.clear()
    tr2, seen2, aud2 = _boot(cfg, chain, path)

    async def drain():
        for _ in range(80):
            await tr2.poll_wallet(WALLET)
    _run(drain())
    lost = [s for s in sigs if s not in seen2]
    assert lost == [], f"owed swaps lost across the restart: {lost}"
    assert len(seen2) == 70 and len(set(seen2)) == 70
    assert tr2.cursor.get(WALLET) == "s069"
    assert aud2.find(decision="irrecoverable") == []
    # the commit cleared the anchor: nothing to re-walk next time
    assert json.load(open(path))["wallets"][WALLET].get("anchor") is None


def test_a4_1_store_keeps_the_oldest_dropped_sig_and_reports_the_overflow_once(
        tmp_path):
    st = WalletCursorStore(str(tmp_path / "c.json"), owed_max=3)
    assert st.note_owed(WALLET, "a", True) is None
    assert st.note_owed(WALLET, "b", True) is None
    assert st.note_owed(WALLET, "c", True) is None
    assert st.note_owed(WALLET, "d", True) == "a"      # first drop: told
    assert st.note_owed(WALLET, "e", True) is None      # same episode: quiet
    row = st.restore(WALLET)
    assert row["owed"] == ["c", "d", "e"] and row["anchor"] == "a"
    st.flush(force=True)
    again = WalletCursorStore(str(tmp_path / "c.json"), owed_max=3)
    assert again.restore(WALLET)["anchor"] == "a"
    # a committed cursor ends the episode
    again.note(WALLET, "e")
    assert again.restore(WALLET).get("anchor") is None
    # a wallet WITH a cursor still records the anchor (harmless: the walk
    # from its cursor covers the span; only a cursorless restore uses it)
    st2 = WalletCursorStore(str(tmp_path / "d.json"), owed_max=1)
    st2.note(WALLET, "cur")
    assert st2.note_owed(WALLET, "x", True) is None
    assert st2.note_owed(WALLET, "y", True) == "x"


# ------------------------------------------------------------- A4.2(b)

def test_a4_2b_transient_empty_pages_between_progress_are_not_strikes(
        tmp_path, monkeypatch):
    """A six-page walk that meets three transient [] on three different
    pages, each answered on the very next poll: no release, the whole
    span above the cursor is emitted, the strikes never add up."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    path = str(tmp_path / "wallet-cursors.json")
    chain = Chain()
    now = time.time()
    rows = [f"r{i:03d}" for i in range(130)]
    for i, r in enumerate(rows):
        chain.add(r, now - 1000 + i)
    st = WalletCursorStore(path)
    st.note(WALLET, "r000", block_time=now - 1000)   # a REAL cursor, 6 pages down
    st.flush(force=True)
    tr, seen, aud = _boot(cfg, chain, path)
    chain.empty_on = {2, 4, 6}

    async def polls():
        for _ in range(40):
            await tr.poll_wallet(WALLET)
    _run(polls())
    assert aud.find(decision="irrecoverable") == [], (
        "non-consecutive transient empties released a reachable span")
    assert sorted(seen) == rows[1:], "the span above the cursor was not emitted"
    assert tr.cursor.get(WALLET) == "r129"
    strikes = aud.find(reason="poll-gap-cursor-not-found", decision="defer")
    assert [r["evidence"]["strikes"] for r in strikes] == [1, 1, 1]


def test_a4_2b_three_consecutive_empty_pages_still_resync_audited(
        tmp_path, monkeypatch):
    """Regression guard for round 4's A3.3: consecutive strikes still
    release the span with ONE irrecoverable row."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    path = str(tmp_path / "wallet-cursors.json")
    chain = Chain()
    now = time.time()
    for i in range(30):
        chain.add(f"r{i:02d}", now - 300 + i)
    st = WalletCursorStore(path)
    st.note(WALLET, "ghost-sig", block_time=now - 250)
    st.flush(force=True)
    tr, seen, aud = _boot(cfg, chain, path)

    async def polls():
        for _ in range(8):
            await tr.poll_wallet(WALLET)
    _run(polls())
    rel = aud.find(decision="irrecoverable", reason="poll-gap-cursor-not-found")
    assert len(rel) == 1 and rel[0]["evidence"]["strikes"] == 3
    assert tr.cursor.get(WALLET) == "r29"


# ---------------------------------------------------------------- B4.1

def test_b4_1_read_only_warm_path_with_fresh_rows_hands_over_to_the_cold_walk(
        tmp_path, monkeypatch):
    _patch(monkeypatch)
    dbp = str(tmp_path / "wallet-events.db")
    chain = Chain()
    now = time.time()
    for i in range(5):
        chain.add(f"old{i}", now - 10 * DAY + i * 3600)
    monkeypatch.setattr(wc, "READ_ONLY", False)
    cache = wc.WalletCache(dbp)
    cold = _run(wallet_history(chain, WALLET, max_swaps=50, max_tx=60,
                               max_age_s=30 * DAY, cache=cache))
    assert len(cold) == 5
    cache.close()
    for i in range(3):                                  # traded 3 more times
        chain.add(f"new{i}", now - 3600 + i * 60)

    monkeypatch.setattr(wc, "READ_ONLY", True)          # App(passive=True)
    ro = wc.WalletCache(dbp)
    warm = _run(wallet_history(chain, WALLET, max_swaps=50, max_tx=60,
                               max_age_s=30 * DAY, cache=ro))
    assert sorted(e.sig for e in warm) == sorted(
        [f"old{i}" for i in range(5)] + [f"new{i}" for i in range(3)]), (
        "the read-only warm path served a history with a hole at the top")
    ro.close()
    # nothing was written by the viewer
    monkeypatch.setattr(wc, "READ_ONLY", False)
    rw = wc.WalletCache(dbp)
    assert rw.cursor(WALLET)[0] == "old4"
    assert rw.con.execute("select count(*) from wallet_events").fetchone()[0] == 5
    rw.close()


def test_b4_1_read_only_warm_path_with_no_fresh_rows_still_serves_the_cache(
        tmp_path, monkeypatch):
    _patch(monkeypatch)
    dbp = str(tmp_path / "wallet-events.db")
    chain = Chain()
    now = time.time()
    for i in range(4):
        chain.add(f"old{i}", now - 2 * DAY + i * 3600)
    monkeypatch.setattr(wc, "READ_ONLY", False)
    cache = wc.WalletCache(dbp)
    _run(wallet_history(chain, WALLET, max_swaps=50, max_tx=60,
                        max_age_s=30 * DAY, cache=cache))
    cache.close()
    monkeypatch.setattr(wc, "READ_ONLY", True)
    ro = wc.WalletCache(dbp)
    tx_before = chain.calls["tx"]
    warm = _run(wallet_history(chain, WALLET, max_swaps=50, max_tx=60,
                               max_age_s=30 * DAY, cache=ro))
    assert len(warm) == 4 and ro.hits == 1
    assert chain.calls["tx"] == tx_before, "a warm hit fetched transactions"
    ro.close()


# ---------------------------------------------------------------- B4.2

def test_b4_2_tx_without_blocktime_takes_the_signature_rows_time(
        tmp_path, monkeypatch):
    _patch(monkeypatch)
    dbp = str(tmp_path / "wallet-events.db")
    chain = Chain()
    now = time.time()
    for i in range(4):
        chain.add(f"m{i}", now - 5 * DAY + i * 3600)
    chain.tx_null_bt = {"m2"}
    monkeypatch.setattr(wc, "READ_ONLY", False)
    cache = wc.WalletCache(dbp)
    cold = _run(wallet_history(chain, WALLET, max_swaps=50, max_tx=60,
                               max_age_s=30 * DAY, cache=cache))
    by_sig = {e.sig: e.ts for e in cold}
    assert set(by_sig) == {"m0", "m1", "m2", "m3"}
    assert by_sig["m2"] == chain._bt("m2"), "m2 left the cold walk at ts 0"
    rows = dict(cache.con.execute(
        "select sig, ts from wallet_events where wallet=?", (WALLET,)).fetchall())
    assert rows["m2"] == chain._bt("m2"), "cached at 1970"
    cache.close()
    warm_cache = wc.WalletCache(dbp)                    # next process: _prune()
    warm = _run(wallet_history(chain, WALLET, max_swaps=50, max_tx=60,
                               max_age_s=30 * DAY, cache=warm_cache))
    assert sorted(e.sig for e in warm) == ["m0", "m1", "m2", "m3"]
    assert warm_cache.hits == 1
    warm_cache.close()


def test_b4_2_warm_top_up_stamps_the_fresh_event_too(tmp_path, monkeypatch):
    _patch(monkeypatch)
    dbp = str(tmp_path / "wallet-events.db")
    chain = Chain()
    now = time.time()
    for i in range(3):
        chain.add(f"m{i}", now - 5 * DAY + i * 3600)
    monkeypatch.setattr(wc, "READ_ONLY", False)
    cache = wc.WalletCache(dbp)
    _run(wallet_history(chain, WALLET, max_swaps=50, max_tx=60,
                        max_age_s=30 * DAY, cache=cache))
    chain.add("fresh", now - 3600)
    chain.tx_null_bt = {"fresh"}
    warm = _run(wallet_history(chain, WALLET, max_swaps=50, max_tx=60,
                               max_age_s=30 * DAY, cache=cache))
    assert {e.sig: e.ts for e in warm}["fresh"] == chain._bt("fresh")
    rows = dict(cache.con.execute(
        "select sig, ts from wallet_events where wallet=?", (WALLET,)).fetchall())
    assert rows["fresh"] == chain._bt("fresh")
    cache.close()
