"""Category 1 residual gaps (codex review 2026-09-09, fixed 2026-09-10).

Each test is an attack on the real classes, not a unit of the fix:
R1  producer obligations outlive an inbox-only write failure;
R2  a poll that did not complete is not "polled" and cannot recover a gap;
R3  a missing health file after prior evidence is a finding, not "off";
R4  the daemon's exit is bounded even with a thread stuck in the resolver.
"""
import asyncio
import inspect
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from memehound import pulsecheck as pc_mod
from memehound.agbook import AgNominator
from memehound.app import App, _run_daemon_loop
from memehound.config import DEFAULTS, Section
from memehound.discovery_work import DiscoveryWorkStore
from memehound.feedgap import FeedGapStore, GapState
from memehound.kolbook import KolBook
from memehound.pulsecheck import health_options, run_health_checks
from memehound.rpc import Rpc
from memehound.scanner import Scanner
from memehound.tracker import Tracker

MINT = "So11111111111111111111111111111111111111112"
MINT2 = "So11111111111111111111111111111111111111113"


def _cfg(path):
    cfg = Section(deepcopy(DEFAULTS))
    cfg._d["data_dir"] = str(path)
    cfg.discovery._d.update(inbox_enabled=True, source_aware_enabled=True)
    return cfg


def _ag(path, *mints):
    """A nominator armed at EOF, then one fresh alert per mint appended."""
    file = path / "alerts.jsonl"
    file.touch()
    p = AgNominator(file)
    assert p.mints() == []
    with file.open("a") as fh:
        for mint in mints:
            fh.write(json.dumps({"mint": mint, "t": time.time(),
                                 "alert_type": "kyc_freshy_buy"}) + "\n")
    return p, (lambda: AgNominator(file).mints())


def _kol(path, *mints):
    p = KolBook(str(path / "events.db"), str(path))
    for mint in mints:
        p._note_wave(mint, "first", time.time())
        p._note_wave(mint, "second", time.time())
    return p, (lambda: KolBook(str(path / "events.db"),
                               str(path)).wave_mints())


def _durable(scanner, mint):
    return DiscoveryWorkStore(scanner.discovery_work.path,
                              max_items=1000).get(mint) is not None


# ----------------------------------------------------------------- R1 (1B)

@pytest.mark.parametrize("kind", ["ag", "kol"])
def test_producer_obligation_survives_inbox_only_write_failure(tmp_path,
                                                               kind):
    """Producer persistence succeeded, inbox persistence failed, process
    died before the dirty retry: a fresh producer from disk must still
    hand over the same work, once."""
    producer, fresh = (_ag if kind == "ag" else _kol)(tmp_path, MINT)
    scanner = Scanner(_cfg(tmp_path), object())
    if kind == "ag":
        scanner.ag_nominate, scanner.ag_ack = producer.mints, producer.ack
    else:
        scanner.x_wave, scanner.x_wave_ack = (producer.wave_mints,
                                              producer.wave_ack)
    with patch.object(scanner.discovery_work, "_write_items",
                      side_effect=OSError("inbox-only")):
        ok = scanner._drain_event_sources({}, time.time())
    assert ok is False
    assert scanner.discovery_work.get(MINT) is not None   # old RAM keeps it
    assert not _durable(scanner, MINT)
    assert fresh() == [MINT]                              # the attack
    assert fresh() == [MINT]           # still owed: nobody acked it
    # the old process retries and succeeds: the producer is then released
    ok = scanner._drain_event_sources({}, time.time())
    assert ok is True and _durable(scanner, MINT)
    assert fresh() == []


@pytest.mark.parametrize("kind", ["ag", "kol"])
def test_durable_inbox_handoff_releases_the_producer(tmp_path, kind):
    producer, fresh = (_ag if kind == "ag" else _kol)(tmp_path, MINT)
    scanner = Scanner(_cfg(tmp_path), object())
    if kind == "ag":
        scanner.ag_nominate, scanner.ag_ack = producer.mints, producer.ack
    else:
        scanner.x_wave, scanner.x_wave_ack = (producer.wave_mints,
                                              producer.wave_ack)
    assert scanner._drain_event_sources({}, time.time()) is True
    assert _durable(scanner, MINT)
    assert fresh() == []                       # acked: gone from disk


def test_ag_empty_poll_never_checkpoints_past_an_unacked_batch(tmp_path):
    p, fresh = _ag(tmp_path, MINT)
    assert p.mints() == [MINT]                 # returned, not acked
    assert p.mints() == []                     # nothing new: no checkpoint
    assert fresh() == [MINT]                   # cursor still before MINT
    p.ack()
    assert fresh() == []


def test_kol_unacked_wave_is_replayed_once_and_history_stays_excluded(
        tmp_path):
    p, fresh = _kol(tmp_path, MINT)
    assert p.wave_mints() == [MINT]
    assert p.wave_mints() == []                # old process never re-offers
    again = KolBook(str(tmp_path / "events.db"), str(tmp_path))
    assert again.wave_mints() == [MINT]        # replayed from disk, once
    again.wave_ack()
    assert fresh() == []
    # bounded replay: a wave older than the window is history
    old = KolBook(str(tmp_path / "old.db"), str(tmp_path / "old"))
    old._note_wave(MINT2, "a", time.time() - 40 * 60)
    old._note_wave(MINT2, "b", time.time() - 31 * 60)
    assert old.wave_mints() == [MINT2]         # drained, never acked
    assert KolBook(str(tmp_path / "old.db"),
                   str(tmp_path / "old")).wave_mints() == []


def test_app_wires_both_acks():
    src = inspect.getsource(App.watch)
    assert "scanner.x_wave_ack = self.kolbook.wave_ack" in src
    assert "scanner.ag_ack = " in src


# ----------------------------------------------------------------- R2 (1D)

def _gap_world(path, rpc):
    cfg = Section(deepcopy(DEFAULTS))
    cfg._d["data_dir"] = str(path)
    tracker = Tracker(cfg, rpc)
    tracker.track("W")
    tracker.cursor["W"] = "OLD"
    boundary = time.monotonic()
    store = FeedGapStore(str(path / "gaps.json"))
    gap = store.open_gap("wallet-ws", "primary", disconnected_mono=boundary)
    store.close_transport(gap.id)
    rows = []
    app = SimpleNamespace(
        tracker=tracker, gapstore=store,
        audit=SimpleNamespace(write=lambda *a, **k: rows.append((a, k))),
        _wallet_gap_watch={gap.id: {"since_mono": boundary, "behind": 1,
                                    "wallets": ("W",)}})
    return tracker, store, gap, app, rows


async def _one_poll(tracker, post_json):
    stop = asyncio.Event()
    actual = tracker.poll_wallet

    async def one(wallet):
        try:
            return await actual(wallet)
        finally:
            stop.set()
    tracker.poll_wallet = one
    tracker.poll_pace = lambda *_: 0.001
    with patch("memehound.rpc.HTTP.post_json", post_json):
        await tracker.run(stop)


@pytest.mark.parametrize("mode", ["circuit-open", "rpc-error"])
def test_failed_poll_is_not_polled_and_cannot_recover_the_gap(tmp_path,
                                                              mode):
    rpc = Rpc("http://offline.invalid")
    if mode == "circuit-open":
        rpc._method_down["getSignaturesForAddress"] = time.time() + 600
        net = AsyncMock(side_effect=AssertionError("network forbidden"))
    else:
        net = AsyncMock(return_value={"jsonrpc": "2.0", "id": 1, "error": {
            "code": -32000, "message": "node behind"}})
    tracker, store, gap, app, rows = _gap_world(tmp_path, rpc)
    asyncio.run(_one_poll(tracker, net))
    assert tracker.cursor["W"] == "OLD"
    assert "W" not in tracker._wallet_polled_at        # not a completed poll
    pending = tracker.replay_pending(["W"])
    assert pending["W"]["incomplete"] == (
        "rpc-unavailable" if mode == "circuit-open" else "rpc-error")
    App._sweep_wallet_gap_watch(app, 21600)
    assert store.get(gap.id).state is GapState.RECOVERY_PENDING
    assert gap.id in app._wallet_gap_watch
    (row,) = [k for a, k in rows if k.get("reason") == "replay-incomplete"]
    assert "W" in row["evidence"]["pending"]
    assert row["evidence"]["wallets_behind"] == 1


def test_verified_empty_page_is_not_recovery_until_the_cursor_commits(
        tmp_path):
    """Rewritten for audit 2026-09-21 finding 1D (it was
    test_verified_empty_page_still_recovers). For a wallet that HAS a
    cursor, an empty page is proof the provider showed nothing, not
    proof the span behind the cursor was replayed: the poll completes,
    nothing is pending, and the gap must stay pending until the cursor
    commits. The next page that reaches the cursor commits it, and only
    then is the gap recovered."""
    rpc = Rpc("http://offline.invalid")
    net = AsyncMock(return_value={"jsonrpc": "2.0", "id": 1, "result": []})
    tracker, store, gap, app, rows = _gap_world(tmp_path, rpc)
    asyncio.run(_one_poll(tracker, net))
    assert net.await_count == 1
    assert "W" in tracker._wallet_polled_at
    assert tracker.replay_pending(["W"]) == {}
    assert tracker.cursor["W"] == "OLD"
    App._sweep_wallet_gap_watch(app, 21600)
    assert store.get(gap.id).state is GapState.RECOVERY_PENDING
    assert gap.id in app._wallet_gap_watch
    (row,) = [k for a, k in rows if k.get("reason") == "replay-incomplete"]
    assert row["evidence"]["cursor_uncommitted"] == ["W"]
    # the head page now reaches the cursor: it commits (not a baseline)
    tracker.poll_wallet = Tracker.poll_wallet.__get__(tracker)
    head = AsyncMock(return_value={"jsonrpc": "2.0", "id": 1, "result": [
        {"signature": "OLD", "blockTime": 1, "err": None}]})
    asyncio.run(_one_poll(tracker, head))
    assert tracker.cursor_uncommitted(["W"], app._wallet_gap_watch[gap.id][
        "since_mono"]) == []
    App._sweep_wallet_gap_watch(app, 21600)
    assert store.get(gap.id).state is GapState.RECOVERED


def test_incomplete_mark_clears_when_a_later_poll_completes(tmp_path):
    rpc = Rpc("http://offline.invalid")
    tracker, store, gap, app, rows = _gap_world(tmp_path, rpc)
    bad = AsyncMock(return_value={"jsonrpc": "2.0", "id": 1,
                                 "error": {"code": -32000, "message": "x"}})
    asyncio.run(_one_poll(tracker, bad))
    assert tracker.replay_pending(["W"])["W"]["incomplete"] == "rpc-error"
    good = AsyncMock(return_value={"jsonrpc": "2.0", "id": 1, "result": []})
    tracker.poll_wallet = Tracker.poll_wallet.__get__(tracker)
    asyncio.run(_one_poll(tracker, good))
    assert tracker.replay_pending(["W"]) == {}
    tracker.untrack("W")
    assert "W" not in tracker._poll_incomplete


def test_legacy_stub_rpc_without_signatures_page_still_polls(tmp_path):
    """Test doubles that only implement signatures() keep working: a list
    from them is a completed poll (nothing can prove otherwise)."""
    class Stub:
        async def signatures(self, addr, **kw):
            return []
    tracker, store, gap, app, rows = _gap_world(tmp_path, Stub())
    asyncio.run(_one_poll(tracker, AsyncMock()))
    assert "W" in tracker._wallet_polled_at
    assert tracker.replay_pending(["W"]) == {}


# ----------------------------------------------------------------- R3 (1E)

def _runner(argv, **kwargs):
    return subprocess.CompletedProcess(argv, 0, "", "")


def _quiet(monkeypatch):
    monkeypatch.setattr(pc_mod, "_free_gb", lambda path: 500.0)
    monkeypatch.setattr(pc_mod, "_rss_gb", lambda pid: 0.1)


def test_missing_health_file_after_a_finding_carries_it(tmp_path,
                                                        monkeypatch):
    _quiet(monkeypatch)
    now = time.time()
    path = tmp_path / "discovery-health.json"
    path.write_text(json.dumps({"generated_at": now, "sources": {
        "dex-lists": {"failures": 9, "last_success_at": now - 3600}}}))
    state, opts = {}, health_options(enabled=True)
    r1 = run_health_checks(str(tmp_path), now=now, runner=_runner,
                           state=state, opts=opts)
    assert "discovery-source-stale" in r1["findings"]
    path.unlink()
    r2 = run_health_checks(str(tmp_path), now=now + 60, runner=_runner,
                           state=state, opts=opts)
    assert "discovery-health-missing" in r2["findings"]
    assert "discovery-source-stale" in r2["findings"]      # carried
    assert r2["cleared"] == []
    assert r2["new"] == ["discovery-health-missing"]
    assert state["health"]["active"]["discovery-source-stale"]["since"] == now
    # the alarm persists while the file stays missing; a valid, healthy
    # snapshot is the only thing that clears it
    r3 = run_health_checks(str(tmp_path), now=now + 120, runner=_runner,
                           state=state, opts=opts)
    assert "discovery-source-stale" in r3["findings"]
    path.write_text(json.dumps({"generated_at": now + 180, "sources": {
        "dex-lists": {"failures": 0, "last_success_at": now + 170,
                      "last_attempt_at": now + 170}}}))
    r4 = run_health_checks(str(tmp_path), now=now + 180, runner=_runner,
                           state=state, opts=opts)
    assert r4["findings"] == {}
    assert r4["cleared"] == ["discovery-health-missing",
                             "discovery-source-stale"]


def test_missing_health_file_after_a_clean_read_is_a_finding(tmp_path,
                                                             monkeypatch):
    """No prior alarm, but the file was read once: losing it is lost
    evidence, not a disabled feature."""
    _quiet(monkeypatch)
    now = time.time()
    path = tmp_path / "discovery-health.json"
    path.write_text(json.dumps({"generated_at": now, "sources": {
        "dex-lists": {"failures": 0, "last_success_at": now - 5,
                      "last_attempt_at": now - 5}}}))
    state, opts = {}, health_options(enabled=True)
    assert run_health_checks(str(tmp_path), now=now, runner=_runner,
                             state=state, opts=opts)["findings"] == {}
    path.unlink()
    r2 = run_health_checks(str(tmp_path), now=now + 60, runner=_runner,
                           state=state, opts=opts)
    assert list(r2["findings"]) == ["discovery-health-missing"]


def test_missing_health_file_with_no_prior_evidence_is_disabled(tmp_path,
                                                                monkeypatch):
    _quiet(monkeypatch)
    state, opts = {}, health_options(enabled=True)
    r = run_health_checks(str(tmp_path), now=time.time(), runner=_runner,
                          state=state, opts=opts)
    assert r["findings"] == {} and r["cleared"] == [] and r["errors"] == {}
    assert "discovery-health-missing" not in r["findings"]


# ----------------------------------------------------------------- R4

def test_daemon_loop_does_not_wait_for_a_stuck_executor_thread():
    """A resolver lookup stuck in the default executor (what a dead
    upstream does to loop.getaddrinfo) must not hold the loop's teardown:
    asyncio.run() waits up to 300 s for it, then the interpreter joins it
    again with no bound."""
    release = threading.Event()

    async def body():
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, release.wait)     # "getaddrinfo"
        await asyncio.sleep(0.05)
        return 7

    t0 = time.monotonic()
    try:
        assert _run_daemon_loop(body(), executor_join_s=0.2) == 7
        assert time.monotonic() - t0 < 2.0
    finally:
        release.set()


# Drives the REAL process entry (run.py under __name__ == "__main__"): the
# bounded hard exit lives there, not in app.main() (which must return so an
# in-process pytest call survives -- tests/test_watch_lock.py).
HARNESS = textwrap.dedent("""
    import os, runpy, socket, sys, tempfile, time
    def gai(*a, **k):
        time.sleep(float(os.environ["HANG_S"]))
        raise socket.gaierror(-3, "no resolver")
    socket.getaddrinfo = gai
    run_py = os.path.join(os.environ["PYTHONPATH"], "run.py")
    tmp = tempfile.mkdtemp(prefix="stop-test-")
    os.chdir(tmp)
    sys.argv = ["run.py", "--config", os.path.join(tmp, "none.yaml"),
                "watch", "--headless"]
    print("READY", flush=True)
    runpy.run_path(run_py, run_name="__main__")
""")

# Same, but App.watch raises after parking a resolver lookup in the default
# executor: the exception path out of watch must print the traceback and
# take the same bounded exit (before the fix: 12.27 s, unbounded).
HARNESS_RAISE = textwrap.dedent("""
    import asyncio, os, runpy, socket, sys, tempfile, time
    def gai(*a, **k):
        time.sleep(float(os.environ["HANG_S"]))
        raise socket.gaierror(-3, "no resolver")
    socket.getaddrinfo = gai
    run_py = os.path.join(os.environ["PYTHONPATH"], "run.py")
    tmp = tempfile.mkdtemp(prefix="stop-test-")
    os.chdir(tmp)
    from memehound import app as app_mod
    async def boom(self, _minutes):
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, socket.getaddrinfo, "x.invalid", 443)
        await asyncio.sleep(0.2)
        raise RuntimeError("boom-from-watch")
    app_mod.App.watch = boom
    sys.argv = ["run.py", "--config", os.path.join(tmp, "none.yaml"),
                "watch", "--headless"]
    runpy.run_path(run_py, run_name="__main__")
""")


def test_real_daemon_exits_promptly_with_resolver_hung(tmp_path):
    """The 2026-09-09 23:52 stop: SIGTERM, 'state saved. bye.' one second
    later, SIGKILL at TimeoutStopSec=20 s because the exit waited on
    resolver threads. Now the process is gone well inside the unit's 20 s
    even though the resolver hangs for 60 s."""
    env = dict(os.environ, HANG_S="60", PYTHONUNBUFFERED="1",
               PYTHONPATH=os.getcwd())
    proc = subprocess.Popen([sys.executable, "-c", HARNESS], env=env,
                            cwd=str(tmp_path), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        time.sleep(4.0)                     # boot + first lookups hang
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=15)
        took = time.monotonic() - t0
    finally:
        if proc.poll() is None:
            proc.kill()
    assert "state saved. bye." in out, out[-2000:]
    assert proc.returncode == 0
    assert took < 10.0, took


def test_real_daemon_exception_out_of_watch_exits_promptly(tmp_path):
    """An exception escaping App.watch() prints its traceback and still
    takes the bounded exit from run.py; the interpreter's own exit would
    join the hung resolver thread for the full HANG_S."""
    env = dict(os.environ, HANG_S="60", PYTHONUNBUFFERED="1",
               PYTHONPATH=os.getcwd())
    t0 = time.monotonic()
    proc = subprocess.run([sys.executable, "-c", HARNESS_RAISE], env=env,
                          cwd=str(tmp_path), stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, timeout=30)
    took = time.monotonic() - t0
    assert "RuntimeError: boom-from-watch" in proc.stdout, proc.stdout[-2000:]
    assert proc.returncode == 1, proc.returncode
    assert took < 10.0, took


# ----------------------------------------------------- 1D (review 2026-09-22)
# A cursorless wallet's first poll is a BASELINE: "latest" committed, the
# span before it never fetched — no proof of replay. K6 already marked that
# partial when the baseline came AFTER the reconnect (the dispatch had seen
# the wallet behind and the sweep asked baseline_only about it). The same
# baseline DURING the outage stamped the wallet not-behind before the
# dispatch looked, nobody asked, and the sweep wrote RECOVERED. A baseline
# at or after the drop is no-proof either way.

_HEAD_PAGE = {"jsonrpc": "2.0", "id": 1, "result": [
    {"signature": "HEAD", "blockTime": 1, "err": None}]}


def _cursorless_gap_world(path):
    cfg = Section(deepcopy(DEFAULTS))
    cfg._d["data_dir"] = str(path)
    tracker = Tracker(cfg, Rpc("http://offline.invalid"))
    tracker.track("W")                       # no cursor: first poll baselines
    store = FeedGapStore(str(path / "gaps.json"))
    rows = []
    app = SimpleNamespace(
        tracker=tracker, gapstore=store,
        audit=SimpleNamespace(write=lambda *a, **k: rows.append((a, k))),
        _wallet_gap_watch={})
    return tracker, store, app, rows


def _dispatch_wallet_gap(app, gap, since):
    """The wallet-ws lines of App.watch's _dispatch_gap_recovery."""
    behind = app.tracker.wallets_behind(float(since))
    app._wallet_gap_watch[gap.id] = {"since_mono": float(since),
                                     "behind": len(behind),
                                     "wallets": tuple(behind)}
    return behind


@pytest.mark.parametrize("when", ["during-outage", "after-reconnect"])
def test_first_baseline_at_or_after_the_drop_is_partial_either_way(
        tmp_path, when):
    tracker, store, app, rows = _cursorless_gap_world(tmp_path)
    time.sleep(0.01)
    since = time.monotonic()                                    # the drop
    gap = store.open_gap("wallet-ws", "primary", disconnected_mono=since)
    net = AsyncMock(return_value=_HEAD_PAGE)
    if when == "during-outage":
        asyncio.run(_one_poll(tracker, net))                    # baseline
        behind = _dispatch_wallet_gap(app, gap, since)          # reconnect
        store.close_transport(gap.id)
        assert behind == []              # baselined: nothing to catch up
    else:
        store.close_transport(gap.id)
        behind = _dispatch_wallet_gap(app, gap, since)          # reconnect
        assert behind == ["W"]
        asyncio.run(_one_poll(tracker, net))                    # baseline
    assert tracker.cursor["W"] == "HEAD"
    assert tracker.baseline_only(["W"], since) == ["W"]
    App._sweep_wallet_gap_watch(app, 21600)
    got = store.get(gap.id)
    assert got.state is GapState.PARTIAL, (when, got.state)
    assert got.reason == "baseline-no-cursor"
    (row,) = [k for a, k in rows if k.get("reason") == "baseline-no-cursor"]
    assert row["evidence"]["wallets"] == ["W"]
    assert gap.id not in app._wallet_gap_watch


def test_a_wallet_tracked_after_the_drop_baselines_without_owing_the_gap(
        tmp_path):
    """The fix must not turn every new wallet's first poll into a partial:
    a wallet tracked after the drop owes the gap nothing."""
    tracker, store, app, rows = _cursorless_gap_world(tmp_path)
    tracker.untrack("W")
    since = time.monotonic()
    gap = store.open_gap("wallet-ws", "primary", disconnected_mono=since)
    time.sleep(0.01)
    tracker.track("W")                                          # after
    asyncio.run(_one_poll(tracker, AsyncMock(return_value=_HEAD_PAGE)))
    store.close_transport(gap.id)
    assert _dispatch_wallet_gap(app, gap, since) == []
    App._sweep_wallet_gap_watch(app, 21600)
    assert store.get(gap.id).state is GapState.RECOVERED
