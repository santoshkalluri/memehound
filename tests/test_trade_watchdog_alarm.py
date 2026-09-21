"""trade-watchdog loud row (audit 2026-09-21, record A §2).

For nine days `run.py trade-watchdog` printed "no new buys in last 15m"
every 15 minutes and appended a note nobody reads. 900 consecutive
misses changed nothing. Now: after N consecutive empty windows (default
8 = 2 hours) it writes ONE discord-alerts.jsonl row the pusher renders as
TRADING DEAD, then stays quiet until buys resume, when it writes one
TRADING RESUMED row. State lives in data/trade-watchdog-state.json so a
watchdog restart does not re-fire or forget.
"""
import json
from types import SimpleNamespace

from memehound.app import (
    trade_watchdog_alarm,
    trade_watchdog_alarm_tick,
    WATCHDOG_STATE_FILE,
)
from memehound.discordbot import embed_alert

NOW = 1_790_000_000.0
W = 15 * 60.0


def _report(opens, i=0):
    return {"now": NOW + i * W, "since": NOW + i * W - W,
            "interval_min": 15.0, "open_count": opens,
            "opens": [{"mint": "M", "symbol": "SYM"}] * opens,
            "open_positions": 38, "greens": 3, "flags": [],
            "skip_reasons": {}, "audit_rows": 100}


def test_eight_empty_windows_one_row_then_silence_then_resumed():
    state = {}
    for i in range(7):
        assert trade_watchdog_alarm(state, _report(0, i), dead_windows=8,
                                    now=NOW + i * W) is None
    row = trade_watchdog_alarm(state, _report(0, 7), dead_windows=8,
                               now=NOW + 7 * W)
    assert row is not None
    assert row["kind"] == "pulse" and row["failures"] == ["trading-dead"]
    assert "8 windows" in row["detail"]["trading-dead"]
    assert "2.0h" in row["detail"]["trading-dead"]
    embed = embed_alert(row)
    assert embed is not None and "TRADING DEAD" in embed["title"]
    # 9th, 10th ... empty windows: quiet
    for i in (8, 9, 10):
        assert trade_watchdog_alarm(state, _report(0, i), dead_windows=8,
                                    now=NOW + i * W) is None
    assert state["empty_windows"] == 11 and state["alarmed"] is True
    # a buy: one resumed row, counter reset
    resumed = trade_watchdog_alarm(state, _report(1, 11), dead_windows=8,
                                   now=NOW + 11 * W)
    assert resumed is not None
    assert resumed["failures"] == ["trading-resumed"]
    embed = embed_alert(resumed)
    assert embed is not None and "RESUMED" in embed["title"]
    assert state["empty_windows"] == 0 and state["alarmed"] is False
    # buys keep flowing: nothing more
    assert trade_watchdog_alarm(state, _report(2, 12), dead_windows=8,
                                now=NOW + 12 * W) is None
    # a fresh run of empties re-arms from zero
    for i in range(13, 20):
        assert trade_watchdog_alarm(state, _report(0, i), dead_windows=8,
                                    now=NOW + i * W) is None
    assert trade_watchdog_alarm(state, _report(0, 20), dead_windows=8,
                                now=NOW + 20 * W) is not None


def test_buy_before_threshold_resets_without_a_row():
    state = {}
    for i in range(5):
        trade_watchdog_alarm(state, _report(0, i), dead_windows=8,
                             now=NOW + i * W)
    assert trade_watchdog_alarm(state, _report(1, 5), dead_windows=8,
                                now=NOW + 5 * W) is None
    assert state["empty_windows"] == 0


def test_tick_persists_state_and_appends_exactly_one_row(tmp_path):
    cfg = SimpleNamespace(data_dir=str(tmp_path),
                          trade_watchdog=SimpleNamespace(dead_windows=8))
    rows_written = []
    for i in range(9):
        rows_written.append(
            trade_watchdog_alarm_tick(cfg, _report(0, i), now=NOW + i * W))
    assert [r is not None for r in rows_written] == [False] * 7 + [True, False]
    alerts = [json.loads(l) for l in
              (tmp_path / "discord-alerts.jsonl").read_text().splitlines()]
    assert len(alerts) == 1 and alerts[0]["failures"] == ["trading-dead"]
    state = json.loads((tmp_path / WATCHDOG_STATE_FILE).read_text())
    assert state["empty_windows"] == 9 and state["alarmed"] is True
    assert trade_watchdog_alarm_tick(cfg, _report(1, 9),
                                     now=NOW + 9 * W)["failures"] == [
        "trading-resumed"]
    alerts = [json.loads(l) for l in
              (tmp_path / "discord-alerts.jsonl").read_text().splitlines()]
    assert len(alerts) == 2


def test_tick_reads_dead_windows_from_config_with_default(tmp_path):
    cfg = SimpleNamespace(data_dir=str(tmp_path))       # no block at all
    got = [trade_watchdog_alarm_tick(cfg, _report(0, i), now=NOW + i * W)
           for i in range(8)]
    assert [r is not None for r in got] == [False] * 7 + [True]
    cfg = SimpleNamespace(data_dir=str(tmp_path / "b"),
                          trade_watchdog=SimpleNamespace(dead_windows=2))
    got = [trade_watchdog_alarm_tick(cfg, _report(0, i), now=NOW + i * W)
           for i in range(3)]
    assert [r is not None for r in got] == [False, True, False]


def test_corrupt_state_file_never_crashes_the_watchdog(tmp_path):
    cfg = SimpleNamespace(data_dir=str(tmp_path))
    (tmp_path / WATCHDOG_STATE_FILE).write_text("{not json")
    assert trade_watchdog_alarm_tick(cfg, _report(0), now=NOW) is None
    state = json.loads((tmp_path / WATCHDOG_STATE_FILE).read_text())
    assert state["empty_windows"] == 1


def test_default_wired_in_config():
    from memehound.config import DEFAULTS
    assert DEFAULTS["trade_watchdog"]["dead_windows"] == 8
