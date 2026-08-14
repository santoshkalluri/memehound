"""Mooner-net census + leak counters + grading ROI (the registered hypothesis)."""
import json
import sqlite3
import time
import types

import pytest

from memehound import moonernet


NOW = time.time()


def _write_scored(path, rows):
    with open(path, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _mk_events_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("create table events (id integer primary key, t real, "
                "stage text, action text, decision text, reason text, "
                "mint text, symbol text, wallet text, side text, "
                "mode text, payload_json text)")
    for r in rows:
        con.execute("insert into events (t, stage, action, decision, reason,"
                    " mint) values (?,?,?,?,?,?)", r)
    con.commit()
    con.close()


class _Cfg:
    def __init__(self, data_dir):
        self.data_dir = str(data_dir)


class _KnobCfg(_Cfg):
    def __init__(self, data_dir, minutes):
        super().__init__(data_dir)
        self.moonernet = types.SimpleNamespace(catch_window_min=minutes)


@pytest.fixture(autouse=True)
def _fresh_cache():
    moonernet._cache.clear()
    yield
    moonernet._cache.clear()


@pytest.fixture
def world(tmp_path):
    """A tiny universe: 3 mooners (one bought), 1 dud, 1 corrupt print."""
    d = tmp_path
    _write_scored(d / "shadow-scored.jsonl", [
        # bought mooner: 6x
        {"mint": "M1", "kind": "green", "t0": NOW - 3600, "p0": 1.0,
         "p15": 2.0, "p60": 6.0, "p240": 3.0},
        # missed mooner (roster leak): 8x
        {"mint": "M2", "kind": "green", "t0": NOW - 3600, "p0": 1.0,
         "p15": 8.0, "p60": 0.0, "p240": 0.0},
        # missed mooner (quorum leak): 5x exactly
        {"mint": "M3", "kind": "green", "t0": NOW - 3600, "p0": 2.0,
         "p15": 0.0, "p60": 10.0, "p240": 0.0},
        # dud: 1.2x
        {"mint": "D1", "kind": "green", "t0": NOW - 3600, "p0": 1.0,
         "p15": 1.2, "p60": 0.0, "p240": 0.0},
        # corrupt print: 500x -> excluded
        {"mint": "C1", "kind": "green", "t0": NOW - 3600, "p0": 0.001,
         "p15": 0.5, "p60": 0.0, "p240": 0.0},
        # old mooner outside the window -> excluded
        {"mint": "OLD", "kind": "green", "t0": NOW - 40 * 86400, "p0": 1.0,
         "p15": 9.0, "p60": 0.0, "p240": 0.0},
    ])
    with open(d / "ledger.jsonl", "w") as fh:
        fh.write(json.dumps({"kind": "open", "mint": "M1",
                             "t": NOW - 3000, "reason": "copy:LEAD11"}) + "\n")
        fh.write(json.dumps({"kind": "close", "mint": "M1", "t": NOW - 2000,
                             "fraction": 1.0, "pnl_usd": 12.5}) + "\n")
    _mk_events_db(str(d / "memehound.db"), [
        (NOW - 3500, "copy", "", "skip", "sensor-watch-only", "M2"),
        (NOW - 3500, "strategy", "convergence-sensor-only", "", "", "M3"),
        # leak rows on the BOUGHT mooner must not count
        (NOW - 3500, "copy", "", "skip", "sensor-watch-only", "M1"),
        # and on a dud must not count either
        (NOW - 3500, "copy", "", "skip", "sensor-watch-only", "D1"),
    ])
    with open(d / "graded-history.jsonl", "w") as fh:
        fh.write(json.dumps({"wallet": "LEAD11ffffffff", "via": "dune-1",
                             "first_via": "dune-1", "passed": True,
                             "t": NOW - 3600}) + "\n")
        fh.write(json.dumps({"wallet": "W2", "via": "winner",
                             "passed": False, "t": NOW - 3600}) + "\n")
        fh.write(json.dumps({"wallet": "W3", "via": "winner",
                             "passed": False, "t": NOW - 40 * 86400}) + "\n")
    return _Cfg(d)


def test_census_counts_and_leaks(world):
    c = moonernet.census(world)
    assert c["seen"] == 3            # corrupt + old + dud excluded
    assert c["bought"] == 1
    assert abs(c["rate"] - 1 / 3) < 1e-9
    # leaks count only NEVER-BOUGHT mooners
    assert c["leaks"] == {"roster": 1, "quorum": 1}


def test_grading_roi_families_and_attribution(world):
    c = moonernet.census(world)
    roi = {r["src"]: r for r in c["roi"]}
    assert roi["dune"]["graded"] == 1 and roi["dune"]["passed"] == 1
    # the dune passer LEAD11... matches the copy:LEAD11 leader -> +12.5
    assert roi["dune"]["pnl_7d"] == 12.5
    assert roi["discovery"]["graded"] == 1      # 40-day-old row excluded
    assert roi["discovery"]["passed"] == 0


def test_brief_lines_render_and_hypothesis(world):
    lines = moonernet.brief_lines(world)
    assert lines and "caught 1/3 seen-mooners (33%)" in lines[0]
    assert "within 15m of the mark" in lines[0]
    assert "late" not in lines[0]            # no late buys in this world
    assert "roster 1, quorum 1" in lines[0]
    assert "2026-08-18" in lines[0]
    assert any("Grading ROI" in l for l in lines[1:])


def test_census_caches(world):
    c1 = moonernet.census(world)
    # mutate the world; cached value must survive within TTL
    _write_scored(world.data_dir + "/shadow-scored.jsonl", [])
    assert moonernet.census(world) == c1


def test_fail_open_when_stores_missing(tmp_path):
    c = moonernet.census(_Cfg(tmp_path / "nowhere"))
    assert c == {} or c.get("seen") in (0, None)
    assert moonernet.brief_lines(_Cfg(tmp_path / "nowhere")) == []


@pytest.fixture
def catch_world(tmp_path):
    """Act-window universe (audit #5): catch, edge-catch, late, early, miss.

    Anchors are the t0 of the first mark over the mooner bar; a catch is
    the FIRST buy within catch_window_min of that anchor.
    """
    d = tmp_path
    _write_scored(d / "shadow-scored.jsonl", [
        # FAST: first buy 10 min after the mark -> catch
        {"mint": "FAST", "kind": "green", "t0": NOW - 7200, "p0": 1.0,
         "p15": 6.0, "p60": 0.0, "p240": 0.0},
        # EDGE: first buy exactly 15 min after the mark -> catch (inclusive)
        {"mint": "EDGE", "kind": "green", "t0": NOW - 5000, "p0": 1.0,
         "p15": 7.0, "p60": 0.0, "p240": 0.0},
        # LATE: first buy 3 h after the mark -> bought, but never a catch
        {"mint": "LATE", "kind": "green", "t0": NOW - 14400, "p0": 1.0,
         "p15": 6.0, "p60": 0.0, "p240": 0.0},
        # LATE anchors on its FIRST bar-crossing mark, not this later/best 9x
        {"mint": "LATE", "kind": "green", "t0": NOW - 3000, "p0": 1.0,
         "p15": 9.0, "p60": 0.0, "p240": 0.0},
        # EARLY: first buy 1 h BEFORE the mark -> neither catch nor late
        {"mint": "EARLY", "kind": "green", "t0": NOW - 3600, "p0": 1.0,
         "p15": 5.5, "p60": 0.0, "p240": 0.0},
        # MISS: never bought
        {"mint": "MISS", "kind": "green", "t0": NOW - 3600, "p0": 1.0,
         "p15": 8.0, "p60": 0.0, "p240": 0.0},
    ])
    with open(d / "ledger.jsonl", "w") as fh:
        for mint, t in (("FAST", NOW - 7200 + 600),
                        ("FAST", NOW - 1000),      # rebuy hours later: noise
                        ("EDGE", NOW - 5000 + 900),
                        ("LATE", NOW - 14400 + 3 * 3600),
                        ("EARLY", NOW - 7200)):
            fh.write(json.dumps({"kind": "open", "mint": mint, "t": t,
                                 "reason": "copy:X"}) + "\n")
    return d


def test_late_buy_hours_after_does_not_count(catch_world):
    c = moonernet.census(_Cfg(catch_world))
    assert c["seen"] == 5
    assert c["bought"] == 2                  # FAST + EDGE only
    assert c["late"] == 1                    # LATE, reported separately
    # EARLY (bought before the mark existed) is neither caught nor late
    assert c["bought"] + c["late"] == 3


def test_window_math_boundary_and_rate(catch_world):
    c = moonernet.census(_Cfg(catch_world))
    # exactly 15:00 after the anchor still counts (inclusive window)
    assert c["bought"] == 2 and c["window_min"] == 15
    # the % is caught/seen; late buys never inflate it
    assert abs(c["rate"] - 2 / 5) < 1e-9


def test_catch_window_knob(catch_world):
    c = moonernet.census(_KnobCfg(catch_world, 240))
    assert c["window_min"] == 240
    assert c["bought"] == 3                  # LATE (3 h) now inside 4 h
    assert c["late"] == 0
    # a broken knob value falls back to the code default
    assert moonernet._catch_window_min(
        _KnobCfg(catch_world, "nonsense")) == 15.0
    assert moonernet._catch_window_min(_KnobCfg(catch_world, 0)) == 15.0


def test_render_honest_line_with_late_tail(catch_world):
    lines = moonernet.brief_lines(_Cfg(catch_world))
    assert lines and ("caught 2/5 seen-mooners (40%) within 15m of the mark"
                      " (+1 late)") in lines[0]
