"""pulse must render from published files alone — including when none of
them exist yet (fresh box) — and never construct the engine."""
from rich.console import Console

from memehound.config import Section
from memehound.pulse import build_pulse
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
