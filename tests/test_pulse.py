"""pulse must render from published files alone — including when none of
them exist yet (fresh box) — and never construct the engine."""
import json
from pathlib import Path

from rich.console import Console

from memehound.config import Section
from memehound.pulse import (build_pulse, service_health_panel,
                             service_viewport_rows)
from memehound.servicehealth import HealthSnapshot, ServiceRow
from memehound.shadow_store import ShadowEvidenceStore


def cfg(data_dir):
    return Section({"data_dir": str(data_dir),
                    "copy": {"paper_daily_sol_budget": 25.0},
                    "launch": {"tape_mb_per_day": 1500},
                    "tracker": {"ws_mb_per_day": 1500},
                    "rpc_day_call_budget": 150000})


def render(tmp_path, health=None):
    console = Console(record=True, width=120)
    layout = build_pulse(str(tmp_path), cfg(tmp_path), health=health)
    console.print(layout)
    return layout, console.export_text()


def test_renders_on_empty_data_dir(tmp_path):
    _layout, out = render(tmp_path)
    assert "memehound pulse" in out and "GHOST VS REAL" in out


def test_service_health_failure_banner_is_on_page_five(tmp_path):
    health = HealthSnapshot(checked_at=100.0, rows=(ServiceRow(
        name="gmgn-wallet.service", expected="enabled",
        actual="active/running", severity="fail", restarts=0,
        last_output_at=9.0, reason="last row 91s old"),))

    layout, out = render(tmp_path, health=health)

    assert "SYSTEM FAIL: gmgn-wallet.service: last row 91s old" in out
    assert layout["health"].size == 1


def _manifest_health_snapshot():
    manifest = json.loads((Path(__file__).parents[1]
                           / "systemd/units-manifest.json").read_text())
    severities = ("ok", "warn", "fail")
    return HealthSnapshot(checked_at=1000.0, rows=tuple(
        ServiceRow(
            name=unit["name"], expected=unit["expected_state"],
            actual="active/running", severity=severities[index % 3],
            restarts=index, last_output_at=1000.0 - index * 60,
            reason=f"reason {index}")
        for index, unit in enumerate(manifest["units"])
    ))


def test_services_table_lists_every_manifest_unit_and_all_columns():
    snapshot = _manifest_health_snapshot()
    console = Console(record=True, width=180)
    console.print(service_health_panel(snapshot))
    out = console.export_text()

    for row in snapshot.rows:
        assert row.name in out
    for heading in ("unit", "expected", "actual", "restarts",
                    "last useful output", "status / reason"):
        assert heading in out


def test_services_table_sorts_failures_then_warnings_then_healthy():
    snapshot = HealthSnapshot(checked_at=1000.0, rows=(
        ServiceRow("healthy.service", "enabled", "active/running", "ok",
                   0, 1000.0, "running"),
        ServiceRow("warning.service", "disabled", "active/running", "warn",
                   2, None, "active but disabled"),
        ServiceRow("process-fail.service", "enabled", "inactive/dead", "fail",
                   3, None, "inactive (expected running)"),
        ServiceRow("work-fail.service", "enabled", "active/running", "fail",
                   1, 100.0, "running; last useful output 15m ago"),
    ))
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
    console.print(build_pulse(
        str(tmp_path), cfg(tmp_path), height=console.height,
        health=_manifest_health_snapshot()))
    out = console.export_text()

    assert "SERVICES" in out
    assert "GOVERNORS" in out
    assert "EXPERIMENTS" in out
    assert "SOURCES" in out
    assert all(len(line) <= console.width for line in out.splitlines())


def test_services_pages_reach_every_unit_at_supported_terminal_heights(tmp_path):
    snapshot = _manifest_health_snapshot()
    expected = {row.name for row in snapshot.rows}

    for height in (25, 34, 42, 60):
        visible = service_viewport_rows(height)
        seen = set()
        for scroll in range(0, len(snapshot.rows), visible):
            console = Console(record=True, width=240)
            console.print(service_health_panel(
                snapshot, scroll=scroll, max_rows=visible))
            out = console.export_text()
            seen.update(name for name in expected if name in out)
            assert f"/{len(snapshot.rows)}" in out
        assert seen == expected, (height, expected - seen)

        console = Console(record=True, width=180, height=height)
        console.print(build_pulse(
            str(tmp_path), cfg(tmp_path), height=height, health=snapshot,
            service_scroll=0))
        composed = console.export_text()
        assert "SERVICES" in composed
        assert "GOVERNORS" in composed
        assert "EXPERIMENTS" in composed
        assert "SOURCES" in composed


def test_services_scrolled_window_keeps_full_failure_reason():
    snapshot = HealthSnapshot(checked_at=1000.0, rows=tuple(
        ServiceRow(f"unit-{i:02}.service", "enabled", "inactive/dead",
                   "fail", i, None, f"complete failure reason {i:02}")
        for i in range(12)))
    console = Console(record=True, width=180)
    console.print(service_health_panel(snapshot, scroll=8, max_rows=4))
    out = console.export_text()

    assert "9-12/12" in out
    for i in range(8, 12):
        assert f"complete failure reason {i:02}" in out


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
    _layout, out = render(tmp_path)
    assert "ansem" in out and "GOVERNORS" in out


def test_v2_jupiter_meter_never_falls_back_to_corrupt_legacy_total(tmp_path):
    (tmp_path / "jupiter-spent-v2.json").write_text(
        '{"day":222,"calls":0,"outcomes":{"ok":0,"failed":0},'
        '"purposes":{}}')
    (tmp_path / "jupiter-spent.json").write_text(
        '{"day":222,"calls":121258,"purposes":{}}')
    _layout, out = render(tmp_path)
    assert "121,258" not in out


def test_experiments_show_only_active_evidence_era(tmp_path):
    export = tmp_path / "shadow-scored.jsonl"
    export.write_text(json.dumps({
        "mint": "OLD", "symbol": "OLD", "kind": "LEGACY",
        "t0": 200.0, "p0": 1.0, "p15": 2.0, "p60": 2.0,
        "p240": 2.0, "f": {},
    }) + "\n")
    store = ShadowEvidenceStore(
        str(tmp_path / "shadow-evidence.sqlite"), str(export), writable=True)
    active = store.insert_mark({
        "mint": "NEW", "symbol": "NEW", "kind": "ACTIVE",
        "t0": 100.0, "p0": 1.0, "f": {},
    })
    assert active is not None
    assert store.force_outcome(active["mark_id"], "p60", price=2.0,
                               observed_at=3700.0)
    assert store.force_outcome(active["mark_id"], "p240", price=2.0,
                               observed_at=14500.0)
    store.close()

    _layout, out = render(tmp_path)
    assert "ACTIVE" in out
    assert "LEGACY" not in out


# ---- category 1B port: daemon-authored discovery rows on the pulse page

def _discovery_cfg(data_dir):
    section = cfg(data_dir)
    section._d["discovery"] = {"inbox_enabled": True}
    return section


def _diag_row(name, status, detail):
    from memehound.diagnostics import DiagnosticRow
    return DiagnosticRow("discovery", name, status, detail)


def test_pulse_renders_discovery_health_without_owning_the_scanner(tmp_path):
    rows = [
        _diag_row("discovery gmgn-market", "WARN",
                  "due 5s ago; attempt 10s ago; success 40s ago; "
                  "failure 10s ago (1)"),
        _diag_row("discovery inbox", "OK",
                  "pending 3/5000, due 2, parked 1, retrying 2, oldest 40s; "
                  "acked 7, expired 4, shed 0, capacity-refused 0"),
    ]
    console = Console(record=True, width=180, height=60)

    console.print(build_pulse(
        str(tmp_path), _discovery_cfg(tmp_path), height=60,
        discovery_rows=rows))
    out = console.export_text()

    assert "discovery gmgn-market" in out
    assert "success 40s ago" in out
    assert "pending 3/5000" in out


def test_pulse_bounds_discovery_rows_to_requested_limit(tmp_path):
    from memehound.pulse import _sources
    rows = [_diag_row(f"discovery source-{index}", "OK", "due now")
            for index in range(8)]
    console = Console(record=True, width=180, height=60)

    console.print(_sources(
        str(tmp_path), _discovery_cfg(tmp_path), max_rows=3,
        discovery_rows=rows))
    out = console.export_text()

    assert "source-0" in out
    assert "source-2" in out
    assert "source-3" not in out


def test_pulse_omits_discovery_rows_when_the_inbox_is_off(tmp_path):
    rows = [_diag_row("discovery inbox", "OK", "pending 3/5000")]
    console = Console(record=True, width=180, height=60)

    console.print(build_pulse(
        str(tmp_path), cfg(tmp_path), height=60, discovery_rows=rows))
    out = console.export_text()

    assert "pending 3/5000" not in out
