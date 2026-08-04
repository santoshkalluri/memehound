"""Mooner-net census + leak counters + grading ROI (the registered hypothesis)."""
import json
import sqlite3
import time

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
    assert lines and "bought 1/3 seen-mooners (33%)" in lines[0]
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
