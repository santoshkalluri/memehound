"""Category 3 part 4a/4b on the daily CAT-1 TRUTH line and the brief: the
`copy_grade` area — leaders graded / failing / small-sample, demoted and
comebacks today, and the week-after check: realized result of demoted
leaders' shadow marks versus kept leaders' live closes (kept must beat
demoted, or the grade is wrong)."""
import calendar
import json
import os

from memehound import brief, config
from memehound import pulsecheck as P
from memehound import roster as R
from memehound.discordbot import embed_alert
from tests.test_cat3_daily_line import _roster, _row

NOW = calendar.timegm((2026, 9, 25, 15, 40, 0))
DAY0 = calendar.timegm((2026, 9, 25, 0, 0, 0))
H = 3600.0


def _cfg(tmp_path):
    c = config.load(str(tmp_path / "no-such.yaml"))
    c._d["data_dir"] = str(tmp_path / "data")
    return c


def _graded(tier, passed, why="", moves=(), reason="grade-pass", ts=NOW - H,
            since=DAY0 - 3 * 86400):
    row = _row(tier, moves)
    row["reason"] = reason
    row["since"] = since
    row["last_copy_grade"] = {"ts": ts, "passed": passed, "why": why,
                              "closes": 12 if passed is not None else 3,
                              "usd_per_close": -2.0, "pct_per_close": -6.0,
                              "reason": "x"}
    return row


def _ledger(d, rows):
    with open(os.path.join(d, "ledger.jsonl"), "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _copies(leader, n, pct, t0, usd=100.0):
    rows = []
    for i in range(n):
        m = f"M{leader[:3]}{i:03d}"
        t = t0 + i * 600
        rows.append({"t": t, "kind": "open", "mint": m, "price": 1.0,
                     "qty": usd, "reason": "convergence", "leader": leader})
        rows.append({"t": t + 60, "kind": "close", "mint": m,
                     "pnl_usd": round(usd * pct / 100, 2), "fraction": 1.0,
                     "booked_full": True})
    return rows


def _shadow(d, leader, n, pct, t0):
    with open(os.path.join(d, "shadow-scored.jsonl"), "a") as fh:
        for i in range(n):
            fh.write(json.dumps({"mint": f"S{leader[:3]}{i:03d}", "kind":
                                 "copy-muted", "t0": t0 + i * 60, "p0": 1.0,
                                 "p60": 1.0 + pct / 100,
                                 "outcomes": {"p60": {"status": "priced"}},
                                 "f": {"leader": leader}}) + "\n")


def test_copy_grade_area_is_off_before_the_first_grade(tmp_path):
    d = str(tmp_path / "data")
    a = P._cat1_copy_grade_area(d, NOW)
    assert a["state"] == "off" and a["verdict"] == "CLEAN"
    _roster(d, {"L1": _row("leader")})
    a = P._cat1_copy_grade_area(d, NOW)
    assert a["state"] == "off" and a["verdict"] == "CLEAN"
    assert "no copy grade" in a["reason"]
    assert brief.copy_grade_line(_cfg(tmp_path), now=NOW) is None


def test_copy_grade_area_counts_grades_moves_and_the_week_after(tmp_path):
    d = str(tmp_path / "data")
    _roster(d, {
        "PASS1": _graded("leader", True),
        "SMALL": _graded("leader", None, "small-sample"),
        "SMALL2": _graded("leader", None, "small-sample"),
        "DEM": _graded("sensor", False, "pct-per-close",
                       moves=[("copy-grade:pct-per-close", DAY0 + 100)],
                       reason="copy-grade:pct-per-close", since=DAY0 + 100),
        "DEM2": _graded("sensor", False, "fast-flipper",
                        moves=[("copy-grade:fast-flipper", DAY0 - 100)],
                        reason="copy-grade:fast-flipper", since=DAY0 - 100),
        "BACK": _graded("leader", None, "small-sample",
                        moves=[("copy-grade:comeback", DAY0 + 200)],
                        reason="copy-grade:comeback"),
        "NOGRADE": _row("leader"),
        "S1": _row("sensor")})
    # kept leaders' live closes in the last 7 days: 12 at -1%
    _ledger(d, _copies("PASS1", 12, -1.0, NOW - 3 * 86400))
    # demoted leaders' shadow marks since the demotion: 12 at -8%
    _shadow(d, "DEM", 6, -8.0, DAY0 + 300)
    _shadow(d, "DEM2", 6, -8.0, DAY0 + 300)
    _shadow(d, "DEM2", 3, 50.0, DAY0 - 5 * 86400)     # before: not counted
    a = P._cat1_copy_grade_area(d, NOW)
    assert a["state"] == "on"
    assert a["graded"] == 4 and a["passing"] == 1 and a["failing"] == 0
    assert a["small_sample"] == 3
    assert a["demoted_today"] == 1 and a["comebacks_today"] == 1
    assert a["demoted_total"] == 2
    assert a["rules_today"] == {"copy-grade:pct-per-close": 1,
                                "copy-grade:comeback": 1}
    wk = a["week_after"]
    assert wk["demoted"]["marks"] == 12
    assert abs(wk["demoted"]["pct_per_mark"] + 8.0) < 0.01
    assert wk["kept"]["closes"] == 12
    assert abs(wk["kept"]["pct_per_close"] + 1.0) < 0.01
    assert wk["kept"]["usd_per_close"] == -1.0
    assert wk["kept_beats_demoted"] is True
    assert a["verdict"] == "CLEAN"
    line = P._cat1_copy_grade_line(a)
    assert line.startswith("graded 4 (pass 1, fail 0, small-sample 3)")
    assert "demoted today 1" in line and "comebacks 1" in line
    assert "demoted total 2" in line
    assert "shadow 12 marks -8.0%/mark" in line
    assert "live 12 closes -1.0%/close (-1.00 USD/close)" in line
    assert "kept beats demoted" in line


def test_copy_grade_area_watches_when_demoted_beat_kept_or_a_failing_leader_stays(tmp_path):
    d = str(tmp_path / "data")
    _roster(d, {"KEPT": _graded("leader", True),
                "DEM": _graded("sensor", False, "pct-per-close",
                               reason="copy-grade:pct-per-close",
                               since=DAY0 - 6 * 86400)})
    _ledger(d, _copies("KEPT", 12, -9.0, NOW - 3 * 86400))
    _shadow(d, "DEM", 12, 2.0, DAY0 - 5 * 86400)
    a = P._cat1_copy_grade_area(d, NOW)
    assert a["week_after"]["kept_beats_demoted"] is False
    assert a["verdict"] == "WATCH" and "demoted" in a["reason"]
    # too few on either side: no verdict on the week-after yet
    _shadow(d, "DEM", 0, 0.0, DAY0)
    _roster(d, {"KEPT": _graded("leader", True),
                "DEM": _graded("sensor", False, "pct-per-close",
                               reason="copy-grade:pct-per-close",
                               since=NOW - 10)})
    a = P._cat1_copy_grade_area(d, NOW)
    assert a["week_after"]["kept_beats_demoted"] is None
    assert a["verdict"] == "CLEAN"
    # a failing grade still sitting in the leader tier (demotion off or
    # not yet run) is named
    _roster(d, {"STILL": _graded("leader", False, "pct-per-close")})
    a = P._cat1_copy_grade_area(d, NOW)
    assert a["failing"] == 1 and a["verdict"] == "WATCH"
    assert "failing" in a["reason"]


def test_copy_grade_area_unreadable_roster_is_evidence_missing(tmp_path):
    d = str(tmp_path / "data")
    os.makedirs(d)
    with open(os.path.join(d, R.ROSTER_FILE), "w") as fh:
        fh.write("{not json")
    a = P._cat1_copy_grade_area(d, NOW)
    assert a["verdict"] == "EVIDENCE-MISSING"


def test_copy_grade_area_rides_the_line_the_card_the_overall_and_the_brief(tmp_path):
    from tests.test_pulsecheck_cat1_truth import _seed
    d = _seed(tmp_path, now=NOW)
    _roster(d, {"STILL": _graded("leader", False, "pct-per-close")})
    with open(os.path.join(d, "tracked.json"), "w") as fh:
        json.dump({"STILL": {}}, fh)
    rep = P.cat1_truth(d, now=NOW)
    assert rep["copy_grade"]["verdict"] == "WATCH"
    assert rep["roster"]["verdict"] == "CLEAN"
    assert rep["overall"] == "WATCH"
    line = P.format_cat1_line(rep)
    assert "COPY_GRADE WATCH:" in line
    card = embed_alert(P.cat1_alert_row(rep, now=NOW))
    names = [f["name"] for f in card["fields"]]
    assert any(n.startswith("COPY_GRADE — WATCH") for n in names)
    cfg = _cfg(tmp_path)
    text = brief.copy_grade_line(cfg, now=NOW)
    assert text.startswith("**Copy grade** (WATCH): graded 1 ")
    assert "**Copy grade**" in brief.render_brief(cfg)
