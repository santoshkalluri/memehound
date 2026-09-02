"""Manifest-driven deployment and drift checks for user systemd units."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable


# "opt-in": the definition is manifested (so its source is validated and a
# drifted INSTALLED copy is still a failure), but installing it is the
# owner's word, not the deployer's (the fomo sidecars: limits boundary, dark by
# design). Not installed = reported as a note, never an issue — the drift
# timer must not sit in `failed` forever over a unit nobody has asked for.
VALID_STATES = {"enabled", "disabled", "static", "opt-in"}
OPT_IN = "opt-in"
NOT_INSTALLED_NOTE = "opt-in-not-installed"


@dataclass(frozen=True)
class UnitSpec:
    name: str
    source: str
    expected_state: str


@dataclass(frozen=True)
class UnitStatus:
    name: str
    source_path: Path
    installed_path: Path
    installed_kind: str
    content_match: bool
    issues: tuple[str, ...]
    notes: tuple[str, ...] = ()      # informational, never a failure


@dataclass(frozen=True)
class DeployResult:
    changed: tuple[str, ...]
    restart_required: tuple[str, ...]
    backup_dir: Path | None
    skipped: tuple[str, ...] = ()    # opt-in units left uninstalled


class DeploymentError(RuntimeError):
    pass


def load_manifest(path: str | Path, repo_root: str | Path) -> list[UnitSpec]:
    manifest_path = Path(path)
    root = Path(repo_root).resolve()
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if raw.get("version") != 1 or not isinstance(raw.get("units"), list):
        raise ValueError("manifest must contain version 1 and a units list")
    seen: set[str] = set()
    specs = []
    for row in raw["units"]:
        name = str(row.get("name") or "")
        source = str(row.get("source") or "")
        state = str(row.get("expected_state") or "")
        if name in seen:
            raise ValueError(f"duplicate unit: {name}")
        if not name or Path(name).name != name:
            raise ValueError(f"invalid unit name: {name}")
        src = (root / source).resolve()
        if not src.is_relative_to(root):
            raise ValueError(f"source outside repository: {source}")
        if src.name != name:
            raise ValueError(f"source basename does not match unit: {source}")
        if state not in VALID_STATES:
            raise ValueError(f"invalid expected state for {name}: {state}")
        seen.add(name)
        specs.append(UnitSpec(name, source, state))
    return specs


def compare_files(specs: list[UnitSpec], repo_root: str | Path,
                  unit_dir: str | Path) -> dict[str, UnitStatus]:
    root = Path(repo_root)
    installed_root = Path(unit_dir)
    result = {}
    for spec in specs:
        source = root / spec.source
        installed = installed_root / spec.name
        issues = []
        notes = []
        if not source.is_file():
            issues.append("source-missing")
        if installed.is_symlink():
            kind = "link"
            issues.append("installed-is-link")
        elif installed.is_file():
            kind = "copy"
        else:
            kind = "missing"
            if spec.expected_state == OPT_IN:
                notes.append(NOT_INSTALLED_NOTE)
            else:
                issues.append("installed-missing")
        match = False
        if source.is_file() and kind != "missing":
            try:
                match = source.read_bytes() == installed.read_bytes()
            except OSError:
                match = False
            if not match:
                issues.append("content-drift")
        result[spec.name] = UnitStatus(
            spec.name, source, installed, kind, match, tuple(issues),
            tuple(notes))
    return result


def query_runtime(specs: list[UnitSpec], *, runner: Callable = subprocess.run,
                  ) -> dict[str, dict[str, str]]:
    if not specs:
        return {}
    checked = runner(
        ["systemctl", "--user", "show", *(spec.name for spec in specs),
         "-p", "Id", "-p", "LoadState", "-p", "UnitFileState",
         "-p", "NeedDaemonReload"], capture_output=True, text=True)
    rows: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}
    for line in checked.stdout.splitlines() + [""]:
        if not line.strip():
            if current.get("Id"):
                rows[current["Id"]] = current
            current = {}
        elif "=" in line:
            key, value = line.split("=", 1)
            current[key] = value
    return rows


def apply_runtime_status(
        statuses: dict[str, UnitStatus], specs: list[UnitSpec],
        runtime: dict[str, dict[str, str]]) -> dict[str, UnitStatus]:
    out = dict(statuses)
    for spec in specs:
        status = out[spec.name]
        row = runtime.get(spec.name) or {}
        issues = list(status.issues)
        notes = list(status.notes)
        actual = row.get("UnitFileState")
        if status.installed_kind != "missing":
            if spec.expected_state == OPT_IN:
                # enabled or disabled is the owner's call for an opt-in unit
                notes.append(f"opt-in-installed:{actual or 'unknown'}")
            elif actual != spec.expected_state:
                issues.append(f"unexpected-state:{actual or 'unknown'}!="
                              f"{spec.expected_state}")
        if row.get("NeedDaemonReload") == "yes":
            issues.append("daemon-reload-needed")
        out[spec.name] = replace(status, issues=tuple(issues),
                                 notes=tuple(notes))
    return out


def _atomic_copy(source: Path, destination: Path) -> None:
    tmp = destination.with_name(
        f".{destination.name}.tmp-{os.getpid()}-{time.monotonic_ns()}")
    try:
        with source.open("rb") as src, tmp.open("xb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, destination)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def deploy_units(
        specs: list[UnitSpec], repo_root: str | Path,
        unit_dir: str | Path, backup_root: str | Path,
        *, runner: Callable = subprocess.run, stamp: str | None = None,
        include_opt_in: bool = False) -> DeployResult:
    """Validate and install definitions, reload systemd, never restart units.

    An opt-in unit that is not installed is skipped unless include_opt_in
    (main sets it only for an explicit --unit request: the owner's word)."""
    root = Path(repo_root)
    installed_root = Path(unit_dir)
    sources = [str((root / spec.source).resolve()) for spec in specs]
    verified = runner(
        ["systemd-analyze", "--user", "verify", *sources],
        capture_output=True, text=True)
    if verified.returncode:
        detail = (verified.stderr or verified.stdout or "").strip()
        raise DeploymentError(f"source verification failed: {detail}")

    statuses = compare_files(specs, root, installed_root)
    changed_specs, skipped = [], []
    for spec in specs:
        status = statuses[spec.name]
        if status.issues:
            changed_specs.append(spec)
        elif NOT_INSTALLED_NOTE in status.notes:
            (changed_specs if include_opt_in else skipped).append(spec)
    skipped_names = tuple(spec.name for spec in skipped)
    if not changed_specs:
        return DeployResult((), (), None, skipped_names)

    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(backup_root) / stamp
    backup_dir.mkdir(parents=True, exist_ok=False)
    installed_root.mkdir(parents=True, exist_ok=True)
    for spec in changed_specs:
        old = installed_root / spec.name
        if old.is_file() or old.is_symlink():
            shutil.copy2(old, backup_dir / spec.name, follow_symlinks=True)

    installed = []
    try:
        for spec in changed_specs:
            destination = installed_root / spec.name
            _atomic_copy(root / spec.source, destination)
            installed.append(spec)
        reloaded = runner(
            ["systemctl", "--user", "daemon-reload"],
            capture_output=True, text=True)
        if reloaded.returncode:
            detail = (reloaded.stderr or reloaded.stdout or "").strip()
            raise DeploymentError(f"daemon-reload failed: {detail}")
    except Exception:
        for spec in reversed(installed):
            backup = backup_dir / spec.name
            destination = installed_root / spec.name
            if backup.is_file():
                _atomic_copy(backup, destination)
            else:
                destination.unlink(missing_ok=True)
        runner(["systemctl", "--user", "daemon-reload"],
               capture_output=True, text=True)
        raise

    restart = []
    for spec in changed_specs:
        if not spec.name.endswith(".service"):
            continue
        active = runner(
            ["systemctl", "--user", "is-active", spec.name],
            capture_output=True, text=True)
        if active.returncode == 0:
            restart.append(spec.name)
    return DeployResult(
        tuple(spec.name for spec in changed_specs), tuple(restart), backup_dir,
        skipped_names)


def audit_units(specs: list[UnitSpec], repo_root: str | Path,
                unit_dir: str | Path, *, with_runtime: bool = True,
                runner: Callable = subprocess.run) -> dict[str, UnitStatus]:
    statuses = compare_files(specs, repo_root, unit_dir)
    if with_runtime:
        statuses = apply_runtime_status(
            statuses, specs, query_runtime(specs, runner=runner))
    return statuses


def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def write_alert_transition(statuses: dict[str, UnitStatus],
                           data_dir: str | Path, *, now: float | None = None,
                           ) -> bool:
    """Append one Discord row when drift changes, and one when it clears."""
    data = Path(data_dir)
    state_path = data / "systemd-unit-drift-state.json"
    issues = {name: list(status.issues)
              for name, status in sorted(statuses.items()) if status.issues}
    fingerprint = json.dumps(issues, sort_keys=True, separators=(",", ":"))
    try:
        previous = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    if previous.get("fingerprint") == fingerprint:
        return False
    was_drift = bool(previous.get("had_drift"))
    is_drift = bool(issues)
    emitted = is_drift or was_drift
    stamp = time.time() if now is None else now
    if emitted:
        data.mkdir(parents=True, exist_ok=True)
        row = {
            "kind": "systemd-unit-drift",
            "status": "drift" if is_drift else "clear",
            "at": stamp,
            "units": list(issues),
            "issues": issues,
        }
        alerts = data / "discord-alerts.jsonl"
        with alerts.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    _write_json_atomic(state_path, {
        "fingerprint": fingerprint,
        "had_drift": is_drift,
        "checked_at": stamp,
    })
    return emitted


def _payload(statuses: dict[str, UnitStatus]) -> dict:
    return {
        "ok": not any(status.issues for status in statuses.values()),
        "units": {
            name: {
                "source": str(status.source_path),
                "installed": str(status.installed_path),
                "installed_kind": status.installed_kind,
                "content_match": status.content_match,
                "issues": list(status.issues),
                "notes": list(status.notes),
            }
            for name, status in sorted(statuses.items())
        },
    }


def main(argv: list[str] | None = None) -> int:
    root_default = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="audit or deploy memehound user-systemd definitions")
    parser.add_argument("--repo-root", default=str(root_default))
    parser.add_argument("--manifest")
    parser.add_argument("--unit-dir")
    parser.add_argument("--backup-root")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--json", action="store_true")
    check.add_argument("--no-runtime", action="store_true")
    check.add_argument("--alert", action="store_true")
    check.add_argument("--unit", action="append", default=[])
    deploy = sub.add_parser("deploy")
    deploy.add_argument("--json", action="store_true")
    deploy.add_argument("--unit", action="append", default=[])
    args = parser.parse_args(argv)

    root = Path(args.repo_root).resolve()
    manifest = Path(args.manifest or root / "systemd/units-manifest.json")
    unit_dir = Path(args.unit_dir or (
        Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        / "systemd/user"))
    backup_root = Path(args.backup_root or root / "data/systemd-unit-backups")
    specs = load_manifest(manifest, root)
    requested = set(args.unit)
    if requested:
        known = {spec.name for spec in specs}
        unknown = requested - known
        if unknown:
            parser.error("unknown unit(s): " + ", ".join(sorted(unknown)))
        specs = [spec for spec in specs if spec.name in requested]

    if args.command == "check":
        statuses = audit_units(
            specs, root, unit_dir, with_runtime=not args.no_runtime)
        payload = _payload(statuses)
        if args.alert:
            payload["alert_emitted"] = write_alert_transition(
                statuses, root / "data")
        if args.json:
            print(json.dumps(payload, sort_keys=True))
        else:
            for name, status in statuses.items():
                line = f"{name}: " + (", ".join(status.issues) or "ok")
                if status.notes:
                    line += " (" + ", ".join(status.notes) + ")"
                print(line)
        return 0 if payload["ok"] else 1

    result = deploy_units(specs, root, unit_dir, backup_root,
                          include_opt_in=bool(requested))
    payload = {
        "changed": list(result.changed),
        "restart_required": list(result.restart_required),
        "backup_dir": str(result.backup_dir) if result.backup_dir else None,
        "skipped_opt_in": list(result.skipped),
    }
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print("changed: " + (", ".join(result.changed) or "none"))
        print("restart required: "
              + (", ".join(result.restart_required) or "none"))
        if result.backup_dir:
            print(f"backup: {result.backup_dir}")
        if result.skipped:
            print("skipped opt-in (not installed; name it with --unit to "
                  "install): " + ", ".join(result.skipped))
    return 0
