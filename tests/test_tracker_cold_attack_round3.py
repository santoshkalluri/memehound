"""Cold attack round 2 (2026-09-21, record H, items A-1/A-2/A-3/B-1):
the owner's C1-A clause "no wallet event emitted twice, any irrecoverable
release is audited" and C1-B "no grading on a history with a hole",
driven against the REAL Tracker / WalletCursorStore / WalletCache with a
fake chain. Each test is the attacker's script turned into a guard; each
was red before its fix."""
import asyncio
import json
import os
import time
from copy import deepcopy

import memehound.tracker as tracker_mod
from memehound.config import DEFAULTS, Section
from memehound.tracker import Tracker, wallet_history
from memehound.wallet_cursor_store import WalletCursorStore
from memehound.walletcache import WalletCache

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
    """Fake RPC: newest-first signature pages, per-sig transactions."""

    def __init__(self, wallet=WALLET, mint=MINT):
        self.wallet, self.mint = wallet, mint
        self.rows = []            # oldest..newest (sig, bt)
        self.missing = set()      # sigs whose getTransaction returns None
        self.calls = {"pages": 0, "tx": 0}

    def add(self, sig, bt):
        self.rows.append((sig, bt))

    def unavailable(self, method):
        return False

    async def signatures_page(self, addr, limit=20, before=None):
        self.calls["pages"] += 1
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
        bt = next((bt for s, bt in self.rows if s == sig), None)
        return None if bt is None else _tx(self.wallet, self.mint, bt)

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


def _boot(cfg, chain, store_path, recent_max=64):
    aud = Aud()
    tr = Tracker(cfg, chain, audit=aud)
    tr.cursor_store = WalletCursorStore(store_path, recent_max=recent_max)
    tr.seen_checkpoint_min_s = 0.0
    tr.track(WALLET, "manual", priority=0)
    seen = []
    tr.listeners.append(lambda ev: seen.append(ev.sig))
    return tr, seen, aud


async def _drain_polls(tr, max_polls=500):
    for _ in range(max_polls):
        await tr.poll_wallet(WALLET)
        if (not tr._poll_gap_rows.get(WALLET)
                and WALLET not in tr._poll_gap_before
                and not tr._retries_owed(WALLET)):
            return


def _push_ws(tr, chain, n, now):
    for i in range(1, n + 1):
        chain.add(f"s{i}", now - 900 + i)
        asyncio.run(tr.process_sig(WALLET, f"s{i}", origin="ws"))


# ------------------------------------------------------------------ A-1

def test_a1_restart_after_150_ws_sigs_since_last_commit_re_emits_nothing(
        tmp_path, monkeypatch):
    """Fault: 150 signatures processed by the WS lane between two poll
    commits, clean shutdown, restart. The durable window used to keep
    64, so 86 were emitted a second time."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    path = str(tmp_path / "wallet-cursors.json")
    chain = Chain()
    now = time.time()
    chain.add("s0", now - 1000)
    tr, seen, _ = _boot(cfg, chain, path)
    asyncio.run(tr.poll_wallet(WALLET))
    assert tr.cursor[WALLET] == "s0"
    _push_ws(tr, chain, 150, now)
    assert len(seen) == 150
    tr.cursor_store.flush(force=True)                 # clean shutdown
    tr2, seen2, _ = _boot(cfg, chain, path)
    asyncio.run(_drain_polls(tr2))
    dups = [s for s in seen2 if s in seen]
    assert dups == [], f"re-emitted after restart: {len(dups)} of 150"
    assert tr2.cursor[WALLET] == "s150"
    # the durable row is trimmed back to the post-commit tail
    row = tr2.cursor_store.restore(WALLET)
    assert row["sig"] == "s150"
    assert len(row["recent"]) <= tr2.cursor_store.recent_max


# ------------------------------------------------------------------ A-2

def test_a2_same_process_seen_churn_and_window_fifo_re_emit_nothing(
        tmp_path, monkeypatch):
    """Fault: 150 WS signatures above the cursor, then 900 claims from
    other wallets churn the shared seen set; the poll drains oldest-first
    and the per-wallet FIFO evicted exactly the rows it was about to
    select: all 150 emitted twice."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    path = str(tmp_path / "wallet-cursors.json")
    chain = Chain()
    now = time.time()
    chain.add("s0", now - 1000)
    tr, seen, _ = _boot(cfg, chain, path)
    asyncio.run(tr.poll_wallet(WALLET))
    _push_ws(tr, chain, 150, now)
    before = len(seen)
    for i in range(900):                              # other wallets' claims
        tr._claim((f"other{i % 300}", f"x{i}"))
    asyncio.run(_drain_polls(tr))
    dups = len(seen) - before
    assert dups == 0, f"poll re-emitted {dups} of 150 in-process"
    assert tr.cursor[WALLET] == "s150"
    # after the commit the live window is back to its bounded tail
    assert len(tr._seen_window[WALLET]) <= tracker_mod.SEEN_WALLET_MAX


# ------------------------------------------------------------------ A-3

def test_a3_torn_cursor_file_is_quarantined_audited_and_owed_sig_lost_loudly(
        tmp_path, monkeypatch):
    """Fault: cursor s0 committed, s1 owed (fetch missed), store flushed,
    file truncated to half, restart. It used to read as "no rows": no
    audit row, the owed sig forgotten, and the torn original overwritten
    by the first flush."""
    _patch(monkeypatch)
    cfg = _cfg(tmp_path)
    path = str(tmp_path / "wallet-cursors.json")
    chain = Chain()
    now = time.time()
    chain.add("s0", now - 1000)
    tr, seen, _ = _boot(cfg, chain, path)
    asyncio.run(tr.poll_wallet(WALLET))
    chain.add("s1", now - 500)
    chain.missing.add("s1")
    asyncio.run(tr.process_sig(WALLET, "s1", origin="ws"))      # miss -> owed
    tr.cursor_store.flush(force=True)
    row = json.load(open(path))["wallets"][WALLET]
    assert row["owed"] == ["s1"] and row["sig"] == "s0"
    raw = open(path, "rb").read()
    open(path, "wb").write(raw[: len(raw) // 2])                 # torn file
    tr2, seen2, aud2 = _boot(cfg, chain, path)
    rows = [r for r in aud2.rows if r["stage"] == "ingest"
            and r["action"] == "cursor-store"]
    assert rows, "torn wallet-cursors.json read as 'no rows' with no audit row"
    assert rows[0]["decision"] == "reset"
    assert rows[0]["reason"] == "unreadable-file"
    assert rows[0]["evidence"]["bytes"] == len(raw) // 2
    # the damaged original is kept beside the file for hand recovery
    corrupt = [f for f in os.listdir(tmp_path)
               if f.startswith("wallet-cursors.json.corrupt-")]
    assert len(corrupt) == 1
    assert open(tmp_path / corrupt[0], "rb").read() == raw[: len(raw) // 2]
    assert rows[0]["evidence"]["quarantined"].endswith(corrupt[0])
    # operator reset from here: fresh baseline, the file is rewritten anew
    chain.missing.discard("s1")
    asyncio.run(_drain_polls(tr2))
    tr2.cursor_store.flush(force=True)
    assert json.load(open(path))["v"] == 1
    assert tr2.cursor_store.failed_flushes == 0
    assert tr2.cursor[WALLET] == "s1"


def test_a3_store_alone_quarantines_and_reports(tmp_path):
    path = str(tmp_path / "wallet-cursors.json")
    open(path, "w").write('{"v": 1, "wallets": {"W":')
    store = WalletCursorStore(path)
    assert store.restore("W") is None
    assert len(store.unreadable) == 1
    ev = store.unreadable[0]
    assert ev["reason"] == "unreadable-file" and ev["bytes"] > 0
    assert os.path.exists(ev["quarantined"])
    assert not os.path.exists(path)
    # an ABSENT file is not damage: nothing to quarantine, nothing to say
    store2 = WalletCursorStore(str(tmp_path / "none.json"))
    assert store2.unreadable == []


# ------------------------------------------------------------------ B-1

def test_b1_rewalk_with_one_missed_tx_never_keeps_the_old_deeper_floor(
        tmp_path, monkeypatch):
    """Fault: walk 1 cold (T5..T1); two new txs land, T0b's fetch misses
    once; walk 2 is honest (floor above the hole) but set_cursor took
    min() with the old deeper floor, so the hole was served warm as
    complete forever. Contract: a later call returns the missed swap."""
    _patch(monkeypatch)
    cache = WalletCache(str(tmp_path / "wallet-events.db"))
    chain = Chain()
    now = time.time()
    for i in range(5, 0, -1):
        chain.add(f"T{i}", now - 3600 * i)          # T5 oldest .. T1 newest
    h1 = asyncio.run(wallet_history(chain, WALLET, max_swaps=20, max_tx=30,
                                    cache=cache))
    assert sorted(e.sig for e in h1) == ["T1", "T2", "T3", "T4", "T5"]
    assert cache.cursor(WALLET)[0] == "T1"
    old_floor = cache.cursor(WALLET)[2]
    chain.add("T0b", now - 600)
    chain.add("T0a", now - 300)
    chain.missing.add("T0b")                        # transient miss
    h2 = asyncio.run(wallet_history(chain, WALLET, max_swaps=20, max_tx=30,
                                    cache=cache))
    assert "T0b" not in {e.sig for e in h2}
    sig, _ts, floor = cache.cursor(WALLET)
    assert floor > old_floor, "old deeper floor kept beneath a hole above it"
    assert floor >= now - 600, "coverage claimed across the missed tx"
    chain.missing.discard("T0b")                    # RPC healthy again
    h3 = asyncio.run(wallet_history(chain, WALLET, max_swaps=20, max_tx=30,
                                    cache=cache))
    sigs = sorted(e.sig for e in h3)
    assert "T0b" in sigs, f"T0b's swap never returned: {sigs}"
    assert sigs == ["T0a", "T0b", "T1", "T2", "T3", "T4", "T5"]
    # the complete walk restored the deep floor; the next call is warm
    assert cache.cursor(WALLET)[2] <= old_floor
    h4 = asyncio.run(wallet_history(chain, WALLET, max_swaps=20, max_tx=30,
                                    cache=cache))
    assert sorted(e.sig for e in h4) == sigs
    assert cache.hits >= 1
