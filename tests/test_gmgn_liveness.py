import json
import time


def test_exit_zero_invalid_json_is_failed_not_a_liveness_success(monkeypatch):
    import asyncio
    from memehound import gmgn_meter
    from memehound import sources as S

    class Proc:
        returncode = 0

        async def communicate(self):
            return b"not-json-at-all", b""

        def kill(self):
            return None

        async def wait(self):
            return None

    async def ready():
        return True

    async def no_wait(_weight):
        return None

    async def fake_exec(*_args, **_kwargs):
        return Proc()

    monkeypatch.setattr(S, "_gmgn_config_ok", ready)
    monkeypatch.setattr(S, "_gmgn_wait_for_budget", no_wait)
    monkeypatch.setattr(S.gmgn_budget, "should_refuse", lambda: False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    assert asyncio.run(S._gmgn_json(["market", "trending"])) is None
    snapshot = gmgn_meter.snapshot()
    assert snapshot["outcomes"]["failed"] == 1
    assert snapshot["outcomes"]["ok"] == 0
    assert snapshot["last_ok"] == 0


def test_meter_persists_last_success_separately_from_later_failures(tmp_path,
                                                                   monkeypatch):
    from memehound import gmgn_meter

    path = tmp_path / "gmgn-spent.json"
    monkeypatch.setattr(gmgn_meter, "STATE_PATH", str(path))
    monkeypatch.setattr(gmgn_meter, "_state", None)
    monkeypatch.setattr(gmgn_meter, "_last_flush", 0.0)

    gmgn_meter.record(["market", "trending"], "ok", 1, may_flush=False)
    first = gmgn_meter.snapshot()
    gmgn_meter.record(["market", "signal"], "failed", 3, may_flush=False)
    gmgn_meter.flush()

    saved = json.loads(path.read_text())
    assert first["last_ok"] > 0
    assert saved["last_ok"] == first["last_ok"]
    assert saved["last_attempt"] >= saved["last_ok"]


def test_direct_gmgn_health_uses_last_success_not_fresh_failed_meter(tmp_path):
    from memehound.feedhealth import gmgn_direct_row

    now = time.time()
    path = tmp_path / "gmgn-spent.json"
    path.write_text(json.dumps({
        "day": time.gmtime(now).tm_yday,
        "calls": 20,
        "outcomes": {"ok": 10, "failed": 10},
        "last_ok": now - 700,
        "last_attempt": now - 1,
        "updated": "fresh-but-failed",
    }))

    row = gmgn_direct_row(str(tmp_path), enabled=True, now=now)
    assert row["name"] == "gmgn-dir"
    assert row["state"] == "down"
    assert 699 <= row["age_s"] <= 701


def test_direct_gmgn_health_reports_disabled_without_poisoning_worst_state(tmp_path):
    from memehound.feedhealth import gmgn_direct_row, worst_state

    row = gmgn_direct_row(str(tmp_path), enabled=False, now=1000.0)
    assert row == {"name": "gmgn-dir", "age_s": None, "state": "off"}
    assert worst_state([row, {"state": "ok"}]) == "ok"


def test_pulse_sources_includes_direct_gmgn_liveness(tmp_path):
    from memehound.config import Section
    from memehound.feedhealth import source_rows

    rows = source_rows(str(tmp_path), now=1000.0, gmgn_enabled=True)
    by_name = {row["name"]: row for row in rows}
    assert by_name["gmgn-dir"]["state"] == "down"

    disabled = source_rows(str(tmp_path), now=1000.0, gmgn_enabled=False)
    assert {row["name"]: row for row in disabled}["gmgn-dir"]["state"] == "off"


def test_main_service_path_contains_the_configured_gmgn_cli_directory():
    from pathlib import Path

    unit = (Path(__file__).resolve().parents[1] / "systemd" /
            "memehound.service").read_text()
    assert "Environment=PATH=/home/user/.local/bin:" in unit


def test_diagnostics_reports_daemon_liveness_not_interactive_cli(tmp_path,
                                                                 cfg,
                                                                 monkeypatch):
    from memehound import diagnostics

    now = 10_000.0
    cfg._d["data_dir"] = str(tmp_path)
    cfg.gmgn._d["enabled"] = True
    (tmp_path / "gmgn-spent.json").write_text(json.dumps({
        "last_ok": now - 700,
        "last_attempt": now - 1,
    }))

    async def interactive_false_green():
        raise AssertionError("diagnostics must not probe the interactive PATH")

    monkeypatch.setattr("memehound.diagnostics.S._gmgn_config_ok",
                        interactive_false_green)
    row = __import__("asyncio").run(
        diagnostics._probe_gmgn(cfg, timeout_s=0.1, now=now))

    assert row.status == "WARN"
    assert "daemon" in row.detail
    assert "12m" in row.detail


def test_gmgn_direct_row_separates_attempt_success_and_invalid(tmp_path):
    """Category 1C: the health row carries the attempt/success/invalid
    split, the failure streak, the last outcome and how overdue the next
    attempt is — never the single word "ok" standing in for all of them.
    The state verdict still keys off last SUCCESS alone."""
    from memehound.feedhealth import GMGN_OK_S, gmgn_direct_row

    now = time.time()
    path = tmp_path / "gmgn-spent.json"
    path.write_text(json.dumps({
        "day": time.gmtime(now).tm_yday,
        "calls": 30,
        "outcomes": {"ok": 10, "failed": 20},
        "last_ok": now - 700,
        "last_attempt": now - 2,
        "last_invalid": now - 2,
        "consecutive_failures": 9,
        "last_outcome": "invalid",
    }))

    row = gmgn_direct_row(str(tmp_path), enabled=True, now=now)
    assert row["state"] == "down"                 # success age rules state
    assert 699 <= row["age_s"] <= 701
    assert 1 <= row["last_attempt_age_s"] <= 3
    assert 699 <= row["last_success_age_s"] <= 701
    assert 1 <= row["last_invalid_age_s"] <= 3
    assert row["consecutive_failures"] == 9
    assert row["last_outcome"] == "invalid"
    assert row["attempting"] is True              # trying but not succeeding
    assert row["due_age_s"] == 0.0                # attempts are on schedule

    idle = gmgn_direct_row(str(tmp_path), enabled=True,
                           now=now + GMGN_OK_S + 100)
    assert idle["due_age_s"] >= 100               # nobody even attempting


def test_gmgn_direct_row_without_new_fields_stays_readable(tmp_path):
    from memehound.feedhealth import gmgn_direct_row

    now = time.time()
    (tmp_path / "gmgn-spent.json").write_text(json.dumps({
        "last_ok": now - 10,
    }))
    row = gmgn_direct_row(str(tmp_path), enabled=True, now=now)
    assert row["state"] == "ok"
    assert row["last_attempt_age_s"] is None
    assert row["last_invalid_age_s"] is None
    assert row["consecutive_failures"] == 0
    assert row["attempting"] is False


def test_pulse_sources_marks_attempting_but_failing_gmgn(tmp_path, cfg):
    """The pulse SOURCES panel must not read as a quiet feed when the
    daemon is attempting and failing: the age gets an '!' marker."""
    import json as _json

    from rich.console import Console

    from memehound.pulse import _sources

    now = time.time()
    cfg._d["data_dir"] = str(tmp_path)
    cfg.gmgn._d["enabled"] = True
    (tmp_path / "gmgn-spent.json").write_text(_json.dumps({
        "day": time.gmtime(now).tm_yday,
        "last_ok": now - 700,
        "last_attempt": now - 2,
        "last_invalid": now - 2,
        "consecutive_failures": 9,
        "last_outcome": "invalid",
    }))

    console = Console(record=True, width=100)
    console.print(_sources(str(tmp_path), cfg))
    out = console.export_text()
    assert "gmgn-dir" in out
    assert "!" in out
