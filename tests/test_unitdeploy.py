import json
import subprocess
import sys
from pathlib import Path

import pytest

from memehound.unitdeploy import (
    DeploymentError,
    apply_runtime_status,
    compare_files,
    deploy_units,
    load_manifest,
    write_alert_transition,
)


REPO = Path(__file__).resolve().parent.parent


def _manifest(path: Path, units: list[dict]) -> Path:
    path.write_text(json.dumps({"version": 1, "units": units}))
    return path


def test_manifest_rejects_duplicate_names_and_sources_outside_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "systemd").mkdir()
    (root / "systemd/a.service").write_text("[Service]\nExecStart=/bin/true\n")

    duplicate = _manifest(root / "manifest.json", [
        {"name": "a.service", "source": "systemd/a.service",
         "expected_state": "static"},
        {"name": "a.service", "source": "systemd/a.service",
         "expected_state": "static"},
    ])
    with pytest.raises(ValueError, match="duplicate unit"):
        load_manifest(duplicate, root)

    escaped = _manifest(root / "manifest.json", [
        {"name": "passwd.service", "source": "../../etc/passwd",
         "expected_state": "static"},
    ])
    with pytest.raises(ValueError, match="outside repository"):
        load_manifest(escaped, root)


def test_compare_files_names_every_drift_shape(tmp_path):
    root = tmp_path / "repo"
    units = tmp_path / "installed"
    (root / "systemd").mkdir(parents=True)
    units.mkdir()
    for name, body in {
        "clean.service": "clean\n",
        "different.service": "wanted\n",
        "linked.service": "linked\n",
        "missing.service": "missing\n",
    }.items():
        (root / "systemd" / name).write_text(body)
    (units / "clean.service").write_text("clean\n")
    (units / "different.service").write_text("installed\n")
    (units / "linked-target").write_text("linked\n")
    (units / "linked.service").symlink_to(units / "linked-target")
    manifest = _manifest(root / "manifest.json", [
        {"name": name, "source": f"systemd/{name}",
         "expected_state": "static"}
        for name in ("clean.service", "different.service",
                     "linked.service", "missing.service")
    ])

    result = compare_files(load_manifest(manifest, root), root, units)

    assert result["clean.service"].issues == ()
    assert result["different.service"].issues == ("content-drift",)
    assert result["linked.service"].content_match is True
    assert result["linked.service"].issues == ("installed-is-link",)
    assert result["missing.service"].issues == ("installed-missing",)


def test_live_manifest_has_one_canonical_source_for_intended_units():
    specs = load_manifest(REPO / "systemd/units-manifest.json", REPO)
    names = {spec.name for spec in specs}
    states = {spec.name: spec.expected_state for spec in specs}
    # 48 = 45 + memehound-fomo-feed.service (phase C3, manifested opt-in)
    #        + memehound-narrative-digest.service/.timer (manifested opt-in)
    assert len(specs) == 48
    assert states["memehound-fomo-feed.service"] == "opt-in"
    assert "memehound.service" in names
    assert states["memehound-dune-pull.service"] == "disabled"
    assert "gmgn-wallet.service" in names
    assert "memehound-unit-drift.timer" in names
    assert "memehound-pulse.timer" in names
    assert states["memehound-pulse.service"] == "static"
    assert states["memehound-tape.service"] == "enabled"
    assert "memehound-v2-warden.service" not in names
    assert "gmgn-x-cdp.service" not in names
    assert all((REPO / spec.source).is_file() for spec in specs)


class _Runner:
    def __init__(self, verify_rc=0, active=True):
        self.verify_rc = verify_rc
        self.active = active
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(tuple(argv))
        if argv[0] == "systemd-analyze":
            return subprocess.CompletedProcess(argv, self.verify_rc, "", "bad unit")
        if argv[-2:] == ["is-active", "a.service"]:
            return subprocess.CompletedProcess(
                argv, 0 if self.active else 3,
                "active\n" if self.active else "inactive\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")


def _deploy_fixture(tmp_path):
    root = tmp_path / "repo"
    units = tmp_path / "installed"
    backups = tmp_path / "backups"
    (root / "systemd").mkdir(parents=True)
    units.mkdir()
    (root / "systemd/a.service").write_text(
        "[Service]\nExecStart=/bin/true\n")
    (units / "a.service").write_text("old definition\n")
    manifest = _manifest(root / "manifest.json", [{
        "name": "a.service", "source": "systemd/a.service",
        "expected_state": "static",
    }])
    return root, units, backups, load_manifest(manifest, root)


def test_deploy_validates_backs_up_reloads_and_never_restarts(tmp_path):
    root, units, backups, specs = _deploy_fixture(tmp_path)
    runner = _Runner(active=True)

    result = deploy_units(
        specs, root, units, backups, runner=runner,
        stamp="20260809-210000")

    assert (units / "a.service").read_text() == (
        "[Service]\nExecStart=/bin/true\n")
    assert (backups / "20260809-210000/a.service").read_text() == (
        "old definition\n")
    assert result.changed == ("a.service",)
    assert result.restart_required == ("a.service",)
    assert runner.calls[0][0:3] == (
        "systemd-analyze", "--user", "verify")
    assert ("systemctl", "--user", "daemon-reload") in runner.calls
    forbidden = {"restart", "start", "stop", "enable", "disable"}
    assert not any(forbidden.intersection(call) for call in runner.calls)


def test_failed_source_validation_changes_nothing(tmp_path):
    root, units, backups, specs = _deploy_fixture(tmp_path)
    runner = _Runner(verify_rc=1)

    with pytest.raises(DeploymentError, match="source verification failed"):
        deploy_units(specs, root, units, backups, runner=runner)

    assert (units / "a.service").read_text() == "old definition\n"
    assert not backups.exists()
    assert len(runner.calls) == 1


def test_runtime_status_adds_enablement_and_reload_drift(tmp_path):
    root, units, _backups, specs = _deploy_fixture(tmp_path)
    (units / "a.service").write_text(
        "[Service]\nExecStart=/bin/true\n")
    files = compare_files(specs, root, units)

    result = apply_runtime_status(files, specs, {
        "a.service": {
            "UnitFileState": "enabled",
            "NeedDaemonReload": "yes",
        },
    })

    assert result["a.service"].issues == (
        "unexpected-state:enabled!=static", "daemon-reload-needed")


def test_check_cli_emits_machine_readable_drift(tmp_path):
    root, units, backups, _specs = _deploy_fixture(tmp_path)
    proc = subprocess.run([
        sys.executable, str(REPO / "scripts/systemd-units.py"),
        "--repo-root", str(root),
        "--manifest", str(root / "manifest.json"),
        "--unit-dir", str(units),
        "--backup-root", str(backups),
        "check", "--json", "--no-runtime",
    ], text=True, capture_output=True)

    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["units"]["a.service"]["issues"] == ["content-drift"]


def test_legacy_installers_use_manifest_deployer_and_one_canonical_main_unit():
    main_installer = (REPO / "install-service.sh").read_text()
    bridge_installer = (
        REPO / "scripts/install-gmgn-x-bridge-service.sh").read_text()
    assert "scripts/systemd-units.py deploy --unit memehound.service" in (
        main_installer)
    assert "systemd-units.py" in bridge_installer
    assert "deploy --unit" in bridge_installer
    assert not (REPO / "memehound.service").exists()
    assert (REPO / "systemd/memehound.service").is_file()


def test_fomo_discovery_sidecar_is_manifested_but_opt_in():
    manifest = json.loads((REPO / "systemd/units-manifest.json").read_text())
    rows = {row["name"]: row for row in manifest["units"]}
    row = rows["memehound-fomo-discovery.service"]

    assert row["expected_state"] == "opt-in"
    unit = (REPO / row["source"]).read_text()
    assert "/home/user/private_feeds/scripts/fomo_discovery_collect.py" in unit
    assert "--interval 300" in unit
    # phase C3 hardening: restart policy + journal identity
    assert "Restart=on-failure" in unit
    assert "RestartSec=30" in unit
    assert "SyslogIdentifier=memehound-fomo-discovery" in unit


def test_fomo_feed_sidecar_is_manifested_opt_in_with_bounded_profile():
    """The prices-fast collector's ToS-bounded profile is pinned IN THE
    UNIT: two connections with a per-socket --limit 100, read-only paths, no
    trade routes. The unit is a repo file only — enable happens at deploy
    on the owner's word."""
    manifest = json.loads((REPO / "systemd/units-manifest.json").read_text())
    rows = {row["name"]: row for row in manifest["units"]}
    row = rows["memehound-fomo-feed.service"]

    assert row["expected_state"] == "opt-in"
    unit = (REPO / row["source"]).read_text()
    assert "/home/user/private_feeds/scripts/fomo_memehound_feed.py" in unit
    assert "--sockets 2" in unit
    assert "--limit 100" in unit
    assert "--pace-ms 20" in unit
    assert "exactly TWO websocket" in unit
    assert "Restart=on-failure" in unit
    assert "RestartSec=30" in unit
    assert "SyslogIdentifier=memehound-fomo-feed" in unit
    # no credential material may ride the unit file
    for forbidden in ("token", "session-file", "password", "Authorization"):
        assert forbidden not in unit, forbidden


def test_alert_transition_emits_drift_once_then_one_recovery(tmp_path):
    root, units, _backups, specs = _deploy_fixture(tmp_path)
    data = tmp_path / "data"
    drift = compare_files(specs, root, units)

    assert write_alert_transition(drift, data, now=100.0) is True
    assert write_alert_transition(drift, data, now=101.0) is False

    (units / "a.service").write_text(
        "[Service]\nExecStart=/bin/true\n")
    clean = compare_files(specs, root, units)
    assert write_alert_transition(clean, data, now=102.0) is True
    assert write_alert_transition(clean, data, now=103.0) is False

    rows = [json.loads(line) for line in
            (data / "discord-alerts.jsonl").read_text().splitlines()]
    assert [row["status"] for row in rows] == ["drift", "clear"]
    assert rows[0]["kind"] == "systemd-unit-drift"
    assert rows[0]["units"] == ["a.service"]


# ---------------------------------------------------------------------------
# "opt-in" units: manifested, installed only on the owner's word. Not
# installed = reported, not a failure (the unit-drift timer must not sit in
# `failed` forever over a sidecar that is dark by design). Installed but
# drifted = still a failure + alert, exactly like any other unit.
# ---------------------------------------------------------------------------

def _opt_in_fixture(tmp_path, *, install_b=None):
    root = tmp_path / "repo"
    units = tmp_path / "installed"
    backups = tmp_path / "backups"
    (root / "systemd").mkdir(parents=True)
    units.mkdir()
    (root / "systemd/a.service").write_text("[Service]\nExecStart=/bin/true\n")
    (units / "a.service").write_text("[Service]\nExecStart=/bin/true\n")
    (root / "systemd/b.service").write_text("[Service]\nExecStart=/bin/b\n")
    if install_b is not None:
        (units / "b.service").write_text(install_b)
    manifest = _manifest(root / "manifest.json", [
        {"name": "a.service", "source": "systemd/a.service",
         "expected_state": "static"},
        {"name": "b.service", "source": "systemd/b.service",
         "expected_state": "opt-in"},
    ])
    return root, units, backups, load_manifest(manifest, root)


def _check_cli(root, units, backups, *extra):
    return subprocess.run([
        sys.executable, str(REPO / "scripts/systemd-units.py"),
        "--repo-root", str(root), "--manifest", str(root / "manifest.json"),
        "--unit-dir", str(units), "--backup-root", str(backups),
        "check", "--json", "--no-runtime", *extra,
    ], text=True, capture_output=True)


def test_opt_in_not_installed_is_reported_not_failed(tmp_path):
    root, units, backups, specs = _opt_in_fixture(tmp_path)

    files = compare_files(specs, root, units)
    assert files["b.service"].issues == ()
    assert files["b.service"].notes == ("opt-in-not-installed",)
    assert files["b.service"].installed_kind == "missing"
    assert files["a.service"].issues == ()

    proc = _check_cli(root, units, backups, "--alert")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["units"]["b.service"]["notes"] == ["opt-in-not-installed"]
    assert payload["alert_emitted"] is False
    assert not (root / "data/discord-alerts.jsonl").exists()


def test_opt_in_installed_content_drift_still_fails_and_alerts(tmp_path):
    root, units, backups, _specs = _opt_in_fixture(
        tmp_path, install_b="stale copy\n")

    proc = _check_cli(root, units, backups, "--alert")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["units"]["b.service"]["issues"] == ["content-drift"]
    assert payload["alert_emitted"] is True
    rows = [json.loads(line) for line in
            (root / "data/discord-alerts.jsonl").read_text().splitlines()]
    assert rows[0]["kind"] == "systemd-unit-drift"
    assert rows[0]["issues"] == {"b.service": ["content-drift"]}


def test_opt_in_runtime_state_is_the_owners_choice(tmp_path):
    root, units, _backups, specs = _opt_in_fixture(
        tmp_path, install_b="[Service]\nExecStart=/bin/b\n")
    files = compare_files(specs, root, units)
    for actual in ("enabled", "disabled"):
        result = apply_runtime_status(files, specs, {
            "b.service": {"UnitFileState": actual, "NeedDaemonReload": "no"}})
        assert result["b.service"].issues == ()
        assert f"opt-in-installed:{actual}" in result["b.service"].notes
    result = apply_runtime_status(files, specs, {
        "b.service": {"UnitFileState": "enabled", "NeedDaemonReload": "yes"}})
    assert result["b.service"].issues == ("daemon-reload-needed",)


def test_opt_in_missing_unit_is_deployed_only_when_asked(tmp_path):
    root, units, backups, specs = _opt_in_fixture(tmp_path)
    runner = _Runner()

    result = deploy_units(specs, root, units, backups, runner=runner)
    assert result.changed == ()
    assert result.skipped == ("b.service",)
    assert not (units / "b.service").exists()

    result = deploy_units(specs, root, units, backups, runner=runner,
                          include_opt_in=True, stamp="s1")
    assert result.changed == ("b.service",)
    assert result.skipped == ()
    assert (units / "b.service").read_text() == "[Service]\nExecStart=/bin/b\n"
    forbidden = {"restart", "start", "stop", "enable", "disable"}
    assert not any(forbidden.intersection(call) for call in runner.calls)


def test_manifest_rejects_unknown_state_but_accepts_opt_in(tmp_path):
    root = tmp_path / "repo"
    (root / "systemd").mkdir(parents=True)
    (root / "systemd/x.service").write_text("[Service]\n")
    ok = _manifest(root / "m.json", [{"name": "x.service",
                                      "source": "systemd/x.service",
                                      "expected_state": "opt-in"}])
    assert load_manifest(ok, root)[0].expected_state == "opt-in"
    bad = _manifest(root / "b.json", [{"name": "x.service",
                                       "source": "systemd/x.service",
                                       "expected_state": "maybe"}])
    with pytest.raises(ValueError, match="invalid expected state"):
        load_manifest(bad, root)


def test_live_manifest_marks_only_the_fomo_sidecars_and_digest_opt_in():
    specs = load_manifest(REPO / "systemd/units-manifest.json", REPO)
    opt_in = sorted(s.name for s in specs if s.expected_state == "opt-in")
    assert opt_in == ["memehound-fomo-discovery.service",
                      "memehound-fomo-feed.service",
                      "memehound-narrative-digest.service",
                      "memehound-narrative-digest.timer"]
