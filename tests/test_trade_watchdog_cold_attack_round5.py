"""Cold attack round 4 → build round 5 (2026-09-21, record L, D4.1):

The trade watchdog ("one loud row after 8 empty windows, one resumed
row, no spam") re-loaded data/trade-watchdog-state.json on EVERY tick
and pulsecheck._save_state swallowed every OSError. With the data dir
unable to take the tmp file (full or read-only disk — the incident class
the outage bar exists for) the counter never advanced past what the disk
held: a file at 7 windows meant a TRADING DEAD row every 15 minutes; no
file meant never. The loop process has RAM; now it uses it. Modelled on
d4_1_watchdog_state_unsavable.py."""
import json
import os
from copy import deepcopy

import pytest

from memehound import app as A
from memehound import pulsecheck as pc
from memehound.config import DEFAULTS, Section


def _cfg(d):
    c = Section(deepcopy(DEFAULTS))
    c._d["data_dir"] = str(d)
    return c


def _report(opens=0):
    return {"open_count": opens, "interval_min": 15.0, "flags": [],
            "open_positions": 0, "greens": 0,
            "opens": [{"mint": "M", "symbol": "SYM"}] * opens}


def _ticks(d, n, seed=None, unsavable=True, start=0, opens_at=()):
    d = str(d)
    os.makedirs(d, exist_ok=True)
    cfg = _cfg(d)
    path = os.path.join(d, A.WATCHDOG_STATE_FILE)
    open(os.path.join(d, pc.ALERTS_FILE), "a").close()   # append still works
    if seed is not None:
        json.dump(seed, open(path, "w"))
    if unsavable:
        os.chmod(d, 0o500)          # no new file in the dir: the tmp fails
    try:
        rows = [A.trade_watchdog_alarm_tick(
            cfg, _report(1 if i in opens_at else 0), now=1e9 + (start + i) * 900)
            for i in range(n)]
    finally:
        os.chmod(d, 0o700)
    lines = [json.loads(ln) for ln in
             open(os.path.join(d, pc.ALERTS_FILE)).read().splitlines() if ln]
    return rows, lines


def _dead(lines):
    return [r for r in lines if r.get("failures") == ["trading-dead"]]


def _resumed(lines):
    return [r for r in lines if r.get("failures") == ["trading-resumed"]]


@pytest.fixture(autouse=True)
def _fresh_ram():
    yield
    getattr(A, "_WATCHDOG_RAM", {}).clear()
    getattr(A, "_WATCHDOG_UNSAVABLE_TOLD", set()).clear()


def test_d4_1_unsavable_state_with_seven_on_disk_alarms_exactly_once(tmp_path):
    rows, lines = _ticks(tmp_path / "a", 12, {"empty_windows": 7, "alarmed": False})
    assert sum(1 for r in rows if r) == 1, "a TRADING DEAD row every tick"
    assert len(_dead(lines)) == 1


def test_d4_1_unsavable_state_with_no_file_still_alarms_after_eight(tmp_path):
    rows, lines = _ticks(tmp_path / "b", 20, None)
    assert [r is not None for r in rows] == [False] * 7 + [True] + [False] * 12, (
        "never alarmed: the counter could not advance past the disk")
    assert len(_dead(lines)) == 1


def test_d4_1_save_failure_is_said_once_loudly_and_the_alarm_still_lands(
        tmp_path, capsys):
    rows, lines = _ticks(tmp_path / "c", 10, None)
    told = [r for r in lines
            if r.get("failures") == ["trade-watchdog-state-unsavable"]]
    assert len(told) == 1, "the unsavable counter was not said (once)"
    assert told[0]["kind"] == "pulse" and told[0]["source"] == "trade-watchdog"
    assert len(_dead(lines)) == 1
    err = capsys.readouterr().err
    assert "trade-watchdog" in err and "unsavable" in err


def test_d4_1_resume_after_a_dead_episode_is_one_row_even_unsavable(tmp_path):
    rows, lines = _ticks(tmp_path / "d", 14, None, opens_at=(10,))
    assert len(_dead(lines)) == 1 and len(_resumed(lines)) == 1
    # a new run of empties re-arms from zero (ticks 11..13 are empty)
    assert [r is not None for r in rows][11:] == [False, False, False]


def test_d4_1_control_savable_is_unchanged(tmp_path):
    rows, lines = _ticks(tmp_path / "e", 20, None, unsavable=False)
    assert sum(1 for r in rows if r) == 1 and len(_dead(lines)) == 1
    assert not [r for r in lines
                if r.get("failures") == ["trade-watchdog-state-unsavable"]]
    state = json.loads((tmp_path / "e" / A.WATCHDOG_STATE_FILE).read_text())
    assert state["empty_windows"] == 20 and state["alarmed"] is True


def test_d4_1_a_newer_save_on_disk_wins_over_ram(tmp_path):
    """Another tick (a one-shot run) saved a later state: the loop takes
    it — disk wins when newer, RAM otherwise."""
    d = tmp_path / "f"
    rows, _ = _ticks(d, 3, None, unsavable=False)
    path = d / A.WATCHDOG_STATE_FILE
    newer = json.loads(path.read_text())
    newer.update({"empty_windows": 7, "updated_at": 1e9 + 100 * 900})
    path.write_text(json.dumps(newer))
    cfg = _cfg(str(d))
    row = A.trade_watchdog_alarm_tick(cfg, _report(0), now=1e9 + 101 * 900)
    assert row is not None and row["failures"] == ["trading-dead"]
