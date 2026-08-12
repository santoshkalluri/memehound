"""Manifest-aware, read-only process-health checks."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from memehound.servicehealth import (
    AGBOOK_STATE_STALE_S,
    CIELO_HEARTBEAT_STALE_S,
    EXPORT_STALE_S,
    GMGN_BACKLOG_ROWS,
    GMGN_CURSOR_STALE_S,
    GMGN_ROW_STALE_S,
    GMGN_TELEGRAM_HEARTBEAT_STALE_S,
    GMGN_X_BRIDGE_STATUS_STALE_S,
    MAIN_RADAR_STALE_S,
    WALLETMINER_HEARTBEAT_STALE_S,
    WORK_PROBES,
    ServiceHealthMonitor,
    WorkProbeResult,
    evaluate_process,
    probe_dynamic_export,
    probe_file_heartbeat,
    probe_gmgn_bridge,
    probe_gmgn_collector,
)


NOW = 1_800_000_000.0


def _make_wallet_db(tmp_path: Path, *, received_at_ms: float | None = None,
                    row_count: int = 1, wallets: int = 1) -> Path:
    path = tmp_path / "wallets.db"
    con = sqlite3.connect(path)
    con.execute("create table wallet_trades (wallet text, received_at_ms integer)")
    received_at_ms = received_at_ms or NOW * 1000
    con.executemany(
        "insert into wallet_trades values (?, ?)",
        ((f"wallet-{i % wallets}", received_at_ms) for i in range(row_count)),
    )
    con.commit()
    con.close()
    return path


def _write_cursor(tmp_path: Path, *, rowid: int, at: float) -> Path:
    path = tmp_path / "cursor.json"
    path.write_text(json.dumps({"rowid": rowid, "at": at}))
    return path


def _unit(**overrides: str) -> dict[str, str]:
    unit = {
        "Id": "worker.service",
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "UnitFileState": "enabled",
        "NeedDaemonReload": "no",
        "NRestarts": "0",
        "Result": "success",
        "ExecMainStatus": "0",
        "MainPID": "123",
    }
    unit.update(overrides)
    return unit


@pytest.mark.parametrize("expected,unit,paired_timer,severity", [
    ("enabled", _unit(), False, "ok"),
    ("enabled", _unit(ActiveState="inactive", SubState="dead"), False,
     "fail"),
    ("disabled", _unit(ActiveState="inactive", SubState="dead",
                         UnitFileState="disabled"), False, "ok"),
    ("static", _unit(ActiveState="inactive", SubState="dead",
                       UnitFileState="static"), True, "ok"),
])
def test_manifest_process_expectations(expected, unit, paired_timer, severity):
    assert evaluate_process(
        expected, unit, paired_timer=paired_timer).severity == severity


@pytest.mark.parametrize("unit,kwargs,reason", [
    (_unit(ActiveState="failed", SubState="failed"), {}, "failed"),
    (_unit(ActiveState="activating", SubState="auto-restart"), {},
     "crash-looping"),
    (_unit(ExecMainStatus="1"), {}, "exit status 1"),
    (_unit(NeedDaemonReload="yes"), {}, "daemon-reload needed"),
    (_unit(NRestarts="3"), {"previous_restarts": 2}, "restarts grew"),
    (_unit(MainPID="0"), {}, "orphaned"),
    (None, {}, "missing"),
])
def test_process_required_unit_failures(unit, kwargs, reason):
    row = evaluate_process("enabled", unit, **kwargs)
    assert row.severity == "fail"
    assert reason in row.reason


def test_process_disabled_unit_warns_only_when_active():
    row = evaluate_process("disabled", _unit(UnitFileState="disabled"))

    assert row.severity == "warn"
    assert row.reason == "active but disabled"


@pytest.mark.parametrize("unit,kwargs,reason", [
    (_unit(UnitFileState="disabled"),
     {"drift_issues": ("content-drift",)}, "content-drift"),
    (_unit(UnitFileState="disabled", NeedDaemonReload="yes"), {},
     "daemon-reload needed"),
    (_unit(UnitFileState="disabled", ActiveState="failed",
           SubState="failed"), {}, "failed"),
    (_unit(UnitFileState="disabled", ActiveState="inactive",
           SubState="dead", ExecMainStatus="1"), {}, "exit status 1"),
    (_unit(UnitFileState="disabled", ActiveState="activating",
           SubState="auto-restart"), {}, "crash-looping"),
    (_unit(UnitFileState="disabled", NRestarts="3"),
     {"previous_restarts": 2}, "restarts grew"),
])
def test_process_disabled_unit_does_not_hide_failures(unit, kwargs, reason):
    row = evaluate_process("disabled", unit, **kwargs)

    assert row.severity == "fail"
    assert reason in row.reason


def test_process_static_manual_unit_is_healthy_when_inactive_after_success():
    row = evaluate_process(
        "static", _unit(ActiveState="inactive", SubState="dead",
                         UnitFileState="static"))

    assert row.severity == "ok"
    assert row.reason == "completed; no enabled timer"


def test_process_required_unit_fails_for_runtime_or_source_drift():
    row = evaluate_process("enabled", _unit(), drift_issues=(
        "content-drift", "daemon-reload-needed"))

    assert row.severity == "fail"
    assert "content-drift" in row.reason


def test_work_thresholds_are_derived_from_service_cadences():
    assert GMGN_ROW_STALE_S == 60.0       # 2s collector poll x 30
    assert GMGN_CURSOR_STALE_S == 30.0    # 3s bridge poll x 10
    assert GMGN_BACKLOG_ROWS == 100       # one fifth of its 500-row batch
    assert EXPORT_STALE_S == 180.0        # 60s v2 export cadence x 3
    assert AGBOOK_STATE_STALE_S == 180.0  # 60s sweep x 3
    assert CIELO_HEARTBEAT_STALE_S == 7200.0  # 30m refresh x 4
    assert GMGN_TELEGRAM_HEARTBEAT_STALE_S == 135.0  # 45s touch x 3
    assert GMGN_X_BRIDGE_STATUS_STALE_S == 30.0  # 5s scan x 6
    assert WALLETMINER_HEARTBEAT_STALE_S == 396.0  # 132s loop x 3
    assert MAIN_RADAR_STALE_S == 180.0  # 45s scan x 4


def test_running_collector_is_red_when_rows_are_stale(tmp_path):
    db = _make_wallet_db(
        tmp_path, received_at_ms=(NOW - 90) * 1000, row_count=3)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "fail"
    assert "last row" in result.reason
    assert result.last_output_at == NOW - 90


def test_collector_reports_fresh_row_and_recent_distinct_wallet_coverage(tmp_path):
    db = _make_wallet_db(
        tmp_path, received_at_ms=(NOW - 5) * 1000, row_count=6, wallets=3)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "ok"
    assert "3 wallets/5m" in result.reason
    assert result.last_output_at == NOW - 5


def test_collector_recent_coverage_query_is_bounded_to_latest_rows(tmp_path):
    db = _make_wallet_db(tmp_path, received_at_ms=(NOW - 5) * 1000,
                         row_count=5_001, wallets=5_001)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "ok"
    assert "5000 wallets/5m" in result.reason


@pytest.mark.parametrize("kind", ["missing", "empty"])
def test_collector_is_red_without_an_authoritative_row(tmp_path, kind):
    db = tmp_path / "wallets.db"
    if kind == "empty":
        _make_wallet_db(tmp_path, row_count=0)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "fail"
    assert kind in result.reason
    assert result.last_output_at is None


def test_bridge_cursor_backlog_is_red(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=500)
    state = _write_cursor(tmp_path, rowid=100, at=NOW)

    result = probe_gmgn_bridge(db, state, now=NOW)

    assert result.severity == "fail"
    assert "400 rows behind" in result.reason
    assert result.last_output_at == NOW


def test_bridge_is_green_when_cursor_is_caught_up_even_if_feed_is_quiet(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=12)
    state = _write_cursor(tmp_path, rowid=12, at=NOW - 600)

    result = probe_gmgn_bridge(db, state, now=NOW)

    assert result.severity == "ok"
    assert "caught up" in result.reason


def test_bridge_gives_new_work_a_fresh_grace_after_a_quiet_period(tmp_path):
    db = _make_wallet_db(
        tmp_path, row_count=12, received_at_ms=(NOW - 2) * 1000)
    state = _write_cursor(tmp_path, rowid=11, at=NOW - 600)

    result = probe_gmgn_bridge(db, state, now=NOW)

    assert result.severity == "ok"
    assert "1 rows behind; advancing" in result.reason


def test_bridge_is_red_when_pending_cursor_has_stopped_advancing(tmp_path):
    db = _make_wallet_db(
        tmp_path, row_count=12, received_at_ms=(NOW - 31) * 1000)
    state = _write_cursor(tmp_path, rowid=11, at=NOW - 600)

    result = probe_gmgn_bridge(db, state, now=NOW)

    assert result.severity == "fail"
    assert "cursor" in result.reason
    assert "31s old" in result.reason


def test_bridge_is_red_when_cursor_artifact_is_missing(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=12)

    result = probe_gmgn_bridge(db, tmp_path / "missing.json", now=NOW)

    assert result.severity == "fail"
    assert "cursor state missing" in result.reason


def test_bridge_rejects_cursor_ahead_of_collector(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=12)
    state = _write_cursor(tmp_path, rowid=13, at=NOW)

    result = probe_gmgn_bridge(db, state, now=NOW)

    assert result.severity == "fail"
    assert "1 rows ahead" in result.reason


def test_dynamic_export_is_visible_but_nonfatal_before_migration(tmp_path):
    export = tmp_path / "gmgn-track-wallets.txt"
    export.write_text("wallet-a\nwallet-b\n")
    os.utime(export, (NOW - EXPORT_STALE_S - 1,) * 2)

    result = probe_dynamic_export(export, now=NOW)

    assert result.severity == "warn"
    assert "2 wallets" in result.reason
    assert "static experiment" in result.reason


def test_missing_dynamic_export_is_nonfatal_before_migration(tmp_path):
    result = probe_dynamic_export(tmp_path / "missing.txt", now=NOW)

    assert result.severity == "warn"
    assert "missing" in result.reason


def test_fresh_dynamic_export_reports_readiness_without_claiming_it_is_live(tmp_path):
    export = tmp_path / "gmgn-track-wallets.txt"
    export.write_text("wallet-a\nwallet-b\n")
    os.utime(export, (NOW - 2,) * 2)

    result = probe_dynamic_export(export, now=NOW)

    assert result.severity == "warn"
    assert "ready" in result.reason
    assert "not collector input" in result.reason


def test_durable_heartbeat_uses_file_mtime_not_quiet_business_events(tmp_path):
    heartbeat = tmp_path / "status.json"
    heartbeat.write_text("{}")
    os.utime(heartbeat, (NOW - 31,) * 2)

    stale = probe_file_heartbeat(
        heartbeat, now=NOW, stale_s=30, label="scan heartbeat")
    fresh = probe_file_heartbeat(
        heartbeat, now=NOW, stale_s=31, label="scan heartbeat")

    assert stale.severity == "fail"
    assert "scan heartbeat 31s old" in stale.reason
    assert fresh.severity == "ok"


def test_main_service_probe_uses_radar_heartbeat_not_quiet_event_log(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "watch.log").write_text("a business event\n")
    os.utime(data / "watch.log", (NOW, NOW))

    result = WORK_PROBES["memehound.service"](tmp_path, NOW)

    assert result.severity == "fail"
    assert result.reason == "radar heartbeat missing"


def test_timer_produced_artifact_can_be_nonfatal_while_overdue(tmp_path):
    artifact = tmp_path / "timer-output.json"
    artifact.write_text("{}")
    os.utime(artifact, (NOW - 301,) * 2)

    result = probe_file_heartbeat(
        artifact, now=NOW, stale_s=300, label="timer artifact",
        stale_severity="warn")

    assert result.severity == "warn"
    assert "timer artifact 301s old" in result.reason


def test_work_probe_mapping_only_names_continuous_authoritative_contracts():
    assert set(WORK_PROBES) == {
        "gmgn-wallet.service",
        "memehound-agbook.service",
        "memehound-cielo-telegram-listener.service",
        "memehound-gmgn-telegram.service",
        "memehound-gmgn-wallet-bridge.service",
        "memehound-gmgn-x-bridge.service",
        "memehound-v2-bridge.service",
        "memehound-walletminer.service",
        "memehound.service",
    }


def _write_manifest(root: Path, units: list[dict[str, str]]) -> None:
    (root / "systemd").mkdir()
    for unit in units:
        (root / unit["source"]).write_text("[Service]\nExecStart=/bin/true\n")
    (root / "systemd/units-manifest.json").write_text(json.dumps({
        "version": 1,
        "units": units,
    }))


def _show_output(*units: dict[str, str]) -> str:
    return "\n\n".join(
        "\n".join(f"{key}={value}" for key, value in unit.items())
        for unit in units) + "\n"


class _Runner:
    def __init__(self, *outputs: str):
        self.outputs = list(outputs)
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(tuple(argv))
        return subprocess.CompletedProcess(
            argv, 0, self.outputs.pop(0), "")


def test_monitor_batches_manifest_units_parses_by_id_and_reports_drift(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    specs = [
        {"name": "worker.service", "source": "systemd/worker.service",
         "expected_state": "enabled"},
        {"name": "job.service", "source": "systemd/job.service",
         "expected_state": "static"},
        {"name": "job.timer", "source": "systemd/job.timer",
         "expected_state": "enabled"},
    ]
    _write_manifest(root, specs)
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "worker.service").write_text("[Service]\nExecStart=/bin/true\n")
    (installed / "job.service").write_text("outdated\n")
    (installed / "job.timer").write_text("[Service]\nExecStart=/bin/true\n")
    runner = _Runner(_show_output(
        _unit(Id="worker.service"),
        _unit(Id="job.service", ActiveState="inactive", SubState="dead",
              UnitFileState="static"),
        _unit(Id="job.timer", ActiveState="active", SubState="waiting",
              UnitFileState="enabled", MainPID="0"),
    ))

    snapshot = ServiceHealthMonitor(
        repo_root=root, unit_dir=installed, runner=runner).get(now=123.0)

    assert len(runner.calls) == 1
    assert runner.calls[0] == (
        "systemctl", "--user", "show", "worker.service", "job.service",
        "job.timer",
        "--property=Id,LoadState,ActiveState,SubState,UnitFileState,"
        "NeedDaemonReload,NRestarts,Result,ExecMainStatus,MainPID",
    )
    rows = {row.name: row for row in snapshot.rows}
    assert rows["worker.service"].severity == "ok"
    assert rows["job.service"].severity == "fail"
    assert "content-drift" in rows["job.service"].reason
    assert rows["job.timer"].severity == "ok"
    assert snapshot.checked_at == 123.0
    assert snapshot.ok is False
    assert snapshot.failures == (rows["job.service"],)
    assert "job.service" in snapshot.summary


def test_monitor_static_job_is_healthy_when_its_timer_is_waiting(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    specs = [
        {"name": "job.service", "source": "systemd/job.service",
         "expected_state": "static"},
        {"name": "job.timer", "source": "systemd/job.timer",
         "expected_state": "enabled"},
    ]
    _write_manifest(root, specs)
    installed = tmp_path / "installed"
    installed.mkdir()
    for spec in specs:
        (installed / spec["name"]).write_text(
            "[Service]\nExecStart=/bin/true\n")
    runner = _Runner(_show_output(
        _unit(Id="job.service", ActiveState="inactive", SubState="dead",
              UnitFileState="static"),
        _unit(Id="job.timer", ActiveState="active", SubState="waiting",
              UnitFileState="enabled", MainPID="0"),
    ))

    snapshot = ServiceHealthMonitor(
        repo_root=root, unit_dir=installed, runner=runner).get(now=123.0)

    assert snapshot.ok is True
    assert snapshot.summary == "SYSTEM OK"


def test_monitor_marks_restart_growth_on_second_read(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    specs = [{"name": "worker.service", "source": "systemd/worker.service",
              "expected_state": "enabled"}]
    _write_manifest(root, specs)
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "worker.service").write_text("[Service]\nExecStart=/bin/true\n")
    runner = _Runner(
        _show_output(_unit(Id="worker.service", NRestarts="2")),
        _show_output(_unit(Id="worker.service", NRestarts="3")),
    )
    monitor = ServiceHealthMonitor(repo_root=root, unit_dir=installed,
                                   runner=runner)

    assert monitor.get(now=1).ok is True
    row = monitor.get(now=2).rows[0]

    assert row.severity == "fail"
    assert "restarts grew from 2 to 3" in row.reason
    assert "work: n/a" in row.reason


def test_monitor_fails_running_service_when_its_work_probe_is_stale(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    specs = [{"name": "worker.service", "source": "systemd/worker.service",
              "expected_state": "enabled"}]
    _write_manifest(root, specs)
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "worker.service").write_text("[Service]\nExecStart=/bin/true\n")
    runner = _Runner(_show_output(_unit(Id="worker.service")))
    calls = []

    def stalled(repo_root, now):
        calls.append((repo_root, now))
        return WorkProbeResult(NOW - 90, "fail", "last row 90s old")

    row = ServiceHealthMonitor(
        repo_root=root, unit_dir=installed, runner=runner,
        work_probes={"worker.service": stalled}).get(now=NOW).rows[0]

    assert calls == [(root, NOW)]
    assert row.severity == "fail"
    assert row.last_output_at == NOW - 90
    assert row.reason == "running; last row 90s old"


def test_monitor_reports_work_na_without_claiming_semantic_health(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    specs = [{"name": "worker.service", "source": "systemd/worker.service",
              "expected_state": "enabled"}]
    _write_manifest(root, specs)
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "worker.service").write_text("[Service]\nExecStart=/bin/true\n")
    runner = _Runner(_show_output(_unit(Id="worker.service")))

    row = ServiceHealthMonitor(
        repo_root=root, unit_dir=installed, runner=runner,
        work_probes={}).get(now=NOW).rows[0]

    assert row.severity == "ok"
    assert row.reason == "running; work: n/a"
    assert row.last_output_at is None


def test_monitor_keeps_process_failure_when_work_probe_is_fresh(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    specs = [{"name": "worker.service", "source": "systemd/worker.service",
              "expected_state": "enabled"}]
    _write_manifest(root, specs)
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "worker.service").write_text("[Service]\nExecStart=/bin/true\n")
    runner = _Runner(_show_output(_unit(
        Id="worker.service", ActiveState="inactive", SubState="dead")))

    row = ServiceHealthMonitor(
        repo_root=root, unit_dir=installed, runner=runner,
        work_probes={"worker.service": lambda _root, _now: WorkProbeResult(
            NOW, "ok", "heartbeat 0s old")}).get(now=NOW).rows[0]

    assert row.severity == "fail"
    assert row.reason == "inactive (expected running); heartbeat 0s old"
