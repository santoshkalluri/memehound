"""Manifest-aware, read-only process-health checks."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from memehound.servicehealth import ServiceHealthMonitor, evaluate_process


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
    assert "restarts grew from 2 to 3" == row.reason
