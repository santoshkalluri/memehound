"""Read-only, manifest-aware process health for project user units."""
from __future__ import annotations

import json
import math
import sqlite3
import stat as stat_module
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Mapping

from memehound.unitdeploy import OPT_IN, compare_files, load_manifest


_SHOW_PROPERTY = (
    "--property=Id,LoadState,ActiveState,SubState,UnitFileState,"
    "NeedDaemonReload,NRestarts,Result,ExecMainStatus,MainPID"
)

# The active collector polls every 2s. Thirty missed polls allow API jitter
# without hiding a stopped feed. The bridge polls every 3s; ten missed passes
# are enough to distinguish scheduling noise from a cursor that stopped.
GMGN_ROW_STALE_S = 2.0 * 30
GMGN_CURSOR_STALE_S = 3.0 * 10
GMGN_BACKLOG_ROWS = 100
CLOCK_FUTURE_TOLERANCE_S = 5.0

# v2 rewrites its small transport exports every 60s when it has dirty state.
# This remains migration readiness, not a live-input alarm, until migration.
EXPORT_STALE_S = 60.0 * 3

# Explicit service-loop grace multipliers. Each artifact is refreshed by code
# on every successful loop, including when the underlying business feed is
# quiet; the exception is the migration export above, which stays nonfatal.
AGBOOK_STATE_STALE_S = 60.0 * 3
CIELO_HEARTBEAT_STALE_S = 1800.0 * 4
GMGN_TELEGRAM_HEARTBEAT_STALE_S = 45.0 * 3
GMGN_X_BRIDGE_STATUS_STALE_S = 5.0 * 6
WALLETMINER_HEARTBEAT_STALE_S = 132.0 * 3
MAIN_RADAR_STALE_S = 45.0 * 4

GMGN_COLLECTOR_DB = Path(
    "data/private_feeds/gmgn_wallet_trades_prod.db")


@dataclass(frozen=True)
class WorkProbeResult:
    last_output_at: float | None
    severity: str
    reason: str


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


def _age_s(timestamp: float, now: float) -> float:
    return max(0.0, now - timestamp)


def _age_text(age_s: float) -> str:
    return f"{age_s:.0f}s"


def _readonly_db(path: str | Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True, timeout=1.0)
    con.execute("PRAGMA query_only=ON")
    return con


def _future_seconds(timestamp: float, now: float) -> float | None:
    ahead = timestamp - now
    return ahead if ahead > CLOCK_FUTURE_TOLERANCE_S else None


def probe_gmgn_collector(db_path: str | Path, *,
                         now: float | None = None,
                         watch_path: str | Path | None = None) -> WorkProbeResult:
    """Read successful-request coverage, never quiet business-event arrival."""
    now = time.time() if now is None else now
    path = Path(db_path)
    if not path.is_file():
        return WorkProbeResult(None, "fail", "collector db missing")
    try:
        with _readonly_db(path) as con:
            tables = {row[0] for row in con.execute(
                "select name from sqlite_master where type='table' and "
                "name in ('wallet_coverage','collector_groups')")}
            if tables != {"wallet_coverage", "collector_groups"}:
                return WorkProbeResult(
                    None, "warn",
                    "coverage unavailable (old schema); migration readiness")
            coverage_rows = con.execute(
                "select wallet, group_id, last_successful_request_ms "
                "from wallet_coverage").fetchall()
            if watch_path is not None:
                try:
                    expected = {
                        line.strip() for line in Path(watch_path).read_text(
                            encoding="utf-8").splitlines() if line.strip()}
                except (OSError, UnicodeError):
                    return WorkProbeResult(
                        None, "fail", "collector watch export unreadable")
                if not expected:
                    return WorkProbeResult(
                        None, "fail", "collector watch export empty")
                by_wallet = {row[0]: row for row in coverage_rows}
                missing = expected - set(by_wallet)
                if missing:
                    return WorkProbeResult(
                        None, "fail",
                        f"collector missing {len(missing)} export wallets")
                coverage_rows = [by_wallet[wallet] for wallet in expected]
            wallet_count = len(coverage_rows)
            wallet_times = [row[2] for row in coverage_rows]
            wallet_min = min(wallet_times, default=None)
            wallet_max = max(wallet_times, default=None)
            active_groups = {row[1] for row in coverage_rows}
            group_rows = {
                row[0]: row for row in con.execute(
                    "select group_id, last_successful_coverage_ms, last_error "
                    "from collector_groups")
                if row[0] in active_groups}
            missing_groups = active_groups - set(group_rows)
            if missing_groups:
                return WorkProbeResult(
                    None, "fail",
                    f"collector missing {len(missing_groups)} active groups")
            group_count = len(group_rows)
            covered_groups = sum(
                row[1] is not None for row in group_rows.values())
            group_times = [row[1] for row in group_rows.values()
                           if row[1] is not None]
            group_min = min(group_times, default=None)
            group_max = max(group_times, default=None)
            group_errors = sum(
                row[2] is not None for row in group_rows.values())
    except sqlite3.Error as exc:
        return WorkProbeResult(
            None, "fail", f"collector db unreadable: {type(exc).__name__}")
    if not wallet_count or not group_count:
        return WorkProbeResult(
            None, "warn", "coverage unavailable (empty coverage tables)")
    if covered_groups != group_count:
        return WorkProbeResult(
            None, "fail",
            f"group coverage incomplete: {covered_groups}/{group_count}")
    try:
        timestamps = [float(value) / 1000.0 for value in
                      (wallet_min, wallet_max, group_min, group_max)]
    except (TypeError, ValueError, OverflowError):
        return WorkProbeResult(None, "fail", "collector coverage timestamp invalid")
    if not all(math.isfinite(value) for value in timestamps):
        return WorkProbeResult(None, "fail", "collector coverage timestamp invalid")
    future = max(filter(None, (_future_seconds(value, now)
                               for value in timestamps)), default=None)
    if future is not None:
        return WorkProbeResult(
            max(timestamps), "fail",
            f"collector coverage timestamp {_age_text(future)} in future")
    oldest = min(timestamps)
    newest = max(timestamps)
    age = _age_s(oldest, now)
    coverage = f"{wallet_count} wallets/{group_count} groups covered"
    if group_errors:
        return WorkProbeResult(
            newest, "fail", f"{group_errors} collector groups have errors; "
            f"{coverage}")
    if age > GMGN_ROW_STALE_S:
        return WorkProbeResult(
            newest, "fail",
            f"oldest coverage {_age_text(age)} old; {coverage}")
    return WorkProbeResult(
        newest, "ok", f"oldest coverage {_age_text(age)} old; {coverage}")


def _regular_file_stat(path: Path):
    info = path.stat()
    if not stat_module.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    return info


def _read_small_json(path: Path, max_bytes: int = 64 * 1024) -> dict:
    info = _regular_file_stat(path)
    if info.st_size > max_bytes:
        raise ValueError("artifact too large")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("artifact is not an object")
    return value


def probe_gmgn_bridge(db_path: str | Path, state_path: str | Path, *,
                      now: float | None = None) -> WorkProbeResult:
    """Compare the bridge's durable cursor with the collector tape edge."""
    now = time.time() if now is None else now
    db = Path(db_path)
    state_file = Path(state_path)
    if not db.is_file():
        return WorkProbeResult(None, "fail", "collector db missing")
    try:
        state = _read_small_json(state_file)
    except FileNotFoundError:
        return WorkProbeResult(None, "fail", "cursor state missing")
    except (OSError, ValueError, json.JSONDecodeError):
        return WorkProbeResult(None, "fail", "cursor state invalid")
    try:
        rowid = int(state["rowid"])
        updated_at = float(state["at"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return WorkProbeResult(None, "fail", "cursor state invalid")
    if rowid < 0 or not math.isfinite(updated_at):
        return WorkProbeResult(None, "fail", "cursor state invalid")
    future = _future_seconds(updated_at, now)
    if future is not None:
        return WorkProbeResult(
            updated_at, "fail",
            f"cursor timestamp {_age_text(future)} in future")
    pending_received_at = None
    try:
        with _readonly_db(db) as con:
            max_rowid = int(con.execute(
                "select max(rowid) from wallet_trades").fetchone()[0] or 0)
            if max_rowid > rowid:
                pending = con.execute(
                    "select received_at_ms from wallet_trades where rowid > ? "
                    "order by rowid limit 1", (rowid,)).fetchone()
                if pending and pending[0] is not None:
                    pending_received_at = float(pending[0]) / 1000.0
    except (sqlite3.Error, TypeError, ValueError, OverflowError) as exc:
        return WorkProbeResult(
            None, "fail", f"collector db unreadable: {type(exc).__name__}")
    backlog = max_rowid - rowid
    age = _age_s(updated_at, now)
    if backlog < 0:
        return WorkProbeResult(
            updated_at, "fail", f"cursor {-backlog} rows ahead of collector")
    if backlog > GMGN_BACKLOG_ROWS:
        return WorkProbeResult(
            updated_at, "fail", f"cursor {backlog} rows behind")
    pending_future = (_future_seconds(pending_received_at, now)
                      if pending_received_at is not None else None)
    if pending_future is not None:
        return WorkProbeResult(
            updated_at, "fail",
            f"pending row timestamp {_age_text(pending_future)} in future")
    pending_age = (_age_s(pending_received_at, now)
                   if pending_received_at is not None
                   and math.isfinite(pending_received_at) else age)
    stalled_age = min(age, pending_age)
    if backlog and stalled_age > GMGN_CURSOR_STALE_S:
        return WorkProbeResult(
            updated_at, "fail",
            f"cursor {_age_text(stalled_age)} old with {backlog} rows pending")
    if backlog:
        return WorkProbeResult(
            updated_at, "ok", f"cursor {backlog} rows behind; advancing")
    return WorkProbeResult(updated_at, "ok", "cursor caught up")


def probe_file_heartbeat(path: str | Path, *, now: float | None = None,
                         stale_s: float, label: str,
                         stale_severity: str = "fail",
                         missing_severity: str = "fail") -> WorkProbeResult:
    """Classify an artifact whose writer explicitly refreshes it on cadence."""
    now = time.time() if now is None else now
    try:
        modified = _regular_file_stat(Path(path)).st_mtime
    except FileNotFoundError:
        return WorkProbeResult(None, missing_severity, f"{label} missing")
    except ValueError:
        return WorkProbeResult(
            None, missing_severity, f"{label} not a regular file")
    except OSError:
        return WorkProbeResult(None, missing_severity, f"{label} unreadable")
    future = _future_seconds(modified, now)
    if future is not None:
        return WorkProbeResult(
            modified, stale_severity,
            f"{label} timestamp {_age_text(future)} in future")
    age = _age_s(modified, now)
    severity = stale_severity if age > stale_s else "ok"
    return WorkProbeResult(
        modified, severity, f"{label} {_age_text(age)} old")


def probe_json_heartbeat(path: str | Path, *, now: float | None = None,
                         stale_s: float, label: str,
                         max_bytes: int = 8 * 1024 * 1024) -> WorkProbeResult:
    """Require a bounded JSON-object artifact before trusting its mtime."""
    try:
        _read_small_json(Path(path), max_bytes=max_bytes)
    except FileNotFoundError:
        return WorkProbeResult(None, "fail", f"{label} missing")
    except (OSError, ValueError, json.JSONDecodeError, UnicodeError):
        return WorkProbeResult(None, "fail", f"{label} invalid")
    return probe_file_heartbeat(
        path, now=now, stale_s=stale_s, label=label)


def probe_jsonl_heartbeat(path: str | Path, *, now: float | None = None,
                          stale_s: float, label: str,
                          tail_bytes: int = 64 * 1024) -> WorkProbeResult:
    """Validate the latest complete JSONL record with a bounded tail read."""
    source = Path(path)
    try:
        info = _regular_file_stat(source)
        with source.open("rb") as fh:
            fh.seek(max(0, info.st_size - tail_bytes))
            tail = fh.read(tail_bytes)
        lines = [line for line in tail.splitlines() if line.strip()]
        if not lines or not isinstance(json.loads(lines[-1]), dict):
            raise ValueError("invalid JSONL tail")
    except FileNotFoundError:
        return WorkProbeResult(None, "fail", f"{label} missing")
    except (OSError, ValueError, json.JSONDecodeError, UnicodeError):
        return WorkProbeResult(None, "fail", f"{label} invalid")
    return probe_file_heartbeat(
        source, now=now, stale_s=stale_s, label=label)


def probe_gmgn_x_bridge_status(path: str | Path, *,
                               now: float | None = None) -> WorkProbeResult:
    """Validate the bridge's current scan result, not merely its fresh mtime."""
    now = time.time() if now is None else now
    source = Path(path)
    try:
        status = _read_small_json(source)
    except FileNotFoundError:
        return WorkProbeResult(None, "fail", "bridge status missing")
    except (OSError, ValueError, json.JSONDecodeError, UnicodeError):
        return WorkProbeResult(None, "fail", "bridge status invalid")
    freshness = probe_file_heartbeat(
        source, now=now, stale_s=GMGN_X_BRIDGE_STATUS_STALE_S,
        label="bridge status")
    if freshness.severity != "ok":
        return freshness
    scan = status.get("last_scan")
    if not isinstance(scan, dict):
        return WorkProbeResult(
            freshness.last_output_at, "fail", "bridge status missing last_scan")
    try:
        errors = int(scan["errors"])
        scanned = int(scan["scanned_dbs"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return WorkProbeResult(
            freshness.last_output_at, "fail", "bridge status invalid last_scan")
    if errors:
        return WorkProbeResult(
            freshness.last_output_at, "fail",
            f"bridge current scan errors {errors}")
    if scanned <= 0:
        return WorkProbeResult(
            freshness.last_output_at, "fail", "bridge no sources scanned")
    history = []
    try:
        historical_errors = int(status.get("errors") or 0)
    except (TypeError, ValueError, OverflowError):
        historical_errors = 0
    if historical_errors > 0:
        history.append(f"{historical_errors} historical errors")
    if status.get("last_error"):
        history.append(f"last error: {status['last_error']}")
    detail = (
        f"bridge status "
        f"{_age_text(_age_s(freshness.last_output_at, now))} old; "
        f"{scanned} sources scanned"
    )
    if history:
        return WorkProbeResult(
            freshness.last_output_at, "warn",
            f"{detail}; {'; '.join(history)}")
    return WorkProbeResult(
        freshness.last_output_at, "ok", detail)


def probe_dynamic_export(path: str | Path, *,
                         now: float | None = None) -> WorkProbeResult:
    """Report migration readiness without alarming the static experiment."""
    now = time.time() if now is None else now
    export = Path(path)
    try:
        stat = _regular_file_stat(export)
        if stat.st_size > 1024 * 1024:
            raise ValueError("too large")
        wallets = [line.strip() for line in export.read_text(
            encoding="utf-8").splitlines() if line.strip()]
    except FileNotFoundError:
        return WorkProbeResult(
            None, "warn", "migration export missing; static experiment active")
    except (OSError, UnicodeError, ValueError):
        return WorkProbeResult(
            None, "warn", "migration export unreadable; static experiment active")
    future = _future_seconds(stat.st_mtime, now)
    if future is not None:
        return WorkProbeResult(
            stat.st_mtime, "warn",
            f"migration export timestamp {_age_text(future)} in future; "
            "static experiment active")
    age = _age_s(stat.st_mtime, now)
    count = len(set(wallets))
    if not count:
        return WorkProbeResult(
            stat.st_mtime, "warn",
            "migration export empty; static experiment active")
    if age > EXPORT_STALE_S:
        return WorkProbeResult(
            stat.st_mtime, "warn",
            f"migration export {_age_text(age)} old, {count} wallets; "
            "static experiment active")
    return WorkProbeResult(
        stat.st_mtime, "warn",
        f"migration export ready: {count} wallets; not collector input")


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
    if expected == OPT_IN and not drift_issues and (
            unit is None or unit.get("LoadState") == "not-found"):
        return _row(expected, unit, "ok", "not installed (opt-in)", name)
    if unit is None or unit.get("LoadState") != "loaded":
        return _row(expected, unit, "fail", "missing", name)

    active = unit.get("ActiveState")
    sub = unit.get("SubState")
    is_timer = (name or unit.get("Id", "")).endswith(".timer")

    if drift_issues:
        return _row(expected, unit, "fail", ", ".join(drift_issues), name)
    actual = unit.get("UnitFileState") or "unknown"
    # Opt-in is installation policy, not a native systemd state.
    runtime_expected = (actual if expected == OPT_IN and actual in {
        "enabled", "disabled", "static"} else expected)
    if actual != runtime_expected:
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

    if runtime_expected == "disabled":
        if active == "inactive":
            return _row(expected, unit, "ok", "disabled", name)
        if expected != OPT_IN:
            return _row(expected, unit, "warn", "active but disabled", name)

    if runtime_expected == "static":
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


WorkProbe = Callable[[Path, float], WorkProbeResult]


def _collector_work(_root: Path, now: float) -> WorkProbeResult:
    return probe_gmgn_collector(
        GMGN_COLLECTOR_DB, now=now,
        watch_path=_root / "data/gmgn-watch-wallets.txt")


def _wallet_bridge_work(root: Path, now: float) -> WorkProbeResult:
    return probe_gmgn_bridge(
        GMGN_COLLECTOR_DB, root / "data/gmgn-wallet-bridge-state.json",
        now=now)


def _export_work(root: Path, now: float) -> WorkProbeResult:
    return probe_dynamic_export(root / "data/v2/gmgn-track-wallets.txt", now=now)


def _heartbeat(relative: str, stale_s: float,
               label: str) -> WorkProbe:
    def probe(root: Path, now: float) -> WorkProbeResult:
        return probe_file_heartbeat(
            root / relative, now=now, stale_s=stale_s, label=label)
    return probe


def _json_heartbeat(relative: str, stale_s: float,
                    label: str) -> WorkProbe:
    def probe(root: Path, now: float) -> WorkProbeResult:
        return probe_json_heartbeat(
            root / relative, now=now, stale_s=stale_s, label=label)
    return probe


def _jsonl_heartbeat(relative: str, stale_s: float,
                     label: str) -> WorkProbe:
    def probe(root: Path, now: float) -> WorkProbeResult:
        return probe_jsonl_heartbeat(
            root / relative, now=now, stale_s=stale_s, label=label)
    return probe


def _gmgn_x_bridge_work(root: Path, now: float) -> WorkProbeResult:
    return probe_gmgn_x_bridge_status(
        root / "data/gmgn_x_bridge/status.json", now=now)


# Only continuous services with a source-declared, cadence-driven artifact
# belong here. Event-only files (Discord deliveries, trades, launches, etc.)
# are intentionally absent: quiet business activity is not a stalled worker.
WORK_PROBES: Mapping[str, WorkProbe] = {
    "gmgn-wallet.service": _collector_work,
    "memehound-agbook.service": _json_heartbeat(
        "data/agbook-state.json", AGBOOK_STATE_STALE_S, "grader state"),
    "memehound-cielo-telegram-listener.service": _json_heartbeat(
        "data/cielo-listener-heartbeat.json", CIELO_HEARTBEAT_STALE_S,
        "Telegram round-trip heartbeat"),
    "memehound-gmgn-telegram.service": _heartbeat(
        "data/ag-alerts.heartbeat", GMGN_TELEGRAM_HEARTBEAT_STALE_S,
        "adapter heartbeat"),
    "memehound-gmgn-wallet-bridge.service": _wallet_bridge_work,
    "memehound-gmgn-x-bridge.service": _gmgn_x_bridge_work,
    "memehound-v2-bridge.service": _export_work,
    "memehound-walletminer.service": _jsonl_heartbeat(
        "data/coin-winners-runs.jsonl", WALLETMINER_HEARTBEAT_STALE_S,
        "job heartbeat"),
    "memehound.service": _json_heartbeat(
        "data/radar.json", MAIN_RADAR_STALE_S, "radar heartbeat"),
}


def _merge_work(row: ServiceRow,
                work: WorkProbeResult | None) -> ServiceRow:
    if work is None:
        return replace(row, reason=f"{row.reason}; work: n/a")
    order = {"ok": 0, "warn": 1, "fail": 2}
    severity = max((row.severity, work.severity), key=order.__getitem__)
    return replace(
        row, severity=severity, last_output_at=work.last_output_at,
        reason=f"{row.reason}; {work.reason}")


class ServiceHealthMonitor:
    """One-batch user-systemd process snapshot for manifest units."""

    def __init__(self, *, repo_root: str | Path | None = None,
                 manifest_path: str | Path | None = None,
                 unit_dir: str | Path | None = None,
                 runner: Callable = subprocess.run,
                 work_probes: Mapping[str, WorkProbe] = WORK_PROBES,
                 clock: Callable[[], float] = time.time,
                 ttl_s: float = 10.0,
                 monotonic_clock: Callable[[], float] = time.monotonic) -> None:
        self.repo_root = Path(repo_root or Path(__file__).resolve().parent.parent)
        self.manifest_path = Path(
            manifest_path or self.repo_root / "systemd/units-manifest.json")
        self.unit_dir = Path(unit_dir or Path.home() / ".config/systemd/user")
        self.runner = runner
        self.work_probes = work_probes
        self.clock = clock
        self.ttl_s = max(0.0, float(ttl_s))
        self.monotonic_clock = monotonic_clock
        self._previous_restarts: dict[str, int] = {}
        self._cache_lock = threading.Lock()
        self._cached_snapshot: HealthSnapshot | None = None
        self._cached_at: float | None = None

    def get(self, now: float | None = None) -> HealthSnapshot:
        with self._cache_lock:
            cache_now = self.monotonic_clock()
            if self._cached_snapshot is not None and self._cached_at is not None:
                age = cache_now - self._cached_at
                if 0 <= age < self.ttl_s:
                    return self._cached_snapshot
            snapshot = self._refresh(now)
            self._cached_snapshot = snapshot
            self._cached_at = self.monotonic_clock()
            return snapshot

    def _refresh(self, now: float | None) -> HealthSnapshot:
        specs = load_manifest(self.manifest_path, self.repo_root)
        command = ["systemctl", "--user", "show",
                   *(spec.name for spec in specs), _SHOW_PROPERTY]
        try:
            checked = self.runner(command, capture_output=True, text=True)
        except Exception as exc:
            checked_at = self.clock() if now is None else now
            return self._query_failure(
                specs, checked_at, f"systemctl query failed: {type(exc).__name__}")
        if getattr(checked, "returncode", 0) != 0:
            checked_at = self.clock() if now is None else now
            error = (getattr(checked, "stderr", "") or
                     getattr(checked, "stdout", "") or "unknown error").strip()
            return self._query_failure(
                specs, checked_at,
                f"systemctl query failed ({checked.returncode}): {error}")
        runtime = _parse_show(getattr(checked, "stdout", ""))
        drift = compare_files(specs, self.repo_root, self.unit_dir)
        # Systemd and drift reads may block. Observe freshness only after both
        # complete so their latency cannot make stale artifacts look fresh.
        checked_at = self.clock() if now is None else now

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
            probe = self.work_probes.get(spec.name)
            work = None
            if probe is not None:
                try:
                    work = probe(self.repo_root, checked_at)
                except Exception as exc:
                    work = WorkProbeResult(
                        None, "fail",
                        f"work probe error: {type(exc).__name__}")
            row = _merge_work(row, work)
            rows.append(row)
            if unit is not None:
                self._previous_restarts[spec.name] = row.restarts
        return HealthSnapshot(checked_at, tuple(rows))

    @staticmethod
    def _query_failure(specs, checked_at: float,
                       reason: str) -> HealthSnapshot:
        return HealthSnapshot(checked_at, tuple(
            ServiceRow(
                name=spec.name,
                expected=spec.expected_state,
                actual="unavailable",
                severity="fail",
                restarts=0,
                last_output_at=None,
                reason=reason,
            )
            for spec in specs
        ))
