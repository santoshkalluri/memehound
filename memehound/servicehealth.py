"""Read-only, manifest-aware process health for project user units."""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from memehound.unitdeploy import compare_files, load_manifest


_SHOW_PROPERTY = (
    "--property=Id,LoadState,ActiveState,SubState,UnitFileState,"
    "NeedDaemonReload,NRestarts,Result,ExecMainStatus,MainPID"
)


@dataclass(frozen=True)
class ServiceRow:
    name: str
    expected: str
    actual: str
    severity: str
    restarts: int
    last_output_at: float | None
    reason: str


@dataclass(frozen=True)
class HealthSnapshot:
    checked_at: float
    rows: tuple[ServiceRow, ...]

    @property
    def ok(self) -> bool:
        return not self.failures

    @property
    def failures(self) -> tuple[ServiceRow, ...]:
        return tuple(row for row in self.rows if row.severity == "fail")

    @property
    def summary(self) -> str:
        if self.ok:
            return "SYSTEM OK"
        return "SYSTEM FAIL: " + ", ".join(
            f"{row.name}: {row.reason}" for row in self.failures)


def _as_int(value: str | None) -> int:
    try:
        return int(value or "0")
    except ValueError:
        return 0


def _actual(unit: Mapping[str, str] | None) -> str:
    if unit is None:
        return "missing"
    active = unit.get("ActiveState") or "unknown"
    sub = unit.get("SubState") or "unknown"
    return f"{active}/{sub}"


def _row(expected: str, unit: Mapping[str, str] | None, severity: str,
         reason: str, name: str | None) -> ServiceRow:
    return ServiceRow(
        name=name or (unit or {}).get("Id", "unknown"),
        expected=expected,
        actual=_actual(unit),
        severity=severity,
        restarts=_as_int((unit or {}).get("NRestarts")),
        last_output_at=None,
        reason=reason,
    )


def evaluate_process(
        expected: str, unit: Mapping[str, str] | None, *,
        name: str | None = None, paired_timer: bool = False,
        previous_restarts: int | None = None,
        drift_issues: tuple[str, ...] = (),
        ) -> ServiceRow:
    """Evaluate one unit without changing systemd or project state."""
    if unit is None or unit.get("LoadState") != "loaded":
        return _row(expected, unit, "fail", "missing", name)

    active = unit.get("ActiveState")
    sub = unit.get("SubState")
    is_timer = (name or unit.get("Id", "")).endswith(".timer")

    if expected == "disabled":
        if active == "inactive":
            return _row(expected, unit, "ok", "disabled", name)
        return _row(expected, unit, "warn", "active but disabled", name)

    if drift_issues:
        return _row(expected, unit, "fail", ", ".join(drift_issues), name)
    if unit.get("UnitFileState") != expected:
        actual = unit.get("UnitFileState") or "unknown"
        return _row(expected, unit, "fail",
                    f"unit-file state {actual} (expected {expected})", name)
    if unit.get("NeedDaemonReload") == "yes":
        return _row(expected, unit, "fail", "daemon-reload needed", name)
    if active == "failed" or sub == "failed":
        return _row(expected, unit, "fail", "failed", name)
    if active == "activating" and sub == "auto-restart":
        return _row(expected, unit, "fail", "crash-looping", name)
    if _as_int(unit.get("ExecMainStatus")) != 0:
        return _row(expected, unit, "fail",
                    f"exit status {unit.get('ExecMainStatus')}", name)
    restarts = _as_int(unit.get("NRestarts"))
    if previous_restarts is not None and restarts > previous_restarts:
        return _row(expected, unit, "fail",
                    f"restarts grew from {previous_restarts} to {restarts}",
                    name)

    if expected == "static":
        if active == "inactive" and sub == "dead" and (
                unit.get("Result") == "success"):
            reason = ("completed; timer waiting" if paired_timer
                      else "completed; no enabled timer")
            return _row(expected, unit, "ok", reason, name)
        if active == "active":
            return _row(expected, unit, "ok", "active", name)
        return _row(expected, unit, "fail", "inactive without healthy timer",
                    name)

    expected_sub = "waiting" if is_timer else "running"
    if active != "active" or sub != expected_sub:
        return _row(expected, unit, "fail",
                    f"{active or 'unknown'} (expected {expected_sub})", name)
    if not is_timer and _as_int(unit.get("MainPID")) == 0:
        return _row(expected, unit, "fail", "orphaned (no main pid)", name)
    return _row(expected, unit, "ok", "running", name)


def _parse_show(output: str) -> dict[str, dict[str, str]]:
    rows: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}
    for line in output.splitlines() + [""]:
        if not line.strip():
            if current.get("Id"):
                rows[current["Id"]] = current
            current = {}
        elif "=" in line:
            key, value = line.split("=", 1)
            current[key] = value
    return rows


class ServiceHealthMonitor:
    """One-batch user-systemd process snapshot for manifest units."""

    def __init__(self, *, repo_root: str | Path | None = None,
                 manifest_path: str | Path | None = None,
                 unit_dir: str | Path | None = None,
                 runner: Callable = subprocess.run) -> None:
        self.repo_root = Path(repo_root or Path(__file__).resolve().parent.parent)
        self.manifest_path = Path(
            manifest_path or self.repo_root / "systemd/units-manifest.json")
        self.unit_dir = Path(unit_dir or Path.home() / ".config/systemd/user")
        self.runner = runner
        self._previous_restarts: dict[str, int] = {}

    def get(self, now: float | None = None) -> HealthSnapshot:
        checked_at = time.time() if now is None else now
        specs = load_manifest(self.manifest_path, self.repo_root)
        command = ["systemctl", "--user", "show",
                   *(spec.name for spec in specs), _SHOW_PROPERTY]
        checked = self.runner(command, capture_output=True, text=True)
        runtime = _parse_show(getattr(checked, "stdout", ""))
        drift = compare_files(specs, self.repo_root, self.unit_dir)

        rows = []
        for spec in specs:
            unit = runtime.get(spec.name)
            timer_name = spec.name.removesuffix(".service") + ".timer"
            timer = runtime.get(timer_name)
            paired_timer = bool(timer and timer.get("ActiveState") == "active"
                                and timer.get("SubState") == "waiting")
            row = evaluate_process(
                spec.expected_state, unit, name=spec.name,
                paired_timer=paired_timer,
                previous_restarts=self._previous_restarts.get(spec.name),
                drift_issues=drift[spec.name].issues)
            rows.append(row)
            if unit is not None:
                self._previous_restarts[spec.name] = row.restarts
        return HealthSnapshot(checked_at, tuple(rows))
