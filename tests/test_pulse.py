"""pulse must render from published files alone — including when none of
them exist yet (fresh box) — and never construct the engine."""
import json
from pathlib import Path

from rich.console import Console

from memehound.config import Section
from memehound.pulse import (build_pulse, service_health_panel,
                             service_viewport_rows)
from memehound.servicehealth import HealthSnapshot, ServiceRow


def cfg(data_dir):
    return Section({"data_dir": str(data_dir),
                    "copy": {"paper_daily_sol_budget": 25.0},
                    "launch": {"tape_mb_per_day": 1500},
                    "tracker": {"ws_mb_per_day": 1500},
                    "rpc_day_call_budget": 150000})


def render(tmp_path):
    console = Console(record=True, width=120)
    console.print(build_pulse(str(tmp_path), cfg(tmp_path)))
    return console.export_text()


def test_renders_on_empty_data_dir(tmp_path):
    out = render(tmp_path)
    assert "memehound pulse" in out and "GHOST VS REAL" in out


def test_service_health_failure_banner_is_on_page_five(tmp_path):
    health = HealthSnapshot(checked_at=100.0, rows=(ServiceRow(
        name="gmgn-wallet.service", expected="enabled",
        actual="active/running", severity="fail", restarts=0,
        last_output_at=9.0, reason="last row 91s old"),))
    console = Console(record=True, width=120)
    layout = build_pulse(str(tmp_path), cfg(tmp_path), health=health)
    console.print(layout)
    assert "SYSTEM FAIL: gmgn-wallet.service: last row 91s old" in console.export_text()
    assert layout["health"].size == 1


def _manifest_health_snapshot():
    manifest = json.loads((Path(__file__).parents[1]
                           / "systemd/units-manifest.json").read_text())
    severities = ("ok", "warn", "fail")
    return HealthSnapshot(checked_at=1000.0, rows=tuple(
        ServiceRow(unit["name"], unit["expected_state"], "active/running",
                   severities[index % 3], index, 1000.0 - index * 60,
                   f"reason {index}")
        for index, unit in enumerate(manifest["units"])))


def test_services_table_lists_every_manifest_unit_and_all_columns():
    snapshot = _manifest_health_snapshot()
    console = Console(record=True, width=180)
    console.print(service_health_panel(snapshot))
    out = console.export_text()
    assert all(row.name in out for row in snapshot.rows)
    assert all(heading in out for heading in (
        "unit", "expected", "actual", "restarts", "last useful output",
        "status / reason"))


def test_services_table_sorts_failures_then_warnings_then_healthy():
    snapshot = HealthSnapshot(checked_at=1000.0, rows=(
        ServiceRow("healthy.service", "enabled", "active/running", "ok", 0,
                   1000.0, "running"),
        ServiceRow("warning.service", "disabled", "active/running", "warn", 2,
                   None, "active but disabled"),
        ServiceRow("process-fail.service", "enabled", "inactive/dead", "fail", 3,
                   None, "inactive (expected running)"),
        ServiceRow("work-fail.service", "enabled", "active/running", "fail", 1,
                   100.0, "running; last useful output 15m ago"),))
    console = Console(record=True, width=180)
    console.print(service_health_panel(snapshot))
    out = console.export_text()
    assert out.index("process-fail.service") < out.index("warning.service")
    assert out.index("work-fail.service") < out.index("warning.service")
    assert out.index("warning.service") < out.index("healthy.service")
    assert "inactive (expected running)" in out
    assert "running; last useful output 15m ago" in out
    assert "15m" in out and "never" in out


def test_services_layout_keeps_existing_critical_status_reachable(tmp_path):
    console = Console(record=True, width=180, height=80)
    console.print(build_pulse(str(tmp_path), cfg(tmp_path), height=console.height,
                              health=_manifest_health_snapshot()))
    out = console.export_text()
    assert "SERVICES" in out and "GOVERNORS" in out
    assert "EXPERIMENTS" in out and "SOURCES" in out
    assert all(len(line) <= console.width for line in out.splitlines())


def test_services_pages_reach_every_unit_at_supported_terminal_heights(tmp_path):
    snapshot = _manifest_health_snapshot()
    expected = {row.name for row in snapshot.rows}
    for height in (25, 34, 42, 60):
        visible = service_viewport_rows(height)
        seen = set()
        for scroll in range(0, len(snapshot.rows), visible):
            console = Console(record=True, width=240)
            console.print(service_health_panel(snapshot, scroll=scroll,
                                                max_rows=visible))
            out = console.export_text()
            seen.update(name for name in expected if name in out)
            assert f"/{len(snapshot.rows)}" in out
        assert seen == expected
        console = Console(record=True, width=180, height=height)
        console.print(build_pulse(str(tmp_path), cfg(tmp_path), height=height,
                                  health=snapshot, service_scroll=0))
        out = console.export_text()
        assert all(word in out for word in
                   ("SERVICES", "GOVERNORS", "EXPERIMENTS", "SOURCES"))


def test_services_scrolled_window_keeps_full_failure_reason():
    snapshot = HealthSnapshot(checked_at=1000.0, rows=tuple(
        ServiceRow(f"unit-{i:02}.service", "enabled", "inactive/dead",
                   "fail", i, None, f"complete failure reason {i:02}")
        for i in range(12)))
    console = Console(record=True, width=180)
    console.print(service_health_panel(snapshot, scroll=8, max_rows=4))
    out = console.export_text()
    assert "9-12/12" in out
    assert all(f"complete failure reason {i:02}" in out for i in range(8, 12))


def test_renders_with_data(tmp_path):
    import json
    (tmp_path / "trader_state.json").write_text(json.dumps({
        "positions": {"M": {}}, "day_realized_usd": 5.5,
        "closed": [{"realized_usd": 3.0, "closed": 100.0}],
        "equity": [[0, 120.0]],
        "shadow": [{"kind": "green", "p0": 1, "p60": 2, "p240": None}]}))
    (tmp_path / "ghost_state.json").write_text(json.dumps({"pos": {
        "M": {"state": "open", "invested": 10, "banked": 0, "tokens": 5,
              "last_px": 3.0, "opened": 50.0}}}))
    (tmp_path / "waves.json").write_text(json.dumps({"waves": [
        {"word": "ansem", "score": 2.1, "n": 100, "traction": True,
         "tg": True}]}))
    (tmp_path / "tape-spent.json").write_text('{"day": 1, "mb": 750}')
    out = render(tmp_path)
    assert "ansem" in out and "GOVERNORS" in out
