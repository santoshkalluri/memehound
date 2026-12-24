"""Manifest-aware, read-only process-health checks."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import threading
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
    probe_gmgn_x_bridge_status,
    probe_json_heartbeat,
)


NOW = 1_800_000_000.0


def _make_wallet_db(tmp_path: Path, *, received_at_ms: float | None = None,
                    row_count: int = 1, wallets: int = 1,
                    coverage_at_ms: float | None = None,
                    group_coverage_at_ms: float | None = None) -> Path:
    path = tmp_path / "wallets.db"
    con = sqlite3.connect(path)
    con.execute("create table wallet_trades (wallet text, received_at_ms integer)")
    received_at_ms = received_at_ms or NOW * 1000
    con.executemany(
        "insert into wallet_trades values (?, ?)",
        ((f"wallet-{i % wallets}", received_at_ms) for i in range(row_count)),
    )
    if coverage_at_ms is not None:
        con.executescript("""
            create table wallet_coverage (
              wallet text primary key, group_id text not null,
              last_successful_request_ms integer not null);
            create table collector_groups (
              group_id text primary key,
              last_successful_coverage_ms integer, last_error text);
        """)
        group_at = (coverage_at_ms if group_coverage_at_ms is None
                    else group_coverage_at_ms)
        con.execute("insert into collector_groups values (?, ?, NULL)",
                    ("group-1", group_at))
        con.executemany(
            "insert into wallet_coverage values (?, ?, ?)",
            ((f"covered-{i}", "group-1", coverage_at_ms)
             for i in range(wallets)),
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


@pytest.mark.parametrize("unit,paired_timer", [
    (_unit(), False),
    (_unit(UnitFileState="disabled", ActiveState="inactive",
           SubState="dead", MainPID="0"), False),
    (_unit(UnitFileState="disabled"), False),
    (_unit(UnitFileState="static", ActiveState="inactive",
           SubState="dead", MainPID="0"), True),
    (_unit(Id="worker.timer", SubState="waiting", MainPID="0"), False),
    (None, False),
    (_unit(LoadState="not-found", UnitFileState=""), False),
])
def test_process_opt_in_respects_owner_installation_choice(unit, paired_timer):
    row = evaluate_process("opt-in", unit, paired_timer=paired_timer)

    assert row.severity == "ok"
    assert row.expected == "opt-in"


@pytest.mark.parametrize("unit,kwargs,reason", [
    (_unit(ActiveState="failed", SubState="failed"), {}, "failed"),
    (_unit(ActiveState="activating", SubState="auto-restart"), {},
     "crash-looping"),
    (_unit(ActiveState="inactive", SubState="dead", MainPID="0"), {},
     "expected running"),
    (_unit(UnitFileState="disabled", ExecMainStatus="1"), {},
     "exit status 1"),
    (_unit(UnitFileState="disabled", MainPID="0"), {}, "orphaned"),
    (_unit(NeedDaemonReload="yes"), {}, "daemon-reload needed"),
    (_unit(NRestarts="3"), {"previous_restarts": 2}, "restarts grew"),
    (_unit(), {"drift_issues": ("content-drift",)}, "content-drift"),
    (None, {"drift_issues": ("source-missing",)}, "missing"),
    (_unit(LoadState="error"), {}, "missing"),
    (_unit(UnitFileState="masked"), {}, "unit-file state masked"),
])
def test_process_opt_in_keeps_real_failure_checks(unit, kwargs, reason):
    row = evaluate_process("opt-in", unit, **kwargs)

    assert row.severity == "fail"
    assert reason in row.reason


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


def test_running_collector_is_red_when_wallet_coverage_is_stale(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=0, wallets=3,
                         coverage_at_ms=(NOW - 90) * 1000)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "fail"
    assert "oldest coverage" in result.reason
    assert result.last_output_at == NOW - 90


def test_collector_is_green_when_quiet_wallets_were_successfully_covered(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=0, wallets=3,
                         coverage_at_ms=(NOW - 5) * 1000)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "ok"
    assert "3 wallets/1 groups covered" in result.reason
    assert result.last_output_at == NOW - 5


def test_collector_ignores_retired_adaptive_split_parent(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=0, wallets=3,
                         coverage_at_ms=(NOW - 5) * 1000)
    con = sqlite3.connect(db)
    con.execute(
        "insert into collector_groups values (?, NULL, ?)",
        ("retired-parent", "split:http_status:504"),
    )
    con.commit()
    con.close()

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "ok"
    assert "3 wallets/1 groups covered" in result.reason


def test_collector_probe_uses_exact_export_not_removed_history(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=0, wallets=2,
                         coverage_at_ms=(NOW - 5) * 1000)
    con = sqlite3.connect(db)
    con.execute(
        "insert into wallet_coverage values (?, ?, ?)",
        ("removed", "group-1", (NOW - 3600) * 1000),
    )
    con.commit()
    con.close()
    export = tmp_path / "watch.txt"
    export.write_text("covered-0\ncovered-1\n")

    result = probe_gmgn_collector(db, now=NOW, watch_path=export)

    assert result.severity == "ok"
    assert "2 wallets/1 groups covered" in result.reason


def test_collector_probe_fails_when_export_wallet_is_not_covered(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=0, wallets=1,
                         coverage_at_ms=(NOW - 5) * 1000)
    export = tmp_path / "watch.txt"
    export.write_text("covered-0\nmissing\n")

    result = probe_gmgn_collector(db, now=NOW, watch_path=export)

    assert result.severity == "fail"
    assert "missing 1 export wallets" in result.reason


def test_collector_fails_when_one_wallet_coverage_is_stale(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=0, wallets=3,
                         coverage_at_ms=(NOW - 5) * 1000)
    con = sqlite3.connect(db)
    con.execute("update wallet_coverage set last_successful_request_ms=? "
                "where wallet='covered-0'", ((NOW - 90) * 1000,))
    con.commit()
    con.close()

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "fail"
    assert "oldest coverage 90s old" in result.reason


def test_collector_fails_when_group_coverage_is_stale(tmp_path):
    db = _make_wallet_db(
        tmp_path, row_count=0, wallets=3,
        coverage_at_ms=(NOW - 5) * 1000,
        group_coverage_at_ms=(NOW - 90) * 1000)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "fail"
    assert "oldest coverage 90s old" in result.reason


def test_collector_old_schema_warns_that_coverage_is_unavailable(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=20,
                         received_at_ms=(NOW - 90) * 1000)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "warn"
    assert "coverage unavailable" in result.reason
    assert "old schema" in result.reason
    assert result.last_output_at is None


def test_collector_is_red_when_database_is_missing(tmp_path):
    result = probe_gmgn_collector(tmp_path / "missing.db", now=NOW)

    assert result.severity == "fail"
    assert result.reason == "collector db missing"


def test_collector_rejects_future_coverage_timestamp(tmp_path):
    db = _make_wallet_db(tmp_path, row_count=0, wallets=3,
                         coverage_at_ms=(NOW + 30) * 1000)

    result = probe_gmgn_collector(db, now=NOW)

    assert result.severity == "fail"
    assert "30s in future" in result.reason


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


def test_heartbeat_rejects_directory_and_far_future_mtime(tmp_path):
    directory = tmp_path / "heartbeat"
    directory.mkdir()
    future = tmp_path / "future"
    future.write_text("")
    os.utime(future, (NOW + 30,) * 2)

    not_file = probe_file_heartbeat(
        directory, now=NOW, stale_s=60, label="heartbeat")
    future_result = probe_file_heartbeat(
        future, now=NOW, stale_s=60, label="heartbeat")

    assert not_file.severity == "fail"
    assert "not a regular file" in not_file.reason
    assert future_result.severity == "fail"
    assert "30s in future" in future_result.reason


def test_json_heartbeat_requires_bounded_object(tmp_path):
    invalid = tmp_path / "invalid.json"
    invalid.write_text("not json")
    array = tmp_path / "array.json"
    array.write_text("[]")

    for path in (invalid, array):
        result = probe_json_heartbeat(
            path, now=NOW, stale_s=60, label="status")
        assert result.severity == "fail"
        assert "invalid" in result.reason


def test_touched_empty_ag_heartbeat_remains_a_valid_mtime_contract(tmp_path):
    heartbeat = tmp_path / "ag-alerts.heartbeat"
    heartbeat.touch()
    os.utime(heartbeat, (NOW, NOW))

    result = probe_file_heartbeat(
        heartbeat, now=NOW, stale_s=60, label="adapter heartbeat")

    assert result.severity == "ok"


@pytest.mark.parametrize("status,reason", [
    ({"last_scan": {"errors": 1, "scanned_dbs": 2}, "last_error": None},
     "current scan errors 1"),
    ({"last_scan": {"errors": 0, "scanned_dbs": 0}, "last_error": None},
     "no sources scanned"),
])
def test_gmgn_x_bridge_status_fails_on_semantic_error(tmp_path, status, reason):
    path = tmp_path / "status.json"
    path.write_text(json.dumps(status))
    os.utime(path, (NOW, NOW))

    result = probe_gmgn_x_bridge_status(path, now=NOW)

    assert result.severity == "fail"
    assert reason in result.reason


def test_gmgn_x_bridge_status_warns_for_retained_error_history(tmp_path):
    path = tmp_path / "status.json"
    path.write_text(json.dumps({
        "last_scan": {"errors": 0, "scanned_dbs": 2},
        "errors": 7,
        "last_error": "database is locked",
    }))
    os.utime(path, (NOW - 2, NOW - 2))

    result = probe_gmgn_x_bridge_status(path, now=NOW)

    assert result.severity == "warn"
    assert "2 sources scanned" in result.reason
    assert "7 historical errors" in result.reason
    assert "database is locked" in result.reason


def test_gmgn_x_bridge_status_is_green_only_for_fresh_successful_scan(tmp_path):
    path = tmp_path / "status.json"
    path.write_text(json.dumps({
        "last_scan": {"errors": 0, "scanned_dbs": 2},
        "errors": 0,
        "last_error": None,
    }))
    os.utime(path, (NOW - 2, NOW - 2))

    result = probe_gmgn_x_bridge_status(path, now=NOW)

    assert result.severity == "ok"
    assert "2 sources scanned" in result.reason


def test_gmgn_x_bridge_status_rejects_fresh_invalid_json(tmp_path):
    path = tmp_path / "status.json"
    path.write_text("not json")
    os.utime(path, (NOW, NOW))

    result = probe_gmgn_x_bridge_status(path, now=NOW)

    assert result.severity == "fail"
    assert result.reason == "bridge status invalid"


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
                                   runner=runner, ttl_s=0)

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


def test_monitor_observes_work_after_slow_systemd_and_drift_reads(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    specs = [{"name": "worker.service", "source": "systemd/worker.service",
              "expected_state": "enabled"}]
    _write_manifest(root, specs)
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "worker.service").write_text("[Service]\nExecStart=/bin/true\n")
    observed = []

    def probe(_root, now):
        observed.append(now)
        return WorkProbeResult(now, "ok", "heartbeat 0s old")

    clock_state = {"now": 100.0}

    def slow_runner(argv, **kwargs):
        clock_state["now"] = 200.0
        return subprocess.CompletedProcess(
            argv, 0, _show_output(_unit(Id="worker.service")), "")

    monitor = ServiceHealthMonitor(
        repo_root=root, unit_dir=installed,
        runner=slow_runner,
        work_probes={"worker.service": probe},
        clock=lambda: clock_state["now"])

    snapshot = monitor.get()

    assert observed == [200.0]
    assert snapshot.checked_at == 200.0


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


def _cache_monitor(tmp_path, runner, monotonic_clock, *, ttl_s=10):
    root = tmp_path / "repo"
    root.mkdir()
    _write_manifest(root, [{
        "name": "worker.service",
        "source": "systemd/worker.service",
        "expected_state": "enabled",
    }])
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "worker.service").write_text(
        "[Service]\nExecStart=/bin/true\n")
    return ServiceHealthMonitor(
        repo_root=root, unit_dir=installed, runner=runner,
        work_probes={}, ttl_s=ttl_s, monotonic_clock=monotonic_clock,
    )


def test_monitor_cache_reuses_snapshot_for_ten_monotonic_seconds(tmp_path):
    monotonic = {"now": 100.0}
    runner = _Runner(
        _show_output(_unit()),
        _show_output(_unit()),
    )
    monitor = _cache_monitor(
        tmp_path, runner, lambda: monotonic["now"])

    first = monitor.get(now=1_000.0)
    monotonic["now"] = 109.9
    assert monitor.get(now=9_000.0) is first
    monotonic["now"] = 110.1
    assert monitor.get(now=9_000.0) is not first

    assert len(runner.calls) == 2


def test_monitor_cache_lock_coalesces_concurrent_refreshes(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def blocking_runner(argv, **kwargs):
        calls.append(tuple(argv))
        entered.set()
        assert release.wait(timeout=2)
        return subprocess.CompletedProcess(
            argv, 0, _show_output(_unit()), "")

    monitor = _cache_monitor(tmp_path, blocking_runner, lambda: 100.0)
    results = []

    def read_snapshot(started=None):
        if started is not None:
            started.set()
        results.append(monitor.get(now=NOW))

    first = threading.Thread(target=read_snapshot)
    second_started = threading.Event()
    second = threading.Thread(target=read_snapshot, args=(second_started,))
    first.start()
    assert entered.wait(timeout=2)
    second.start()
    assert second_started.wait(timeout=2)
    release.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive() and not second.is_alive()
    assert len(calls) == 1
    assert len(results) == 2 and results[0] is results[1]


def test_expired_cache_query_failure_replaces_green_snapshot(tmp_path):
    monotonic = {"now": 100.0}

    class FailingSecondRunner:
        def __init__(self):
            self.calls = []

        def __call__(self, argv, **kwargs):
            self.calls.append(tuple(argv))
            if len(self.calls) == 1:
                return subprocess.CompletedProcess(
                    argv, 0, _show_output(_unit()), "")
            return subprocess.CompletedProcess(
                argv, 1, "", "systemd unavailable")

    runner = FailingSecondRunner()
    monitor = _cache_monitor(
        tmp_path, runner, lambda: monotonic["now"])

    green = monitor.get(now=NOW)
    monotonic["now"] = 111.0
    failed = monitor.get(now=NOW + 11)

    assert green.ok is True
    assert failed is not green and failed.ok is False
    assert failed.checked_at == NOW + 11
    assert failed.rows[0].reason == (
        "systemctl query failed (1): systemd unavailable")
    assert len(runner.calls) == 2


def test_monitor_never_invokes_mutating_systemctl(tmp_path):
    runner = _Runner(_show_output(_unit()))
    monitor = _cache_monitor(tmp_path, runner, lambda: 100.0)

    monitor.get(now=NOW)

    mutating = {
        "restart", "start", "stop", "enable", "disable", "daemon-reload",
    }
    assert not any(mutating.intersection(call) for call in runner.calls)
