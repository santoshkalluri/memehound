"""Category 3 parts 2 + 3 on the daily CAT-1 TRUTH line and the brief:
the `roster` area (counts per tier, moves by rule, leaks) and the
`discovery` area (per source: in = graded + benched + refused + dropped).
"""
import calendar
import json
import os

from memehound import brief, config
from memehound import pulsecheck as P
from memehound import roster as R
from memehound import wallet_discovery as WD
from memehound.discordbot import embed_alert

NOW = calendar.timegm((2026, 9, 25, 15, 40, 0))
DAY0 = calendar.timegm((2026, 9, 25, 0, 0, 0))


def _cfg(tmp_path):
    c = config.load(str(tmp_path / "no-such.yaml"))
    c._d["data_dir"] = str(tmp_path / "data")
    return c


def _roster(d, rows, meta=None):
    os.makedirs(d, exist_ok=True)
    (os.path.join(d, R.ROSTER_FILE))
    with open(os.path.join(d, R.ROSTER_FILE), "w") as fh:
        json.dump({"v": 1, "meta": meta or {}, "wallets": rows}, fh)


def _row(tier, moves=(), by="store"):
    return {"tier": tier, "since": DAY0 + 1, "reason": "x", "source": "winner",
            "by": by, "last_grade": None, "last_copy_grade": None,
            "last_event_ts": None, "cursor_state": None,
            "moves": [{"ts": ts, "from": None, "to": tier, "rule": rule}
                      for rule, ts in moves]}


# ------------------------------------------------------------------ roster

def test_roster_area_is_off_without_roster_or_membership(tmp_path):
    d = str(tmp_path / "data")
    os.makedirs(d)
    area = P._cat1_roster_area(d, NOW)
    assert area["verdict"] == "CLEAN" and area["state"] == "off"


def test_roster_area_counts_moves_and_reads_clean(tmp_path):
    d = str(tmp_path / "data")
    _roster(d, {
        "L1": _row("leader", [("grade-pass", DAY0 + 100)]),
        "L2": _row("leader", [("adopt-import", DAY0 - 100)]),   # yesterday
        "S1": _row("sensor"),
        "W1": _row("watch", [("watch-tier-select", DAY0 + 200)], by="app"),
        "B1": _row("bench", [("grade-fail-benched", DAY0 + 300)]),
        "X1": _row("retired", [("cap-evicted-leader", DAY0 + 400)]),
    }, meta={"leak_check": {"ts": NOW - 60, "leaks": []}})
    with open(os.path.join(d, "tracked.json"), "w") as fh:
        json.dump({"L1": {}, "L2": {}}, fh)
    with open(os.path.join(d, "watch-tier.json"), "w") as fh:
        json.dump({"ts": 1, "watch": ["W1"]}, fh)
    area = P._cat1_roster_area(d, NOW)
    assert area["verdict"] == "CLEAN"
    assert area["counts"]["leader"] == 2 and area["counts"]["bench"] == 1
    assert area["moves"] == {"grade-pass": 1, "watch-tier-select": 1,
                             "grade-fail-benched": 1, "cap-evicted-leader": 1}
    assert area["moves_total"] == 4 and area["unnamed"] == 0
    line = P._cat1_roster_line(area)
    assert line.startswith("leader 2 sensor 1 slow 0 watch 1 own-ws 0 bench 1"
                           " retired 1; moves today 4 (")
    assert "grade-pass 1" in line and "leaks 0" in line


def test_roster_area_leaks_on_a_tracked_wallet_without_a_live_row(tmp_path):
    d = str(tmp_path / "data")
    _roster(d, {"L1": _row("leader"), "X1": _row("retired")})
    with open(os.path.join(d, "sensors.json"), "w") as fh:
        json.dump({"L1": {}, "X1": {}, "GHOST": {}}, fh)
    area = P._cat1_roster_area(d, NOW)
    assert area["verdict"] == "LEAK"
    assert area["leaks"] == ["GHOST", "X1"] and area["leaks_total"] == 2
    assert "leaks 2 (GHOST… X1…)" in P._cat1_roster_line(area)


def test_roster_area_leaks_from_the_daemon_check_and_watches_unnamed(tmp_path):
    d = str(tmp_path / "data")
    _roster(d, {"L1": _row("leader", [("save-reconcile:leader", DAY0 + 5)])},
            meta={"leak_check": {"ts": NOW - 10, "leaks": ["INRAM"]}})
    area = P._cat1_roster_area(d, NOW)
    assert area["verdict"] == "LEAK" and area["daemon_leaks"] == 1
    _roster(d, {"L1": _row("leader", [("save-reconcile:leader", DAY0 + 5)])})
    area = P._cat1_roster_area(d, NOW)
    assert area["verdict"] == "WATCH" and area["unnamed"] == 1
    assert "unnamed 1" in P._cat1_roster_line(area)


def test_roster_missing_with_membership_files_is_a_leak(tmp_path):
    d = str(tmp_path / "data")
    os.makedirs(d)
    with open(os.path.join(d, "tracked.json"), "w") as fh:
        json.dump({"L1": {}}, fh)
    area = P._cat1_roster_area(d, NOW)
    assert area["verdict"] == "LEAK" and "roster-migrate" in area["reason"]
    with open(os.path.join(d, R.ROSTER_FILE), "w") as fh:
        fh.write("{not json")
    assert P._cat1_roster_area(d, NOW)["verdict"] == "EVIDENCE-MISSING"


# --------------------------------------------------------------- discovery

def test_discovery_area_reads_the_tally_and_names_the_leaking_source(tmp_path):
    d = str(tmp_path / "data")
    assert P._cat1_discovery_area(d, NOW)["state"] == "off"
    led = WD.Ledger(d)
    for i in range(3):
        led.propose_and_settle(f"W{i}", "winner", "graded", "below-bar",
                               passed=False, now=NOW - 100)
    led.propose_and_settle("D1", "dune", "graded", "passed", passed=True,
                           now=NOW - 100)
    led.propose("LOST", "miner", now=NOW - 100)            # never ends
    led.flush()
    area = P._cat1_discovery_area(d, NOW)
    assert area["verdict"] == "LEAK"
    assert area["leaks"] == [{"source": "miner", "proposed": 1,
                              "settled": 0, "missing": 1}]
    assert area["reason"] == "miner +1"
    line = P._cat1_discovery_line(area)
    assert "winner in 3 = graded 3 (0 pass) + benched 0 + refused 0 + dropped 0" in line
    assert "dune in 1 = graded 1 (1 pass)" in line
    assert "miner in 1 = graded 0 (0 pass) + benched 0 + refused 0 + dropped 0 LEAK +1" in line
    assert "top reasons graded:below-bar 3" in line


# -------------------------------------------- whole line, card and brief

def test_new_areas_ride_the_line_the_card_and_overall(tmp_path):
    from tests.test_pulsecheck_cat1_truth import _seed
    d = _seed(tmp_path, now=NOW)
    _roster(d, {"L1": _row("leader")})
    with open(os.path.join(d, "tracked.json"), "w") as fh:
        json.dump({"L1": {}, "GHOST": {}}, fh)
    rep = P.cat1_truth(d, now=NOW)
    assert rep["roster"]["verdict"] == "LEAK"
    assert rep["discovery"]["verdict"] == "CLEAN"
    assert rep["overall"] == "LEAK"                 # the roster area counts
    line = P.format_cat1_line(rep)
    assert "ROSTER LEAK:" in line and "DISCOVERY CLEAN:" in line
    card = embed_alert(P.cat1_alert_row(rep, now=NOW))
    names = [f["name"] for f in card["fields"]]
    assert any(n.startswith("ROSTER — LEAK") for n in names)
    assert any(n.startswith("DISCOVERY — CLEAN") for n in names)
    assert "roster.json" in (card.get("footer") or {}).get("text", "")


def test_brief_shows_roster_and_discovery_lines_only_when_present(tmp_path):
    cfg = _cfg(tmp_path)
    d = cfg.data_dir
    os.makedirs(d)
    assert brief.roster_line(cfg) is None
    assert brief.discovery_line(cfg) is None
    text = brief.render_brief(cfg)
    assert "**Roster**" not in text and "**Discovery**" not in text
    import time
    real_now = time.time()
    _roster(d, {"L1": _row("leader", [("grade-pass", real_now - 5)])})
    led = WD.Ledger(d)
    led.propose_and_settle("W", "winner", "refused", "already-tracked",
                           now=real_now)
    led.flush()
    rl = brief.roster_line(cfg, now=real_now)
    dl = brief.discovery_line(cfg, now=real_now)
    assert rl.startswith("**Roster** (CLEAN): leader 1 ")
    assert dl.startswith("**Discovery** (CLEAN): winner in 1 = ")
    text = brief.render_brief(cfg)
    assert "**Roster** (" in text and "**Discovery** (" in text
