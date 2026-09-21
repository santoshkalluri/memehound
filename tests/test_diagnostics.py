import asyncio
import json
import os
from types import SimpleNamespace


def run(coro):
    return asyncio.run(coro)


def by_name(snapshot):
    return {row.name: row for row in snapshot.rows}


def test_redact_url_hides_query_and_path_secrets():
    from memehound.diagnostics import redact_url

    helius = redact_url("https://mainnet.helius-rpc.com/?api-key=SECRET123")
    alchemy = redact_url("https://solana-mainnet.g.alchemy.com/v2/SECRET123")

    assert "SECRET123" not in helius
    assert "SECRET123" not in alchemy
    assert "api-key=REDACTED" in helius
    assert alchemy.endswith("/v2/REDACTED")


def test_passive_snapshot_reports_stale_radar_and_local_files(cfg):
    from memehound.diagnostics import passive_snapshot

    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(os.path.join(cfg.data_dir, "tracked.json"), "w",
              encoding="utf-8") as f:
        json.dump({"W1": {}, "W2": {}}, f)
    with open(os.path.join(cfg.data_dir, "sensors.json"), "w",
              encoding="utf-8") as f:
        json.dump({"S1": {}}, f)
    with open(os.path.join(cfg.data_dir, "graded.json"), "w",
              encoding="utf-8") as f:
        json.dump({"G1": {}, "G2": {}, "G3": {}}, f)

    app = SimpleNamespace(tracker=SimpleNamespace(wallets={"W1": "copy"}))
    snapshot = passive_snapshot(
        cfg, app, {"t": 100.0, "scans": 7, "scan_s": 12.5}, now=400.0)
    rows = by_name(snapshot)

    assert rows["radar"].status == "WARN"
    assert "age 300s" in rows["radar"].detail
    assert rows["wallet files"].status == "OK"
    assert "copy 2" in rows["wallet files"].detail
    assert "sensors 1" in rows["wallet files"].detail
    assert "graded 3" in rows["wallet files"].detail
    assert rows["tracker"].status == "OK"
    assert "subscribed 1" in rows["tracker"].detail
    assert rows["disk"].status in {"OK", "WARN", "FAIL", "UNKNOWN"}


def test_active_probe_cache_respects_ttl_and_force(cfg, monkeypatch):
    from memehound.diagnostics import DiagnosticProbeCache

    calls = {"rpc": 0, "sol": 0}

    class FakeRpc:
        async def call(self, method, params):
            calls["rpc"] += 1
            assert method == "getSlot"
            assert params == []
            return 123

    async def sol_price():
        calls["sol"] += 1
        return 150.0

    monkeypatch.setattr("memehound.diagnostics.S.sol_price", sol_price)
    app = SimpleNamespace(rpc=FakeRpc())
    cache = DiagnosticProbeCache(ttl_s=60, timeout_s=0.05)

    first = run(cache.refresh(cfg, app, now=100.0))
    second = run(cache.refresh(cfg, app, now=120.0))
    third = run(cache.refresh(cfg, app, now=121.0, force=True))

    assert first is second
    assert calls == {"rpc": 2, "sol": 2}
    assert third is cache.rows


def test_active_probe_timeout_is_reported_as_fail(cfg, monkeypatch):
    from memehound.diagnostics import DiagnosticProbeCache

    class SlowRpc:
        async def call(self, method, params):
            await asyncio.sleep(0.05)
            return 123

    async def sol_price():
        return 0.0

    monkeypatch.setattr("memehound.diagnostics.S.sol_price", sol_price)
    app = SimpleNamespace(rpc=SlowRpc())
    cache = DiagnosticProbeCache(ttl_s=60, timeout_s=0.001)

    rows = run(cache.refresh(cfg, app, now=100.0))
    by_probe = {row.name: row for row in rows}

    assert by_probe["main rpc"].status == "FAIL"
    assert "timeout" in by_probe["main rpc"].detail


def test_diagnostics_panel_renders_rows():
    from rich.console import Console

    from memehound import ui
    from memehound.diagnostics import DiagnosticRow, DiagnosticSnapshot

    snapshot = DiagnosticSnapshot(
        generated_at=100.0,
        rows=[
            DiagnosticRow("providers", "main rpc", "OK", "slot 123", 12.4),
            DiagnosticRow("runtime", "radar", "WARN", "age 300s"),
        ],
    )
    console = Console(record=True, width=120)

    console.print(ui.diagnostics_panel(snapshot, wide=True))
    out = console.export_text()

    assert "main rpc" in out
    assert "slot 123" in out
    assert "radar" in out
    assert "WARN" in out


def test_dir_size_cached_within_ttl_recomputed_after(tmp_path):
    # walking the data dir was measured at ~2.2 s with 557k archived files
    # (2026-07-11) and used to run on every top render tick — the size row
    # must come from the TTL cache between walks
    from memehound import diagnostics as d

    (tmp_path / "a.bin").write_bytes(b"x" * 100)
    assert d._dir_size(str(tmp_path), now=1000.0) == 100

    (tmp_path / "b.bin").write_bytes(b"y" * 50)
    # inside the TTL: served from cache, no re-walk
    assert d._dir_size(str(tmp_path), now=1000.0 + d._DIR_SIZE_TTL_S - 1) == 100
    # past the TTL: re-walked, new file counted
    assert d._dir_size(str(tmp_path), now=1000.0 + d._DIR_SIZE_TTL_S + 1) == 150


def test_gmgn_probe_details_attempt_and_invalid_when_unhealthy(tmp_path, cfg,
                                                               monkeypatch):
    """Category 1C: when the daemon feed is not ok the probe must say what
    IS happening — fresh attempts ending invalid — not just how old the
    last success is."""
    import json

    from memehound import diagnostics

    now = 20_000.0
    cfg._d["data_dir"] = str(tmp_path)
    cfg.gmgn._d["enabled"] = True
    (tmp_path / "gmgn-spent.json").write_text(json.dumps({
        "last_ok": now - 700,
        "last_attempt": now - 3,
        "last_invalid": now - 3,
        "consecutive_failures": 12,
        "last_outcome": "invalid",
    }))

    async def interactive_false_green():
        raise AssertionError("diagnostics must not probe the interactive PATH")

    monkeypatch.setattr("memehound.diagnostics.S._gmgn_config_ok",
                        interactive_false_green)
    row = run(diagnostics._probe_gmgn(cfg, timeout_s=0.1, now=now))

    assert row.status == "WARN"
    assert "12m" in row.detail          # last success age
    assert "attempt" in row.detail      # attempts are landing…
    assert "invalid" in row.detail      # …and ending invalid


def test_passive_snapshot_reports_discovery_source_ledger(cfg, monkeypatch):
    """The daemon's own dashboard shows the per-source attempt/success/
    invalid split for the discovery HTTP feeds."""
    import time as _time

    from memehound import sources as S
    from memehound.diagnostics import passive_snapshot
    from memehound.discovery_contract import SourceLedger, SourceOutcome

    ledger = SourceLedger()
    now = _time.time()
    ledger.note("dex-pairs", SourceOutcome.SUCCESS, at=now - 5)
    ledger.note("gecko-new_pools", SourceOutcome.INVALID, at=now - 3,
                error_code="malformed-body")
    ledger.note("gecko-new_pools", SourceOutcome.INVALID, at=now - 2,
                error_code="malformed-body")
    monkeypatch.setattr(S, "SOURCE_LEDGER", ledger)

    app = SimpleNamespace(tracker=SimpleNamespace(wallets={}))
    snapshot = passive_snapshot(cfg, app, {"t": now, "scans": 1,
                                           "scan_s": 1.0}, now=now)
    row = by_name(snapshot)["discovery feeds"]
    assert "dex-pairs" in row.detail
    assert "invalid" in row.detail
    assert "gecko-new_pools" in row.detail
    assert row.status == "WARN"         # a source is completing invalid


def test_passive_snapshot_discovery_row_absent_before_any_attempt(
        cfg, monkeypatch):
    from memehound import sources as S
    from memehound.diagnostics import passive_snapshot
    from memehound.discovery_contract import SourceLedger

    monkeypatch.setattr(S, "SOURCE_LEDGER", SourceLedger())
    app = SimpleNamespace(tracker=SimpleNamespace(wallets={}))
    snapshot = passive_snapshot(cfg, app, {"t": 100.0, "scans": 1,
                                           "scan_s": 1.0}, now=110.0)
    assert "discovery feeds" not in by_name(snapshot)



def test_passive_snapshot_reports_feed_gap_truth(cfg):
    from memehound.diagnostics import passive_snapshot
    from memehound.feedgap import FeedGapStore

    os.makedirs(cfg.data_dir, exist_ok=True)
    store = FeedGapStore(os.path.join(cfg.data_dir, "feed-gaps.json"))
    store.open_gap("tape", "tape2", at=350.0)
    pending = store.open_gap("wallet-ws", "primary", at=380.0)
    store.close_transport(pending.id, at=390.0)
    done = store.open_gap("pool", "primary", at=100.0)
    store.close_transport(done.id, at=101.0)
    store.mark_irrecoverable(done.id, reason="x")

    app = SimpleNamespace(tracker=SimpleNamespace(wallets={}))
    snapshot = passive_snapshot(
        cfg, app, {"t": 400.0, "scans": 1, "scan_s": 1.0}, now=400.0)
    row = by_name(snapshot)["feed gaps"]

    # connected=True can never hide recovery-pending: pending alone WARNs
    assert row.status == "WARN"
    assert "open 1" in row.detail
    assert "pending 1" in row.detail
    assert "oldest 50s" in row.detail
    assert "irrecoverable 1 (total 1)" in row.detail


def test_passive_snapshot_never_invents_feed_gap_health(cfg):
    from memehound.diagnostics import passive_snapshot

    os.makedirs(cfg.data_dir, exist_ok=True)
    app = SimpleNamespace(tracker=SimpleNamespace(wallets={}))
    snapshot = passive_snapshot(
        cfg, app, {"t": 400.0, "scans": 1, "scan_s": 1.0}, now=400.0)
    assert "feed gaps" not in by_name(snapshot)   # no ledger, no claims


def test_passive_snapshot_shard_row_shows_dead_shard_and_cursor_age(cfg):
    from memehound.diagnostics import passive_snapshot

    os.makedirs(cfg.data_dir, exist_ok=True)

    class Store:
        def stats(self, now=None):
            return {"rows": 5, "dirty": 0, "failed_flushes": 1,
                    "oldest_age_s": 42.0}

    app = SimpleNamespace(
        tracker=SimpleNamespace(wallets={}, cursor_store=Store()),
        tapefeed=SimpleNamespace(health=lambda: [
            {"shard": "helius-tape", "connected": True, "shedding": False,
             "wanted": 3, "assigned": 3, "uncovered": 0},
            {"shard": "tape2", "connected": False, "shedding": False,
             "wanted": 2, "assigned": 2, "uncovered": 2},
        ]))
    snapshot = passive_snapshot(
        cfg, app, {"t": 400.0, "scans": 1, "scan_s": 1.0}, now=400.0)
    row = by_name(snapshot)["feed shards"]

    assert row.status == "WARN"                   # one dead shard = warn
    assert "tape2 ✗" in row.detail
    assert "2 uncovered" in row.detail
    assert "helius-tape ✓" in row.detail
    assert "cursors 5" in row.detail
    assert "failed 1" in row.detail


def test_passive_snapshot_reports_discovery_fairness_truth(cfg):
    import json

    from memehound.diagnostics import passive_snapshot

    os.makedirs(cfg.data_dir, exist_ok=True)
    app = SimpleNamespace(tracker=SimpleNamespace(wallets={}))
    meta = {"t": 400.0, "scans": 1, "scan_s": 1.0}

    # no snapshot file: the row never invents health
    snapshot = passive_snapshot(cfg, app, meta, now=400.0)
    assert "discovery fairness" not in by_name(snapshot)

    path = os.path.join(cfg.data_dir, "discovery-fairness.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({
            "v": 1, "enforced": False,
            "lanes": {
                "background": {"queued": 40, "oldest_wait_s": 90.0,
                               "service_bound_s": 2000.0, "selected": 10,
                               "deferred": 30, "refused": 0, "shed": 0},
            }}, fh)
    snapshot = passive_snapshot(cfg, app, meta, now=400.0)
    row = by_name(snapshot)["discovery fairness"]
    assert row.status == "OK"
    assert "shadow" in row.detail
    assert "queued 40" in row.detail

    with open(path, "w", encoding="utf-8") as fh:
        json.dump({
            "v": 1, "enforced": True,
            "lanes": {
                "retry": {"queued": 12, "oldest_wait_s": 5000.0,
                          "service_bound_s": 2000.0, "selected": 4,
                          "deferred": 90, "refused": 2, "shed": 1},
            }}, fh)
    snapshot = passive_snapshot(cfg, app, meta, now=400.0)
    row = by_name(snapshot)["discovery fairness"]
    assert row.status == "WARN"                   # a lane past its bound
    assert "retry" in row.detail


# --------------------------------------------------------------------------
# Category 1B port: the daemon-authored discovery health snapshot. Written
# only while discovery.inbox_enabled; the passive reader trusts nothing it
# cannot validate.
# --------------------------------------------------------------------------

def _inbox_cfg(cfg):
    cfg._d["discovery"]["inbox_enabled"] = True
    return cfg


def _work_health(**overrides):
    health = {
        "pending": 3, "due": 2, "evaluation_pending": 1,
        "retrying": 2, "parked": 1, "oldest_age_s": 40.0,
        "acked_total": 7, "expired_total": 4,
        "capacity_refused_total": 5, "accepted_total": 9,
        "resolved_total": 6, "refused_total": 5, "lost_total": 1,
        "shed_total": 1, "load_error_total": 0, "policy_pending": 2,
        "saturated": False, "optional_saturated": False,
        "persistence_dirty": False, "persistence_error": "",
        "load_error": "",
    }
    health.update(overrides)
    return health


def test_discovery_health_distinguishes_attempt_success_and_failure_ages(
        cfg):
    from memehound.diagnostics import (
        discovery_health_rows,
        write_discovery_health_snapshot,
    )
    from memehound.discovery_schedule import SourceSchedule

    _inbox_cfg(cfg)
    schedule = SourceSchedule({"gmgn-market": 300.0})
    schedule.note_attempt("gmgn-market", 60.0)
    schedule.note_success("gmgn-market", 60.0)
    schedule.note_failure("gmgn-market", 90.0)
    schedule.note_attempt("gmgn-market", 98.0)

    class Work:
        max_items = 5000

        def health(self, *, now):
            assert now == 1_000.0
            return _work_health()

    scanner = SimpleNamespace(
        _source_schedule=schedule,
        _discovery_now=lambda: 100.0,
        discovery_work=Work(),
        provider_secret="DO-NOT-PUBLISH",
    )
    write_discovery_health_snapshot(
        cfg, scanner, now=1_000.0, monotonic_now=100.0)

    rows = {row.name: row for row in discovery_health_rows(
        cfg, now=1_000.0)}

    source = rows["discovery gmgn-market"]
    assert source.status == "WARN"
    assert "due in 298s" in source.detail
    assert "attempt 2s ago" in source.detail
    assert "success 40s ago" in source.detail
    assert "failure 10s ago (1)" in source.detail

    inbox = rows["discovery inbox"]
    assert inbox.status == "OK"
    assert inbox.detail == (
        "pending 3/5000, due 2, parked 1, retrying 2, oldest 40s; "
        "acked 7, expired 4, shed 1, capacity-refused 5; accepted 9, "
        "resolved 6, refused 5, lost 1, load-errors 0")
    with open(os.path.join(cfg.data_dir, "discovery-health.json"),
              encoding="utf-8") as fh:
        assert "DO-NOT-PUBLISH" not in fh.read()


def _snapshot_inbox(cfg, health):
    """Write the daemon snapshot from one health dict; return its inbox
    block and the raw file text."""
    from memehound.diagnostics import write_discovery_health_snapshot

    _inbox_cfg(cfg)

    class Work:
        max_items = 5000

        def health(self, *, now):
            return health

    scanner = SimpleNamespace(
        _source_schedule=None, _discovery_now=lambda: 100.0,
        discovery_work=Work())
    write_discovery_health_snapshot(
        cfg, scanner, now=1_000.0, monotonic_now=100.0)
    with open(os.path.join(cfg.data_dir, "discovery-health.json"),
              encoding="utf-8") as fh:
        raw = fh.read()
    return json.loads(raw)["inbox"], raw


def test_discovery_health_snapshot_relays_second_resolver_verbatim(cfg):
    """DiscoveryWorkStore.health() ships a second_resolver counter block;
    the snapshot must carry it byte-equal under inbox.second_resolver."""
    block = {"attempts": 7, "hits": 4, "misses": 3}
    inbox, raw = _snapshot_inbox(
        cfg, _work_health(second_resolver=dict(block)))
    assert inbox["second_resolver"] == block
    assert json.dumps(block, separators=(",", ":"), sort_keys=True) in raw


def test_discovery_health_snapshot_omits_absent_second_resolver(cfg):
    inbox, raw = _snapshot_inbox(cfg, _work_health())
    assert "second_resolver" not in inbox
    assert "second_resolver" not in raw


def test_discovery_health_snapshot_relays_second_resolver_as_data_only(
        cfg):
    """No type whitelist: the block comes from in-process counters, not a
    parsed file, so it is relayed as-is. A string lands as a JSON string —
    data, never a parsed structure or a dropped key."""
    inbox, _ = _snapshot_inbox(cfg, _work_health(
        second_resolver={"attempts": "7", "hits": 4, "misses": 3}))
    assert inbox["second_resolver"] == {"attempts": "7", "hits": 4,
                                        "misses": 3}
    assert isinstance(inbox["second_resolver"]["attempts"], str)


def test_discovery_health_snapshot_missing_corrupt_and_stale(cfg):
    from memehound.diagnostics import (
        DISCOVERY_HEALTH_FILE,
        discovery_health_rows,
        write_discovery_health_snapshot,
    )
    from memehound.discovery_schedule import SourceSchedule

    _inbox_cfg(cfg)
    missing = discovery_health_rows(cfg, now=1_000.0)
    assert [row.status for row in missing] == ["UNKNOWN"]
    assert "missing" in missing[0].detail

    os.makedirs(cfg.data_dir, exist_ok=True)
    path = os.path.join(cfg.data_dir, DISCOVERY_HEALTH_FILE)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{corrupt")
    corrupt = discovery_health_rows(cfg, now=1_000.0)
    assert [row.status for row in corrupt] == ["FAIL"]
    assert "corrupt" in corrupt[0].detail

    class Work:
        max_items = 5000

        def health(self, *, now):
            return _work_health()

    scanner = SimpleNamespace(
        _source_schedule=SourceSchedule({"gecko-lists": 30.0}),
        _discovery_now=lambda: 100.0,
        discovery_work=Work(),
    )
    write_discovery_health_snapshot(
        cfg, scanner, now=1_000.0, monotonic_now=100.0)
    fresh = discovery_health_rows(cfg, now=1_010.0)
    assert fresh[0].status == "OK"
    stale = discovery_health_rows(cfg, now=1_000.0 + 3 * 45 + 61)
    assert all(row.status in ("WARN", "FAIL") for row in stale)


def test_discovery_health_snapshot_rejects_future_and_impossible_state(
        cfg):
    from memehound.diagnostics import (
        DISCOVERY_HEALTH_FILE,
        discovery_health_rows,
    )

    _inbox_cfg(cfg)
    os.makedirs(cfg.data_dir, exist_ok=True)
    path = os.path.join(cfg.data_dir, DISCOVERY_HEALTH_FILE)

    def write(payload):
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

    base_inbox = _work_health()
    base_inbox["max_items"] = 5000

    # a snapshot from the future is a lie
    write({"version": 1, "generated_at": 99_999.0, "sources": {},
           "inbox": base_inbox})
    assert discovery_health_rows(cfg, now=1_000.0)[0].status == "FAIL"

    # more due work than pending work is impossible
    impossible = dict(base_inbox)
    impossible["due"] = impossible["pending"] + 1
    write({"version": 1, "generated_at": 900.0, "sources": {},
           "inbox": impossible})
    assert discovery_health_rows(cfg, now=1_000.0)[0].status == "FAIL"

    # parked beyond pending is impossible too (port addition)
    impossible = dict(base_inbox)
    impossible["parked"] = impossible["pending"] + 1
    write({"version": 1, "generated_at": 900.0, "sources": {},
           "inbox": impossible})
    assert discovery_health_rows(cfg, now=1_000.0)[0].status == "FAIL"


def test_disabled_inbox_health_ignores_dormant_snapshot(cfg):
    from memehound.diagnostics import (
        DISCOVERY_HEALTH_FILE,
        discovery_health_rows,
        write_discovery_health_snapshot,
    )

    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(os.path.join(cfg.data_dir, DISCOVERY_HEALTH_FILE), "w",
              encoding="utf-8") as fh:
        fh.write("{}")

    # flag off: no rows read, and the writer refuses to write
    assert discovery_health_rows(cfg, now=1_000.0) == []
    write_discovery_health_snapshot(
        cfg, SimpleNamespace(), now=1_000.0, monotonic_now=1.0)
    with open(os.path.join(cfg.data_dir, DISCOVERY_HEALTH_FILE),
              encoding="utf-8") as fh:
        assert fh.read() == "{}"


def test_passive_snapshot_shows_the_live_maintenance_phase(cfg):
    """Hang-hunt breadcrumb (2026-08-30): the health surface mirrors the
    CURRENT maintenance phase between lifecycle rows — visible live while
    an await hangs. No worker, no row: health is never invented."""
    from memehound.diagnostics import passive_snapshot
    from memehound.maintenance import MaintenancePhase

    os.makedirs(cfg.data_dir, exist_ok=True)
    meta = {"t": 400.0, "scans": 1, "scan_s": 1.0}
    bare = SimpleNamespace(tracker=SimpleNamespace(wallets={}))
    assert "maintenance" not in by_name(
        passive_snapshot(cfg, bare, meta, now=400.0))

    phase = MaintenancePhase()
    phase.enter("price-fill", "jup-price-batch")
    app = SimpleNamespace(
        tracker=SimpleNamespace(wallets={}),
        _maintenance_worker=SimpleNamespace(
            completed=0, timeouts=5, offered=6, errors=0),
        _maintenance_phase=phase)
    row = by_name(passive_snapshot(cfg, app, meta, now=400.0))["maintenance"]
    assert row.status == "WARN"                    # timeouts, zero dones
    assert "phase price-fill" in row.detail
    assert "jup-price-batch" in row.detail
    assert "timeouts 5" in row.detail

    app._maintenance_worker.completed = 4
    row = by_name(passive_snapshot(cfg, app, meta, now=400.0))["maintenance"]
    assert row.status == "OK"


def test_discovery_health_snapshot_carries_the_http_layer_block(
        cfg, monkeypatch):
    """2026-09-21 (audit record A): pulsecheck's HARD trading-dead probe
    judges "loop alive, market unreachable" from the daemon's own HTTP
    view — per-host time of the last response, rebuild count, requests
    still in flight. Numbers only, non-finite dropped, never invented."""
    import math
    import time
    from memehound import http as H
    from memehound.diagnostics import write_discovery_health_snapshot

    _inbox_cfg(cfg)
    h = H.Http()
    h.last_success_at = {"api.dexscreener.com": 990.0,
                         "lite-api.jup.ag": 995.5,
                         "bad-host": math.nan}
    h.rebuilds = 2
    h.last_rebuild_at = 980.0
    h.last_rebuild_reason = "100 phantom connections"
    monkeypatch.setattr(H, "HTTP", h)

    class Work:
        max_items = 5000

        def health(self, *, now):
            return _work_health()

    scanner = SimpleNamespace(
        _source_schedule=None, _discovery_now=lambda: 100.0,
        discovery_work=Work())
    write_discovery_health_snapshot(
        cfg, scanner, now=1_000.0, monotonic_now=100.0)
    with open(os.path.join(cfg.data_dir, "discovery-health.json"),
              encoding="utf-8") as fh:
        doc = json.load(fh)
    block = doc["http"]
    assert block["hosts"] == {"api.dexscreener.com": 990.0,
                              "lite-api.jup.ag": 995.5}
    assert block["last_success_at"] == 995.5
    assert block["rebuilds"] == 2
    assert block["last_rebuild_at"] == 980.0
    assert block["last_rebuild_reason"] == "100 phantom connections"
    assert block["inflight"] == 0 and block["phantoms"] == 0
    assert block["started_at"] <= time.time()

    # the layer cannot report: an empty block, not a guess
    class Broken:
        def health(self):
            raise RuntimeError("boom")
    monkeypatch.setattr(H, "HTTP", Broken())
    write_discovery_health_snapshot(
        cfg, scanner, now=1_000.0, monotonic_now=100.0)
    with open(os.path.join(cfg.data_dir, "discovery-health.json"),
              encoding="utf-8") as fh:
        assert json.load(fh)["http"] == {}
