"""Category 1 cold RE-attack (2026-09-10, round B): P1-P8.

A second cold read of the owner's Category 1 contract, after K1-K9
landed. Every test here is an attack on the real classes and failed
before its fix. Findings:
P1  inbox / wallet-ws alarms were cleared by a missing, stale,
    future-dated or block-less health file (the carry rule covered only
    the sources probe);
P2  a torn gap-ledger snapshot booted empty with no flag, the WAL was
    0 bytes after every good save, unknown-state rows vanished;
P3  a locked inbox skipped every later drain; producer RAM buffers
    overflowed silently;
P4  restart duplicates beyond the 32-signature seen window, and the
    window was flushed only every 25 changes / 5 s;
P5  pump gap reconciler marked the gap terminal with its nominations
    still in a RAM deque(maxlen=200);
P6  a wallet > POLL_GAP_MAX signatures behind never caught up and
    never gave up;
P7  the launch-tape clock wrapped modulo 24 h;
P8  inbox rows failing validation were dropped at load, uncounted.
"""
import asyncio
import hashlib
import json
import os
import time
from collections import deque
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from memehound import config as config_mod
from memehound import feedhealth
from memehound import pulsecheck
from memehound import tracker as tracker_mod
from memehound.config import DEFAULTS, Section
from memehound.discovery_work import (
    DiscoveryNomination, DiscoverySpill, DiscoveryWorkStore, is_solana_mint)
from memehound.feedgap import (
    FeedGapStore, GapState, PumpGapReconciler, RecoveryBudget)
from memehound.feeds import PumpPortalCreates
from memehound.scanner import Scanner
from memehound.tracker import POLL_GAP_MAX, Tracker
from memehound.wallet_cursor_store import WalletCursorStore

_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _ALPHABET[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def _mint(i) -> str:
    out = _b58(hashlib.sha256(f"mint-{i}".encode()).digest())
    assert is_solana_mint(out)
    return out


WALLET = _b58(hashlib.sha256(b"wallet").digest())
MINT = _mint("tracked")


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
    cfg.discovery._d.update(inbox_enabled=True, source_aware_enabled=True,
                            work_limit=5000)
    cfg.tracker._d["max_event_age_s"] = 180
    return cfg


def _boom(*_a, **_k):
    raise OSError(5, "Input/output error")


# ------------------------------------------------------------------ P1

def _runner(cmd, **kw):
    return SimpleNamespace(returncode=0, stdout="", stderr="")


OPTS = pulsecheck.health_options(enabled=True, disk_min_free_gb=0.0,
                                 memory_max_gb=1e9)


def _healthy_doc(now, generated_at):
    return {"version": 1, "generated_at": generated_at,
            "sources": {"dex-lists": {
                "next_due_at": now + 60, "last_attempt_at": now - 1,
                "last_success_at": now - 1, "last_failure_at": 0,
                "failures": 0}},
            "inbox": {"max_items": 5000, "pending": 3, "due": 0,
                      "oldest_age_s": 10.0, "lost_total": 0,
                      "saturated": False, "persistence_dirty": False,
                      "persistence_error": "", "load_error": "",
                      "quarantined": "", "quarantined_at": 0.0,
                      "salvaged_rows": 0},
            "wallet_ws": {"connected": True, "notifications": 10,
                          "generation": 2, "bytes_in": 1,
                          "last_message_age_s": 5.0,
                          "last_push_age_s": 5.0}}


def _active_state(now, **findings):
    return {"health": {
        "baseline": {"discovery_health_seen_at": now - 300,
                     "unrecovered_gaps": 0, "irrecoverable_total": 0},
        "active": {k: {"since": now - 600, "last_alert_at": now - 600,
                       "detail": "d", "probe": probe}
                   for k, probe in findings.items()}}}


def _run(data_dir, now, state):
    return pulsecheck.run_health_checks(str(data_dir), now=now,
                                        runner=_runner, state=state,
                                        opts=OPTS)


ACTIVE = {"discovery-inbox-locked": "inbox",
          "discovery-inbox-pressure": "inbox",
          "wallet-ws-silent": "wallet-ws",
          "discovery-source-stale": "discovery-sources"}


@pytest.mark.parametrize("label", ["missing", "unreadable", "stale",
                                   "future", "no-blocks", "empty-sources"])
def test_p1_unavailable_evidence_carries_every_probe(tmp_path, label):
    """Seeded alarms survive three ticks of each evidence-unavailable
    state (state round-tripped through JSON like pulse-state.json);
    only a valid, fresh, complete file may clear them."""
    now = time.time()
    path = tmp_path / pulsecheck.HEALTH_FILE
    arrange = {
        "missing": lambda: path.unlink(missing_ok=True),
        "unreadable": lambda: path.write_text("{torn"),
        "stale": lambda: path.write_text(
            json.dumps(_healthy_doc(now - 7200, now - 7200))),
        "future": lambda: path.write_text(
            json.dumps(_healthy_doc(now, now + 3600))),
        "no-blocks": lambda: path.write_text(
            json.dumps({"version": 1, "generated_at": now})),
        # the reviewer's E4 shape: blocks present but EMPTY
        "empty-sources": lambda: path.write_text(
            json.dumps({"version": 1, "generated_at": now, "sources": {},
                        "inbox": {}, "wallet_ws": {}})),
    }[label]
    state = _active_state(now, **ACTIVE)
    for tick in range(3):
        arrange()
        out = _run(tmp_path, now + tick, state)
        assert out["cleared"] == [], (label, tick, out["cleared"])
        assert set(ACTIVE) <= set(out["findings"]), (label, tick)
        state = json.loads(json.dumps(state))
    if label in ("no-blocks", "empty-sources"):
        assert "discovery-health-block-missing" in out["findings"]
    # a valid healthy snapshot clears all four
    path.write_text(json.dumps(_healthy_doc(now + 5, now + 5)))
    out = _run(tmp_path, now + 5, state)
    assert set(ACTIVE) <= set(out["cleared"])


def test_p1_block_missing_is_silent_without_prior_findings(tmp_path):
    """An older daemon (no wallet_ws block) with nothing active is not
    a finding: block-missing carries, it does not invent."""
    now = time.time()
    doc = _healthy_doc(now, now)
    del doc["wallet_ws"]
    (tmp_path / pulsecheck.HEALTH_FILE).write_text(json.dumps(doc))
    out = _run(tmp_path, now, {"health": {"baseline": {}, "active": {}}})
    assert out["findings"] == {}


# ------------------------------------------------------------------ P2

def _gaps(tmp_path, **kw):
    return FeedGapStore(str(tmp_path / "feed-gaps.json"), **kw)


def test_p2_torn_snapshot_is_quarantined_and_rebuilt_from_the_wal(tmp_path):
    p = tmp_path / "feed-gaps.json"
    st = _gaps(tmp_path)
    t = time.time()
    g1 = st.open_gap("wallet-ws", "primary", at=t - 30)
    g2 = st.open_gap("pool", "primary", at=t - 20)
    st.close_transport(g2.id, at=t - 10)
    assert os.path.getsize(str(p) + ".wal") > 0     # a mirror, never empty
    text = p.read_text()
    p.write_text(text[:len(text) // 2])                # torn snapshot
    st2 = _gaps(tmp_path)
    h = st2.health()
    assert h["load_error"] and h["quarantined"]
    assert (tmp_path / h["quarantined"]).exists()
    assert st2.get(g1.id).state is GapState.OPEN
    assert st2.get(g2.id).state is GapState.RECOVERY_PENDING
    assert h["open"] == 1 and h["recovery_pending"] == 1
    # the rebuilt file is valid at once and carries the marker
    doc = json.loads(p.read_text())
    assert doc["quarantined"]["file"] == h["quarantined"]
    assert len(doc["gaps"]) == 2
    # the next transition keeps every obligation
    st2.open_gap("tape", "t", at=t)
    assert len(json.loads(p.read_text())["gaps"]) == 3
    assert st2.get(g1.id) is not None


def test_p2_salvage_alone_when_the_wal_is_gone_too(tmp_path):
    p = tmp_path / "feed-gaps.json"
    st = _gaps(tmp_path)
    t = time.time()
    g1 = st.open_gap("wallet-ws", "primary", at=t - 30)
    g2 = st.open_gap("pool", "primary", at=t - 20)
    os.unlink(str(p) + ".wal")
    text = p.read_text()
    cut = text.find(g2.id) + 4                       # tear inside row 2
    p.write_text(text[:cut])
    st2 = _gaps(tmp_path)
    h = st2.health()
    assert h["quarantined"] and h["salvaged_rows"] == 1
    assert st2.get(g1.id).state is GapState.OPEN
    assert st2.get(g2.id) is None                    # honestly unknown


def test_p2_missing_snapshot_with_a_wal_is_flagged_and_rebuilt(tmp_path):
    p = tmp_path / "feed-gaps.json"
    st = _gaps(tmp_path)
    g = st.open_gap("tape", "tape1", at=time.time() - 5)
    os.unlink(p)
    st2 = _gaps(tmp_path)
    assert st2.get(g.id) is not None
    assert st2.health()["load_error"]
    assert p.exists()


def test_p2_unknown_state_rows_are_kept_and_counted(tmp_path):
    p = tmp_path / "feed-gaps.json"
    doc = {"v": 1, "irrecoverable_total": 0, "gaps": [
        {"id": "x", "feed": "wallet-ws", "shard": "p",
         "started_at": time.time(), "reconnected_at": None, "boundary": {},
         "state": "replaying", "recovered_rows": 0,
         "oldest_recovered_at": None, "reason": ""},
        "not-a-row", {"id": "half", "feed": "x"}]}
    p.write_text(json.dumps(doc))
    st = _gaps(tmp_path)
    row = st.get("x")
    assert row is not None and row.state is GapState.UNKNOWN
    assert not row.terminal
    assert row.reason.startswith("unknown-state:replaying")
    h = st.health()
    assert h["unknown"] == 1 and h["rows_rejected_at_load"] == 2
    st.open_gap("pool", "primary", at=time.time())          # a re-save
    assert _gaps(tmp_path).get("x").state is GapState.UNKNOWN


def test_p2_pulse_surfaces_and_carries_feed_gaps_corrupt(tmp_path):
    p = tmp_path / "feed-gaps.json"
    st = _gaps(tmp_path)
    st.open_gap("wallet-ws", "primary", at=time.time() - 30)
    p.write_text("{torn")
    _gaps(tmp_path)                                    # quarantines, rebuilds
    now = time.time()
    state = {"health": {"baseline": {}, "active": {}}}
    out = _run(tmp_path, now, state)
    assert "feed-gaps-corrupt" in out["findings"]
    state = json.loads(json.dumps(state))
    p.write_text("{torn again")                        # evidence unavailable
    out = _run(tmp_path, now + 1, state)
    assert "feed-gaps-corrupt" in out["findings"]
    assert out["cleared"] == []


# ------------------------------------------------------------------ P3

def _drain_once(scanner):
    async def go():
        with patch.object(scanner._source_schedule, "due",
                          lambda now: {"event-drains"}):
            await scanner._discover_source_aware()
    asyncio.run(go())


def test_p3_locked_inbox_keeps_draining_and_nothing_is_lost_silently(
        tmp_path):
    """Lock the inbox (sustained EIO), queue 2100 births through the real
    producer buffer: every coin is either retained (memory, audited per
    coin) or displaced with its own audit row; the retained ones land on
    disk once the fault heals."""
    aud = Aud()
    sc = Scanner(_cfg(tmp_path), object(), audit=aud)
    feed = PumpPortalCreates(lambda *_: None, lambda *_: None, audit=aud)
    flood = [_mint(f"p3-{i}") for i in range(2100)]
    with patch.object(sc.discovery_work, "_write_items", _boom):
        sc.foreign_births = lambda limit=40: [(_mint("p3-first"), "bonk")]
        _drain_once(sc)
        assert sc.discovery_work.mutation_locked
        for m in flood:
            feed._note_foreign({"mint": m, "pool": "bonk"})
        displaced = {r["mint"] for r in aud.find(
            stage="ingest", action="foreign-birth",
            reason="producer-buffer-full")}
        assert feed.foreign_displaced_total == 100 == len(displaced)
        sc.foreign_births = feed.drain_foreign
        for _ in range(60):
            if not feed._foreign_queue:
                break
            _drain_once(sc)
        assert not feed._foreign_queue
        retained = [m for m in flood if sc.discovery_work.get(m)]
        assert len(retained) + len(displaced) == 2100
        assert sc.drained_while_locked_total >= 50
        audited = {r["mint"] for r in aud.find(
            stage="radar", action="discovery-claim",
            reason="inbox-persist-failed")}
        assert set(retained) <= audited
    sc.foreign_births = lambda limit=40: []
    _drain_once(sc)                                    # disk healed
    assert not sc.discovery_work.mutation_locked
    fresh = DiscoveryWorkStore(sc.discovery_work.path, max_items=5000)
    assert all(fresh.get(m) is not None for m in retained)


def test_p3_load_locked_inbox_applies_back_pressure(tmp_path):
    """A store that cannot LOAD refuses everything: the drain must not
    consume the producer's only copy to drop it."""
    path = tmp_path / "discovery-claims.json"
    path.write_text(json.dumps({"version": 1, "items": {}}))   # foreign
    sc = Scanner(_cfg(tmp_path), object(), audit=Aud())
    assert sc.discovery_work.load_locked
    queue = deque([(_mint("p3-bp"), "bonk")])

    def drain(limit=40):
        out = list(queue)
        queue.clear()
        return out
    sc.foreign_births = drain
    _drain_once(sc)
    assert len(queue) == 1                             # untouched


# ------------------------------------------------------------------ P4

def _make_tx(wallet, mint_, block_time, sol=0.5):
    return {"blockTime": block_time,
            "meta": {"err": None, "fee": 5000,
                     "preBalances": [10_000_000_000],
                     "postBalances": [10_000_000_000 - int(sol * 1e9) - 5000],
                     "preTokenBalances": [],
                     "postTokenBalances": [{
                         "owner": wallet, "mint": mint_,
                         "uiTokenAmount": {"uiAmount": 1000.0}}]},
            "transaction": {"message": {"accountKeys": [{"pubkey": wallet}]}}}


class _Chain:
    def __init__(self):
        self.sigs = []
        self.txs = {}

    def add(self, sig, bt):
        self.sigs.append((sig, bt))
        self.txs[sig] = _make_tx(WALLET, MINT, bt)

    async def signatures(self, addr, limit, before=None):
        newest_first = list(reversed(self.sigs))
        start = 0
        if before is not None:
            start = next(i for i, (s, _) in enumerate(newest_first)
                         if s == before) + 1
        return [{"signature": s, "blockTime": bt, "err": None}
                for s, bt in newest_first[start:start + limit]]

    async def transaction(self, sig):
        return self.txs.get(sig)


@pytest.fixture
def sol_price(monkeypatch):
    async def fake():
        return 150.0
    monkeypatch.setattr(tracker_mod.S, "sol_price", fake)


def _boot(cfg, chain, path, recent_max=None):
    aud = Aud()
    tr = Tracker(cfg, chain, audit=aud)
    kw = {} if recent_max is None else {"recent_max": recent_max}
    tr.cursor_store = WalletCursorStore(path, **kw)
    assert tr.seen_checkpoint_min_s == 1.0        # the live throttle
    tr.seen_checkpoint_min_s = 0.0                # tests push 40 in a loop
    tr.track(WALLET, "manual", priority=0)
    seen = []
    tr.listeners.append(lambda ev: seen.append(ev.sig))
    return tr, seen, aud


async def _drain_polls(tr, max_polls=400):
    for _ in range(max_polls):
        await tr.poll_wallet(WALLET)
        if (not tr._poll_gap_rows.get(WALLET)
                and WALLET not in tr._poll_gap_before):
            return


def test_p4_knob_default_and_validation():
    assert DEFAULTS["recovery"]["wallet_seen_persist_n"] == 64
    assert WalletCursorStore("x").recent_max == 64
    cfg = config_mod.load("/nonexistent-config.yaml")
    assert cfg.recovery.wallet_seen_persist_n == 64
    raw = deepcopy(DEFAULTS)
    raw["recovery"]["wallet_seen_persist_n"] = 10          # < page size
    with pytest.raises(ValueError):
        config_mod._validate_recovery(raw["recovery"])
    raw["recovery"]["wallet_seen_persist_n"] = 0            # off is fine
    config_mod._validate_recovery(raw["recovery"])


def test_p4_forty_ws_sigs_then_clean_shutdown_no_duplicates(
        tmp_path, sol_price):
    cfg = _cfg(tmp_path)
    path = str(tmp_path / "wallet-cursors.json")
    chain = _Chain()
    now = time.time()
    chain.add("s0", now - 100)
    tr, seen, _ = _boot(cfg, chain, path)
    asyncio.run(tr.poll_wallet(WALLET))
    assert tr.cursor[WALLET] == "s0"
    for i in range(1, 41):
        chain.add(f"s{i}", now - 60 + i * 0.5)
        asyncio.run(tr.process_sig(WALLET, f"s{i}", origin="ws"))
    assert len(seen) == 40
    tr.cursor_store.flush(force=True)                  # clean shutdown
    tr2, seen2, _ = _boot(cfg, chain, path)
    asyncio.run(_drain_polls(tr2))
    assert [s for s in seen2 if s in seen] == []
    assert tr2.cursor[WALLET] == "s40"


def test_p4_crash_loses_at_most_one_batch(tmp_path, sol_price):
    """Idle boundary (queue drained after each push): every processed
    signature is on disk -> a crash costs nothing. Mid-burst (queue
    never empty): the store's own batch (25 changes) bounds the loss."""
    cfg = _cfg(tmp_path)
    for mid_burst, bound in ((False, 0), (True, 25)):
        d = tmp_path / ("burst" if mid_burst else "idle")
        d.mkdir()
        path = str(d / "wallet-cursors.json")
        chain = _Chain()
        now = time.time()
        chain.add("s0", now - 100)
        tr, seen, _ = _boot(cfg, chain, path)
        asyncio.run(tr.poll_wallet(WALLET))
        if mid_burst:
            tr.sigq.put_nowait(("other", "x", None))   # queue never idle
        for i in range(1, 41):
            chain.add(f"s{i}", now - 60 + i * 0.5)
            asyncio.run(tr.process_sig(WALLET, f"s{i}", origin="ws"))
        # -- crash: no forced flush --
        tr2, seen2, _ = _boot(cfg, chain, path)
        asyncio.run(_drain_polls(tr2))
        dupes = [s for s in seen2 if s in seen]
        assert len(dupes) <= bound, (mid_burst, dupes)
        if not mid_burst:
            assert dupes == []


# ------------------------------------------------------------------ P5

class _PumpRpc:
    def __init__(self, t0, n=3):
        self.t0, self.n = t0, n

    async def signatures(self, program, limit, **kw):
        if "before" in kw:
            return []
        return [{"signature": f"sig{i}", "blockTime": self.t0 + 10 + i,
                 "err": None} for i in range(self.n)]

    async def transaction(self, sig):
        i = int(sig[3:])
        return {"blockTime": self.t0 + 10 + i,
                "meta": {"logMessages": ["Program log: Instruction: Create"]}}


def test_p5_nominations_are_durable_before_the_gap_goes_terminal(tmp_path):
    store = _gaps(tmp_path)
    budget = RecoveryBudget(str(tmp_path / "spent.json"), per_day=1000)
    spill = DiscoverySpill(str(tmp_path / "discovery-spill.jsonl"))
    t0 = time.time() - 300
    mints = [_mint(f"p5-{i}") for i in range(3)]
    aud = Aud()
    rec = PumpGapReconciler(_PumpRpc(t0), store, budget, spill.append,
                            say=lambda *_: None, audit=aud)
    rec._decode_tx = lambda tx: (mints[int(tx["blockTime"] - t0 - 10)],
                                 "create")
    seen_at_terminal = {}
    real_mark = store.mark_partial

    def spy(gap_id, **kw):
        seen_at_terminal["rows"] = DiscoverySpill(spill.path).drain(limit=10)
        return real_mark(gap_id, **kw)
    store.mark_partial = spy
    gap = store.open_gap("pumpportal", "pumpportal", at=t0)
    store.close_transport(gap.id, at=t0 + 60)
    out = asyncio.run(rec.recover(gap, now=t0 + 120))
    assert out.recovered_rows == 3
    assert sorted(m for m, _ in seen_at_terminal["rows"]) == sorted(mints)
    # -- crash before the scanner's drain: a fresh process replays them
    spill2 = DiscoverySpill(spill.path)
    rows = spill2.drain(limit=200)
    assert sorted(m for m, _ in rows) == sorted(mints)
    assert all(src == "pumpportal-backfill:create" for _, src in rows)
    spill2.ack()
    assert DiscoverySpill(spill.path).drain(limit=200) == []


def test_p5_flood_past_the_bound_is_refused_per_coin_not_displaced(
        tmp_path):
    store = _gaps(tmp_path)
    budget = RecoveryBudget(str(tmp_path / "spent.json"), per_day=1000)
    spill = DiscoverySpill(str(tmp_path / "spill.jsonl"), max_rows=200)
    aud = Aud()
    rec = PumpGapReconciler(_PumpRpc(time.time()), store, budget,
                            spill.append, say=lambda *_: None, audit=aud)
    accepted = sum(rec._nominate_once(_mint(f"p5f-{i}"), "create")
                   for i in range(260))
    assert accepted == 200
    refused = aud.find(stage="ingest", action="pump-gap-recovery",
                       reason="nomination-not-durable")
    assert len(refused) == 60 and all(r.get("mint") for r in refused)
    assert spill.health()["refused_total"] == 60
    assert len(spill.drain(limit=1000)) == 200


def test_p5_scanner_acks_the_spill_only_after_a_durable_flush(tmp_path):
    aud = Aud()
    sc = Scanner(_cfg(tmp_path), object(), audit=aud)
    spill = DiscoverySpill(str(tmp_path / "spill.jsonl"))
    assert spill.append(_mint("p5s-1"), "pumpportal-backfill:create")
    sc.recovered_nominations = spill.drain
    sc.recovered_ack = spill.ack
    with patch.object(sc.discovery_work, "_write_items", _boom):
        _drain_once(sc)
        assert sc.discovery_work.get(_mint("p5s-1")) is not None
        assert len(DiscoverySpill(spill.path).drain()) == 1   # not acked
    _drain_once(sc)
    assert DiscoverySpill(spill.path).drain() == []            # acked


# ------------------------------------------------------------------ P6

def test_p6_wallet_beyond_poll_gap_max_resyncs_after_three_strikes(
        tmp_path, sol_price):
    cfg = _cfg(tmp_path)
    path = str(tmp_path / "wallet-cursors.json")
    chain = _Chain()
    now = time.time()
    chain.add("s0", now - 7000)
    tr, _, _ = _boot(cfg, chain, path)
    asyncio.run(tr.poll_wallet(WALLET))
    tr.cursor_store.flush(force=True)
    total = POLL_GAP_MAX + 199
    for i in range(1, total + 1):
        chain.add(f"s{i}", now - 6000 + i)
    tr2, seen2, aud2 = _boot(cfg, chain, path)
    assert tr2.cursor[WALLET] == "s0"
    for _ in range(260):
        asyncio.run(tr2.poll_wallet(WALLET))
        if tr2.cursor[WALLET] != "s0":
            break
    assert tr2.cursor[WALLET] == f"s{total}"
    strikes = aud2.find(reason="poll-gap-too-large")
    assert len(strikes) == tracker_mod.POLL_GAP_RESYNC_AFTER - 1
    rows = aud2.find(reason="poll-gap-irrecoverable")
    assert len(rows) == 1 and rows[0]["decision"] == "irrecoverable"
    assert rows[0]["evidence"]["backlog_at_least"] >= POLL_GAP_MAX
    assert tr2.poll_gap_irrecoverable_total == 1
    assert tr2.replay_pending([WALLET]) == {}
    assert tr2.baseline_only([WALLET], 0) == [WALLET]   # never "recovered"
    assert seen2 == []
    # normal polling resumes from the new baseline
    chain.add("fresh", now)
    asyncio.run(tr2.poll_wallet(WALLET))
    assert seen2 == ["fresh"]
    assert tr2.cursor[WALLET] == "fresh"


# ------------------------------------------------------------------ P7

def _tod(t):
    return time.strftime("%H:%M:%S", time.localtime(t))


def test_p7_launch_tape_age_does_not_wrap_modulo_24h(tmp_path):
    now = time.time()
    log = tmp_path / "watch.log"
    for hours_old in (24.0, 24.1, 30.0):
        old = now - hours_old * 3600
        log.write_text(f"{_tod(old)} 🚀 launch: X\n")
        os.utime(log, (old, old))                       # last write = then
        age = feedhealth._launch_tape_age(str(tmp_path), now)
        assert age is not None and age >= hours_old * 3600 - 60
        rows = {r["name"]: r for r in feedhealth.source_rows(
            str(tmp_path), now, gmgn_enabled=False)}
        assert rows["launch"]["state"] == "down"


def test_p7_rollover_inside_the_tail_dates_the_line(tmp_path):
    """A 🚀 line from before midnight, then later lines across the
    rollover: the walk back counts the day change."""
    now = time.time()
    log = tmp_path / "watch.log"
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0,
                            0, 0, -1))
    launch_at = midnight - 1800                       # 23:30 yesterday
    later = [midnight - 600, midnight + 60, midnight + 120]
    lines = [f"{_tod(launch_at)} 🚀 launch: X"] + [
        f"{_tod(t)} 🌱 other" for t in later]
    log.write_text("\n".join(lines) + "\n")
    os.utime(log, (later[-1], later[-1]))
    age = feedhealth._launch_tape_age(str(tmp_path), now)
    assert abs(age - (now - launch_at)) < 5
    # same-day line, later non-launch lines: age is honest, not wrapped
    log.write_text(f"{_tod(now - 300)} 🚀 launch: X\n"
                   f"{_tod(now - 10)} 🌱 other\n")
    os.utime(log, (now - 10, now - 10))
    assert abs(feedhealth._launch_tape_age(str(tmp_path), now) - 300) < 5
    # a file stamped in the future is unknowable, never "fresh"
    os.utime(log, (now + 3600, now + 3600))
    assert feedhealth._launch_tape_age(str(tmp_path), now) is None


# ------------------------------------------------------------------ P8

def test_p8_rows_rejected_at_load_are_counted_and_set_aside(tmp_path):
    path = tmp_path / "discovery-claims.json"
    store = DiscoveryWorkStore(path, max_items=100)
    t = time.time()
    good, bad = _mint("p8-good"), _mint("p8-bad")
    store.nominate_many([
        DiscoveryNomination(good, "profile", t, t),
        DiscoveryNomination(bad, "profile", t, t)])
    doc = json.loads(path.read_text())
    doc["items"][bad]["attempts"] = 9                # fails validation
    path.write_text(json.dumps(doc))
    reloaded = DiscoveryWorkStore(path, max_items=100)
    h = reloaded.health(now=time.time())
    assert h["pending"] == 1 and reloaded.get(good) is not None
    assert h["rows_rejected_at_load"] == 1 and h["rejected_at"] > 0
    sidecar = tmp_path / h["rejected_rows_file"]
    assert sidecar.exists()
    assert json.loads(sidecar.read_text())["rows"][bad]["attempts"] == 9
    assert not reloaded.mutation_locked
    # a clean file reports zero
    assert DiscoveryWorkStore(tmp_path / "c.json", max_items=10).health(
        now=time.time())["rows_rejected_at_load"] == 0


def test_p8_scanner_audits_and_pulse_says_it_once(tmp_path):
    path = tmp_path / "discovery-claims.json"
    store = DiscoveryWorkStore(path, max_items=100)
    t = time.time()
    bad = _mint("p8-bad2")
    store.nominate_many([DiscoveryNomination(bad, "profile", t, t)])
    doc = json.loads(path.read_text())
    doc["items"][bad]["attempts"] = 9
    path.write_text(json.dumps(doc))
    aud = Aud()
    Scanner(_cfg(tmp_path), object(), audit=aud)
    rows = aud.find(stage="radar", action="discovery-inbox",
                    reason="rows-rejected-at-load")
    assert len(rows) == 1 and rows[0]["evidence"]["count"] == 1
    assert bad in rows[0]["evidence"]["sample_mints"]
    # pulse: said once, then quiet while the stamp is unchanged
    now = time.time()
    hdoc = _healthy_doc(now, now)
    hdoc["inbox"].update(rows_rejected_at_load=1, rejected_at=now - 5,
                         rejected_rows_file="discovery-claims.json.rejected")
    (tmp_path / pulsecheck.HEALTH_FILE).write_text(json.dumps(hdoc))
    state = {"health": {"baseline": {}, "active": {}}}
    out = _run(tmp_path, now, state)
    assert "inbox-rows-rejected" in out["findings"]
    state = json.loads(json.dumps(state))
    hdoc["generated_at"] = now + 1
    (tmp_path / pulsecheck.HEALTH_FILE).write_text(json.dumps(hdoc))
    out = _run(tmp_path, now + 1, state)
    assert "inbox-rows-rejected" not in out["findings"]
