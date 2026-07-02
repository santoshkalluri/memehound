"""Formatters, charts, config semantics."""
from memehound import config, ui


def test_fmt_price_subscript_notation():
    assert ui.fmt_price(3.427e-05) == "0.0₄3427"
    assert ui.fmt_price(1.3e-09) == "0.0₈13"
    assert ui.fmt_price(0.0523) == "0.0523"
    assert ui.fmt_price(3.45) == "3.45"
    assert ui.fmt_price(1234.5) == "1,234"
    assert ui.fmt_price(0) == "—"


def test_fmt_usd_and_age():
    assert ui.fmt_usd(13_523) == "13.5k"
    assert ui.fmt_usd(1_234_567) == "1.2M"
    assert ui.fmt_usd(999) == "999"
    assert ui.fmt_age(2) == "2m"
    assert ui.fmt_age(192) == "3h12m"
    assert ui.fmt_age(None) == "?"


def test_braille_chart_shape():
    lines = ui.braille_chart(list(range(10)), width=20, height=3)
    assert len(lines) == 3 and all(len(ln) == 20 for ln in lines)
    assert any(ch != " " for ln in lines for ch in ln)
    # degenerate inputs never crash
    assert ui.braille_chart([], 10, 2) == [" " * 10] * 2
    assert ui.braille_chart([5.0], 10, 2) == [" " * 10] * 2
    assert ui.braille_chart([3, 3, 3], 10, 2)[1]  # flat series ok


def test_meter_bands():
    assert ui.meter(100).plain.startswith("▰▰▰▰▰")
    assert ui.meter(0).plain.startswith("▱▱▱▱▱")


def test_config_defaults_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMEHOUND_RPC_URL", raising=False)
    monkeypatch.delenv("MEMEHOUND_HELIUS_KEY", raising=False)
    c = config.load(str(tmp_path / "none.yaml"))
    assert c.copy.max_sol_per_trade == 0.25
    assert c.exits.follow_leader_sell == "soft"
    monkeypatch.setenv("MEMEHOUND_HELIUS_KEY", "k123")
    c2 = config.load(str(tmp_path / "none.yaml"))
    assert "k123" in c2.rpc_url


def test_config_user_overrides(tmp_path):
    p = tmp_path / "u.yaml"
    p.write_text("copy:\n  base_sol: 0.5\nexits:\n  stop_loss_pct: -20\n")
    c = config.load(str(p))
    assert c.copy.base_sol == 0.5
    assert c.exits.stop_loss_pct == -20
    assert c.exits.take_profit_pct == 100     # untouched default survives
