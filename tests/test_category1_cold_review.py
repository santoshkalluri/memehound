"""Category 1 cold adversarial review (2026-09-10): K1-K9 attacks.

Each test is an attack on the real classes, written to fail before the
fix. Findings:
K1  sustained disk fault drops the second inbox batch (store + scanner);
K2  a hung discovery provider stalls maintenance for scan_timeout_s;
K3  a torn / locked inbox is invisible to the pulse and dead until a
    human edits JSON;
K4  socket liveness counts error/ack frames as "alive";
K5  restart replays WS-processed signatures (seen-set was RAM only);
K6  a baseline poll of a never-polled wallet counted as replay complete;
K7  a future-dated heartbeat mtime read as fresh;
K8  a future blockTime trusted as fresh;
K9  a missing feed-gaps.json after prior evidence cleared the finding.
"""
import asyncio
import hashlib
import inspect
import json
import os
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from memehound import feedhealth
from memehound import pulsecheck
from memehound import tracker as tracker_mod
from memehound.app import App
from memehound.config import DEFAULTS, Section
from memehound.discovery_work import (
    DiscoveryNomination, DiscoveryWorkStore, NominationResult,
    is_solana_mint)
from memehound.feedgap import FeedGapStore, GapState
from memehound.maintenance import LatestMaintenanceWorker
from memehound.scanner import Scanner
from memehound.tracker import Tracker
from memehound.wallet_cursor_store import WalletCursorStore
from memehound.ws import WsFeed

WALLET = "DWGwotkVwBg3HFfCL9Yb3jnZwUtmoJVKZ2Bt5rerB674"
MINT = "7uZXvZyVtedt8yv7KovZhxW7pZ9DP5pqGryndyMjpump"
_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _mint(i: int) -> str:
    n = int.from_bytes(hashlib.sha256(str(i).encode()).digest(), "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _ALPHABET[r] + out
    assert is_solana_mint(out)
    return out


def _nom(i: int, src: str = "ag-alert") -> DiscoveryNomination:
    t = time.time()
    return DiscoveryNomination(mint=_mint(i), source=src, source_at=t,
                               received_at=t, kind="candidate")


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **f):
        self.rows.append({"stage": stage, "action": action, **f})

    def find(self, **kw):
        return [r for r in self.rows
                if all(r.get(k) == v for k, v in kw.items())]


def _cfg(path, **tracker_over):
    cfg = Section(deepcopy(DEFAULTS))
    cfg._d["data_dir"] = str(path)
    cfg.discovery._d.update(inbox_enabled=True, source_aware_enabled=True)
    cfg.tracker._d["max_event_age_s"] = 180
    cfg.tracker._d.update(tracker_over)
    return cfg


def _boom(*_a, **_k):
    raise OSError(5, "Input/output error")


# ------------------------------------------------------------------ K1

def test_k1_store_keeps_every_batch_across_a_sustained_disk_fault(tmp_path):
    """EIO on two consecutive batches: both must stay in memory (dirty)
    and land on disk once the disk heals and one more batch arrives."""
    path = tmp_path / "claims.json"
    store = DiscoveryWorkStore(path, max_items=100)
    store.nominate_many([_nom(0)])
    with patch.object(store, "_write_items", _boom):
        with pytest.raises(OSError):
            store.nominate_many([_nom(1)])
        assert store.get(_mint(1)) is not None and store.mutation_locked
        with pytest.raises(OSError):
            store.nominate_many([_nom(2), _nom(3)])       # second batch
        assert [m for m in (_mint(2), _mint(3)) if store.get(m) is None] == []
        # a batch that changes nothing still reports the pending fault
        with pytest.raises(OSError):
            store.nominate_many([])
    store.nominate_many([_nom(4)])                         # disk healed
    assert not store.mutation_locked
    fresh = DiscoveryWorkStore(path, max_items=100)
    assert sorted(fresh.snapshot()) == sorted(_mint(i) for i in range(5))


def test_k1_single_nominate_keeps_the_row_while_dirty(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "c.json", max_items=100)
    with patch.object(store, "_write_items", _boom):
        with pytest.raises(OSError):
            store.nominate(_nom(1))
        with pytest.raises(OSError):
            store.nominate(_nom(2))
    assert store.get(_mint(1)) is not None and store.get(_mint(2)) is not None


def test_k1_scanner_flush_retains_and_audits_per_coin(tmp_path):
    """The scanner's flush must not swallow the fault silently: the rows
    are retained by the store, each one gets an audit row, the counter
    moves, and no producer is acked."""
    aud = Aud()
    scanner = Scanner(_cfg(tmp_path), object(), audit=aud)
    acked = []
    scanner.ag_ack = lambda: acked.append("ag")
    now = time.time()
    with patch.object(scanner.discovery_work, "_write_items", _boom):
        staged = {_mint(1): {"sources": {"ag-alert"}, "parked": False},
                  _mint(2): {"sources": {"birth:bonk"}, "parked": False}}
        scanner._flush_staged_claims(staged, now)
        assert scanner.discovery_work.get(_mint(1)) is not None
        assert scanner.discovery_work.get(_mint(2)) is not None
        assert scanner.inbox_persist_failures == 1
        rows = aud.find(stage="radar", action="discovery-claim",
                        reason="inbox-persist-failed")
        assert sorted(r["mint"] for r in rows) == sorted([_mint(1), _mint(2)])
        assert all(r["decision"] == "retain" for r in rows)
        # second consecutive fault through the real drain path
        scanner.foreign_births = lambda: [(_mint(3), "moonshot")]
        assert scanner._drain_event_sources({}, now) is False
        assert scanner.discovery_work.get(_mint(3)) is not None
        assert scanner.inbox_persist_failures == 2
        assert acked == []
    # disk heals: the next drain persists everything, acks the producers
    scanner.foreign_births = lambda: [(_mint(4), "moonshot")]
    assert scanner._drain_event_sources({}, now) is True
    assert acked == ["ag"]
    fresh = DiscoveryWorkStore(scanner.discovery_work.path, max_items=100)
    assert sorted(fresh.snapshot()) == sorted(_mint(i) for i in (1, 2, 3, 4))


# ------------------------------------------------------------------ K2

class _MaintStub:
    """The App's maintenance seam over a scanner whose scan() hangs."""

    def __init__(self, max_wait, scan_interval=1.0):
        self.cfg = SimpleNamespace(
            scan_interval_s=scan_interval, scan_timeout_s=10.0,
            async_maintenance_enabled=True, maintenance_timeout_s=5.0,
            maintenance_snapshot_max_wait_s=max_wait,
            discovery=SimpleNamespace(incremental_wake_s=5.0,
                                      incremental_batch_mints=20,
                                      wake_enabled=True))
        self.scanner = SimpleNamespace(tokens={}, scans=0, last_scan_s=0.0,
                                       due_source_requested_at=lambda n: None)
        self.trader = SimpleNamespace(positions={})
        self.ranked = []
        self.sol = 150.0
        self.rows = []
        self.ran = []

        async def run_one(snapshot):
            self.ran.append((snapshot.epoch, time.monotonic()))
        self._maintenance_worker = LatestMaintenanceWorker(
            run_one, timeout_s=5.0)

    def log(self, m):
        self.rows.append(("log", m))

    def _write_runtime_audit(self, a, d, r, e):
        self.rows.append((a, d, r, e))

    _build_maintenance_snapshot = App._build_maintenance_snapshot
    _offer_maintenance = App._offer_maintenance
    _maintenance_cycle = None

    def __getattr__(self, name):          # the App seams under test
        if name.startswith("_maintenance_"):
            return getattr(App, name).__get__(self, type(self))
        raise AttributeError(name)


def test_k2_maintenance_keeps_its_own_clock_while_discovery_hangs():
    async def main():
        stub = _MaintStub(max_wait=0.3)
        stop = asyncio.Event()
        tasks = [asyncio.create_task(stub._maintenance_worker.run(stop)),
                 asyncio.create_task(stub._maintenance_clock_loop(stop))]
        # nobody offers a snapshot for 1.5s: discovery is hung in scan()
        await asyncio.sleep(1.5)
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return stub
    stub = asyncio.run(main())
    assert len(stub.ran) >= 3, stub.ran
    self_rows = [r for r in stub.rows if r[0] == "maintenance-self-clock"]
    assert self_rows and self_rows[0][1] == "offered"
    assert self_rows[0][2] == "no-snapshot-within-max-wait"
    assert self_rows[0][3]["max_wait_s"] == 0.3


def test_k2_self_clock_stays_quiet_while_discovery_offers_on_time():
    async def main():
        stub = _MaintStub(max_wait=0.6)
        stop = asyncio.Event()
        tasks = [asyncio.create_task(stub._maintenance_worker.run(stop)),
                 asyncio.create_task(stub._maintenance_clock_loop(stop))]
        for _ in range(6):                        # discovery offers every 0.2s
            await asyncio.sleep(0.2)
            await stub._offer_maintenance(
                stub._build_maintenance_snapshot(stub.sol))
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return stub
    stub = asyncio.run(main())
    assert not [r for r in stub.rows if r[0] == "maintenance-self-clock"]


def test_k2_knob_default_derives_scan_interval_and_zero_disables():
    stub = _MaintStub(max_wait=None, scan_interval=45.0)
    assert stub._maintenance_snapshot_max_wait_s() == 45.0
    stub.cfg.maintenance_snapshot_max_wait_s = 0
    assert stub._maintenance_snapshot_max_wait_s() == 0.0
    stub.cfg.maintenance_snapshot_max_wait_s = "junk"
    assert stub._maintenance_snapshot_max_wait_s() == 45.0
    assert "maintenance_snapshot_max_wait_s" in DEFAULTS
    src = inspect.getsource(App.watch)                # the daemon's task list
    assert "_maintenance_clock_loop" in src


def test_k2_self_clock_is_inert_under_serial_maintenance():
    async def main():
        stub = _MaintStub(max_wait=0.1)
        stub.cfg.async_maintenance_enabled = False
        stop = asyncio.Event()
        task = asyncio.create_task(stub._maintenance_clock_loop(stop))
        await asyncio.sleep(0.4)
        stop.set()
        await asyncio.wait_for(task, 2)
        return stub
    stub = asyncio.run(main())
    assert not [r for r in stub.rows if r[0] == "maintenance-self-clock"]


# ------------------------------------------------------------------ K3

def _torn_inbox(tmp_path, n=5, name="claims.json"):
    path = tmp_path / name
    store = DiscoveryWorkStore(path, max_items=100)
    store.nominate_many([_nom(i) for i in range(n)])
    data = path.read_bytes()
    path.write_bytes(data[:len(data) * 2 // 3])           # torn write
    return path


def test_k3_torn_inbox_is_quarantined_salvaged_and_rebuilt(tmp_path):
    path = _torn_inbox(tmp_path)
    store = DiscoveryWorkStore(path, max_items=100)
    health = store.health(now=time.time())
    assert health["load_error"] == ""                      # not locked
    assert not store.mutation_locked
    assert health["load_error_total"] >= 1
    assert health["salvaged_rows"] == store.pending_count >= 1
    assert health["salvaged_rows"] < 5                     # honest: partial
    assert health["quarantined"].startswith("claims.json.corrupt-")
    assert health["quarantined_at"] > 0
    corrupt = [p for p in tmp_path.iterdir()
               if p.name.startswith("claims.json.corrupt-")]
    assert len(corrupt) == 1 and corrupt[0].stat().st_size > 0
    assert store.nominate_many([_nom(200)]) == (NominationResult.NEW,)
    assert store.due(now=time.time() + 10, limit=10)
    fresh = DiscoveryWorkStore(path, max_items=100)        # restart again
    assert fresh.get(_mint(200)) is not None
    assert fresh.health(now=time.time())["quarantined"] == ""


def test_k3_read_fault_and_future_schema_still_lock(tmp_path):
    """Only corruption is quarantined: an unreadable disk or a newer
    schema is a human decision, never a silent rebuild."""
    path = tmp_path / "claims.json"
    path.write_text(json.dumps({"version": 3, "items": {}}))
    store = DiscoveryWorkStore(path, max_items=10)
    assert store.health(now=1.0)["load_error"] == "unsupported schema version"
    assert path.exists()


def test_k3_scanner_audits_the_quarantine(tmp_path):
    _torn_inbox(tmp_path, name="discovery-claims.json")
    aud = Aud()
    scanner = Scanner(_cfg(tmp_path), object(), audit=aud)
    rows = aud.find(stage="radar", action="discovery-inbox",
                    decision="quarantine")
    assert len(rows) == 1
    assert rows[0]["evidence"]["salvaged_rows"] == scanner.discovery_work.pending_count


def _ctx(tmp_path, active=None, baseline=None):
    return {"opts": pulsecheck.health_options(), "now": time.time(),
            "baseline": baseline if baseline is not None else {},
            "active": active or {}, "data_dir": str(tmp_path)}


def _inbox_doc(**over):
    inbox = {"max_items": 5000, "pending": 0, "due": 0, "parked": 0,
             "retrying": 0, "oldest_age_s": 0.0, "saturated": False,
             "optional_saturated": False, "acked_total": 1,
             "expired_total": 0, "shed_total": 0, "capacity_refused_total": 0,
             "accepted_total": 1, "resolved_total": 1, "refused_total": 0,
             "lost_total": 0, "load_error_total": 0,
             "persistence_dirty": False, "persistence_error": "",
             "load_error": "", "refusal_pending": 0,
             "refusal_totals_durable": True}
    inbox.update(over)
    return {"version": 1, "generated_at": time.time() - 5, "sources": {},
            "inbox": inbox}


@pytest.mark.parametrize("over", [
    {"load_error": "invalid JSON", "load_error_total": 1},
    {"persistence_error": "OSError: [Errno 5] Input/output error",
     "persistence_dirty": True},
    {"persistence_dirty": True},
])
def test_k3_pulse_alarms_on_a_locked_inbox(tmp_path, over):
    (tmp_path / pulsecheck.HEALTH_FILE).write_text(
        json.dumps(_inbox_doc(**over)))
    out = pulsecheck.check_inbox(_ctx(tmp_path))
    assert "discovery-inbox-locked" in out
    for value in over.values():
        if isinstance(value, str):
            assert value in out["discovery-inbox-locked"]
    # a torn health file carries the finding, never clears it
    (tmp_path / pulsecheck.HEALTH_FILE).write_text("{\"inbox\": ")
    carried = pulsecheck.check_inbox(_ctx(
        tmp_path, active={"discovery-inbox-locked": {"detail": "x"}}))
    assert carried == {"discovery-inbox-locked": "x"}


def test_k3_pulse_reports_a_rebuild_once(tmp_path):
    doc = _inbox_doc(quarantined="claims.json.corrupt-1", quarantined_at=5.0,
                     salvaged_rows=3, load_error_total=1)
    (tmp_path / pulsecheck.HEALTH_FILE).write_text(json.dumps(doc))
    baseline = {}
    out = pulsecheck.check_inbox(_ctx(tmp_path, baseline=baseline))
    assert "discovery-inbox-rebuilt" in out and "3" in out["discovery-inbox-rebuilt"]
    assert "discovery-inbox-locked" not in out
    assert pulsecheck.check_inbox(_ctx(tmp_path, baseline=baseline)) == {}


# ------------------------------------------------------------------ K4

class _Frames:
    def __init__(self, rows):
        self._rows = iter(rows)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return json.dumps(next(self._rows))
        except StopIteration:
            raise StopAsyncIteration


def test_k4_error_frames_do_not_count_as_liveness():
    got = []
    ws = WsFeed("https://x", lambda *a: got.append(a), lambda *_: None)
    ws.gap_feed = "wallet-ws"
    events = []
    ws.on_gap_open = lambda *a: events.append(("open", a[3]))
    ws.on_gap_reconnected = lambda *a: events.append(("reconnected", a[3]))
    ws.silent_gap_s = 10.0
    ws.want(WALLET, 0, 1)
    ws._note_connected()
    ws.req_wallet[1] = WALLET
    ws.req_generation[1] = 1
    frames = [{"jsonrpc": "2.0", "id": 1, "result": 77}]
    frames += [{"id": 9, "error": {"message": "x"}}] * 200
    asyncio.run(ws._recv(_Frames(frames), asyncio.Event()))
    live = ws.liveness(now_mono=ws.connected_mono + 30.0)
    assert live["last_frame_age_s"] < 30.0
    assert live["last_push_age_s"] == 30.0               # no data yet
    assert live["last_message_age_s"] == live["last_push_age_s"]
    assert ws.check_silence(now_mono=ws.connected_mono + 30.0) is True
    assert events == [("open", {"disconnected_at": ws.connected_at,
                                "disconnected_mono": ws.connected_mono,
                                "generation": 1, "silent": True})]
    push = {"jsonrpc": "2.0", "method": "logsNotification",
            "params": {"subscription": 77,
                       "result": {"value": {"signature": "S", "err": None,
                                            "logs": []}}}}
    asyncio.run(ws._recv(_Frames([push]), asyncio.Event()))
    assert events[-1][0] == "reconnected" and events[-1][1]["silent"] is True
    assert got == [(WALLET, "S", 1)]
    assert ws.liveness()["last_push_age_s"] < 1.0


def test_k4_pulse_and_health_file_use_the_push_age(tmp_path):
    from memehound import diagnostics
    src = inspect.getsource(diagnostics.write_discovery_health_snapshot)
    assert "last_push_age_s" in src and "last_frame_age_s" in src
    doc = _inbox_doc()
    doc["wallet_ws"] = {"connected": True, "notifications": 0,
                        "generation": 1, "bytes_in": 10,
                        "last_message_age_s": 1.0, "last_frame_age_s": 1.0,
                        "last_push_age_s": 5000.0}
    (tmp_path / pulsecheck.HEALTH_FILE).write_text(json.dumps(doc))
    out = pulsecheck.check_wallet_ws(_ctx(tmp_path))
    assert "wallet-ws-silent" in out and "push" in out["wallet-ws-silent"]


# ------------------------------------------------------------------ K5

class _Rpc:
    def __init__(self):
        self.txs = {}
        self.pages = {}

    async def transaction(self, sig):
        return self.txs.get(sig)

    async def signatures_page(self, addr, limit=20, before=None):
        return list(self.pages.get(addr, []))

    def unavailable(self, _m):
        return False


def _tx(wallet, mint, block_time, sol=1.0, qty=1000.0):
    d = {"transaction": {"message": {"accountKeys": [wallet, "other"]}},
         "meta": {"err": None, "fee": 5000,
                  "preBalances": [int(10e9), 0],
                  "postBalances": [int(10e9 - sol * 1e9), 0],
                  "preTokenBalances": [],
                  "postTokenBalances": [{"owner": wallet, "mint": mint,
                                         "uiTokenAmount": {"uiAmount": qty}}]}}
    if block_time is not None:
        d["blockTime"] = block_time
    return d


@pytest.fixture
def sol_price(monkeypatch):
    async def price():
        return 150.0
    monkeypatch.setattr(tracker_mod.S, "sol_price", price)


def test_k5_restart_does_not_replay_ws_processed_signatures(tmp_path,
                                                             sol_price):
    async def main():
        cfg = _cfg(tmp_path)
        rpc = _Rpc()
        now = time.time()
        path = os.path.join(str(tmp_path), "wallet-cursors.json")

        def mk():
            tr = Tracker(cfg, rpc, audit=Aud())
            tr.cursor_store = WalletCursorStore(path)
            tr.cursor_max_age_s = 21600
            got = []
            tr.listeners.append(lambda ev: got.append(ev.sig))
            return tr, got
        tr1, got1 = mk()
        tr1.track(WALLET, "manual", 0)
        gen = tr1._wallet_generation[WALLET]
        rpc.pages[WALLET] = [{"signature": "S0", "blockTime": now - 100,
                              "err": None}]
        await tr1.poll_wallet(WALLET)                       # baseline S0
        for sig, age in (("S1", 50), ("S2", 40)):
            rpc.txs[sig] = _tx(WALLET, MINT, now - age)
            await tr1.process_sig(WALLET, sig, gen, origin="ws")
        assert got1 == ["S1", "S2"]
        tr1.cursor_store.flush(force=True)                  # clean checkpoint
        # crash + restart
        tr2, got2 = mk()
        tr2.track(WALLET, "manual", 0)
        rpc.txs["S3"] = _tx(WALLET, MINT, now - 10)
        rpc.pages[WALLET] = [
            {"signature": "S3", "blockTime": now - 10, "err": None},
            {"signature": "S2", "blockTime": now - 40, "err": None},
            {"signature": "S1", "blockTime": now - 50, "err": None},
            {"signature": "S0", "blockTime": now - 100, "err": None}]
        await tr2.poll_wallet(WALLET)
        assert got2 == ["S3"], (got1, got2)
        assert tr2.cursor[WALLET] == "S3"
        # the restored window is released once the cursor moved past it
        assert WALLET not in tr2._seen_restored
        # the store bounds the window and keeps it beside the cursor row
        row = tr2.cursor_store.restore(WALLET)
        assert row["sig"] == "S3" and row["recent"][-1] == "S3"
    asyncio.run(main())


def test_k5_recent_window_is_bounded_and_survives_note(tmp_path):
    store = WalletCursorStore(str(tmp_path / "c.json"), flush_every_n=1,
                              flush_every_s=0.0, recent_max=4)
    for i in range(10):
        store.note_seen(WALLET, f"S{i}")
    # cold attack A-1 (2026-09-21): between two cursor commits EVERY
    # processed signature is kept (a restart must not re-emit any of
    # them); the bound applies once the cursor moves past them
    assert store.restore(WALLET)["recent"] == [f"S{i}" for i in range(10)]
    store.note(WALLET, "S9", generation=1)
    assert store.restore(WALLET)["recent"] == ["S6", "S7", "S8", "S9"]
    again = WalletCursorStore(str(tmp_path / "c.json"))
    assert again.restore(WALLET)["recent"] == ["S6", "S7", "S8", "S9"]
    store.forget(WALLET)
    assert store.restore(WALLET) is None
    # P4 (2026-09-10): default raised to the WS burst bound (was 32)
    assert DEFAULTS["recovery"]["wallet_seen_persist_n"] == 64
    assert "wallet_seen_persist_n" in inspect.getsource(App.__init__)


# ------------------------------------------------------------------ K6

def test_k6_baseline_poll_cannot_satisfy_gap_recovery(tmp_path, sol_price):
    async def main():
        cfg = _cfg(tmp_path)
        rpc = _Rpc()
        aud = Aud()
        now = time.time()
        tr = Tracker(cfg, rpc, audit=aud)
        got = []
        tr.listeners.append(lambda ev: got.append(ev.sig))
        tr.track(WALLET, "manual", 0)
        await asyncio.sleep(0.02)
        since = time.monotonic()
        await asyncio.sleep(0.02)
        behind = tr.wallets_behind(since)
        rpc.pages[WALLET] = [{"signature": "SX", "blockTime": now - 5,
                              "err": None}]              # in-gap, unfetched
        rpc.txs["SX"] = _tx(WALLET, MINT, now - 5)
        await tr.poll_wallet(WALLET)
        tr._wallet_polled_at[WALLET] = time.monotonic()   # as Tracker.run
        gs = FeedGapStore(os.path.join(str(tmp_path), "feed-gaps.json"))
        gap = gs.open_gap("wallet-ws", "wallet feed", at=now - 1,
                          disconnected_mono=since)
        gs.close_transport(gap.id)
        stub = SimpleNamespace(
            gapstore=gs, tracker=tr, audit=aud,
            _wallet_gap_watch={gap.id: {"since_mono": since,
                                        "behind": len(behind),
                                        "wallets": tuple(behind)}})
        App._sweep_wallet_gap_watch(stub, 21600.0)
        g = gs.get(gap.id)
        assert g.state is GapState.PARTIAL, g.state
        assert g.reason == "baseline-no-cursor"
        assert got == []
        rows = aud.find(stage="ingest", action="gap-watch",
                        reason="baseline-no-cursor")
        assert rows and rows[0]["evidence"]["wallets"] == [WALLET]
        assert stub._wallet_gap_watch == {}
        # a wallet that DID walk its cursor is not blamed
        assert tr.baseline_only((WALLET,), since) == [WALLET]
        rpc.pages[WALLET] = [{"signature": "SY", "blockTime": now - 1,
                              "err": None},
                             {"signature": "SX", "blockTime": now - 5,
                              "err": None}]
        rpc.txs["SY"] = _tx(WALLET, MINT, now - 1)
        await tr.poll_wallet(WALLET)
        assert tr.baseline_only((WALLET,), since) == []
    asyncio.run(main())


# ------------------------------------------------------------------ K7

def test_k7_future_dated_heartbeat_never_reads_ok(tmp_path):
    now = time.time()
    p = tmp_path / "watch.log"
    p.write_text("01:00:00 x\n")
    os.utime(p, (now + 3600, now + 3600))
    rows = {r["name"]: r for r in feedhealth.source_rows(str(tmp_path), now)}
    assert rows["daemon"]["state"] == "down"
    assert rows["daemon"]["skew_s"] == pytest.approx(3600, abs=5)
    assert rows["daemon"]["age_s"] is None
    assert feedhealth.worst_state(list(rows.values())) == "down"
    os.utime(p, (now + 30, now + 30))                    # inside tolerance
    rows = {r["name"]: r for r in feedhealth.source_rows(str(tmp_path), now)}
    assert rows["daemon"]["state"] == "ok" and "skew_s" not in rows["daemon"]
    assert feedhealth.CLOCK_SKEW_S == DEFAULTS["pulsecheck"]["clock_skew_s"]


def test_k7_launch_tape_future_stamp_is_not_fresh(tmp_path):
    now = time.time()
    p = tmp_path / "watch.log"
    stamp = time.strftime("%H:%M:%S", time.localtime(now + 120))
    p.write_text(f"{stamp} 🚀 launch: FAKE dev buy 0.00 SOL\n")
    os.utime(p, (now, now))
    age = feedhealth._launch_tape_age(str(tmp_path), now)
    assert age is None or age > feedhealth.LAUNCH_WARN_S
    rows = {r["name"]: r for r in feedhealth.source_rows(str(tmp_path), now)}
    assert rows["launch"]["state"] == "down"


# ------------------------------------------------------------------ K8

def test_k8_future_blocktime_is_age_unknown_and_stale(tmp_path, sol_price):
    async def main():
        aud = Aud()
        rpc = _Rpc()
        tr = Tracker(_cfg(tmp_path), rpc, audit=aud)
        tr.track(WALLET, "manual", priority=0)
        gen = tr._wallet_generation[WALLET]
        now = time.time()
        rpc.txs["future"] = _tx(WALLET, MINT, now + 3600)
        evs = await tr.process_sig(WALLET, "future", gen, origin="ws")
        assert evs and evs[0].stale is True
        rows = aud.find(stage="ingest", action="stale-event",
                        reason="future-blocktime")
        assert rows and rows[0]["evidence"]["lead_s"] == pytest.approx(3600, abs=5)
        rpc.txs["near"] = _tx(WALLET, MINT, now + 30)     # inside skew
        evs = await tr.process_sig(WALLET, "near", gen, origin="ws")
        assert evs and evs[0].stale is False
    asyncio.run(main())


# ------------------------------------------------------------------ K9

def test_k9_missing_gap_ledger_after_evidence_is_a_finding(tmp_path):
    active = {"feed-gap": {"detail": "unrecovered 0->1 (of 1 gaps on file)",
                           "probe": "feed-gaps"}}
    baseline = {"unrecovered_gaps": 1, "irrecoverable_total": 0}
    out = pulsecheck.check_feed_gaps(_ctx(tmp_path, active=active,
                                          baseline=baseline))
    assert out["feed-gap"] == active["feed-gap"]["detail"]
    assert "feed-gaps-missing" in out
    # prior baseline alone (no active finding) is still evidence
    out = pulsecheck.check_feed_gaps(_ctx(tmp_path, baseline=dict(baseline)))
    assert "feed-gaps-missing" in out and "feed-gap" not in out
    # never seen: monitoring off, nothing to say
    assert pulsecheck.check_feed_gaps(_ctx(tmp_path)) == {}
    # a valid ledger landing again clears it (no new growth)
    (tmp_path / pulsecheck.GAPS_FILE).write_text(json.dumps(
        {"v": 1, "gaps": [{"state": "open"}], "irrecoverable_total": 0}))
    assert pulsecheck.check_feed_gaps(_ctx(tmp_path, active=active,
                                           baseline=dict(baseline))) == {}
