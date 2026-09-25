import json
import os
import time

from memehound import brief, config


def _cfg(tmp_path, **copy_flags):
    cfg = config.load(str(tmp_path / "no-such-config.yaml"))
    cfg.as_dict()["data_dir"] = str(tmp_path)
    cfg.as_dict()["copy"].update(copy_flags)
    return cfg


def _write_ledger(tmp_path, rows):
    with open(tmp_path / "ledger.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def test_lane_split_joins_closes_to_open_lane(tmp_path):
    old = time.time() - 3 * 86400
    now = time.time()
    _write_ledger(tmp_path, [
        {"t": old, "kind": "open", "mint": "M1", "reason": "copy:abc"},
        {"t": old + 60, "kind": "close", "mint": "M1", "fraction": 1.0,
         "pnl_usd": 5.0},
        {"t": now, "kind": "open", "mint": "M2", "reason": "fresh-green"},
        {"t": now + 1, "kind": "close", "mint": "M2", "fraction": 0.25,
         "pnl_usd": 1.0},
        {"t": now + 2, "kind": "close", "mint": "M2", "fraction": 1.0,
         "pnl_usd": -3.0},
        # close with no matching open (rotated-away history)
        {"t": now + 3, "kind": "close", "mint": "M9", "fraction": 1.0,
         "pnl_usd": -1.0},
    ])
    lanes = brief.lane_split(str(tmp_path / "ledger.jsonl"))
    assert lanes["copy"] == {"closes": 1, "pnl_usd": 5.0, "day_pnl_usd": 0.0}
    assert lanes["fresh-green"]["closes"] == 2
    assert lanes["fresh-green"]["pnl_usd"] == -2.0
    assert lanes["fresh-green"]["day_pnl_usd"] == -2.0
    assert lanes["unknown"]["pnl_usd"] == -1.0


def test_lane_split_missing_ledger(tmp_path):
    assert brief.lane_split(str(tmp_path / "ledger.jsonl")) == {}


def test_render_brief_separates_earning_from_experiments(tmp_path):
    now = time.time()
    _write_ledger(tmp_path, [
        {"t": now, "kind": "open", "mint": "M1", "reason": "convergence"},
        {"t": now + 1, "kind": "close", "mint": "M1", "fraction": 1.0,
         "pnl_usd": 10.0},
        {"t": now + 2, "kind": "open", "mint": "M2", "reason": "fresh-green"},
        {"t": now + 3, "kind": "close", "mint": "M2", "fraction": 1.0,
         "pnl_usd": -4.0},
    ])
    cfg = _cfg(tmp_path, fresh_green_paper=False)
    text = brief.render_brief(cfg)
    earn, exp = text.split("Experiment lanes", 1)
    assert "convergence" in earn and "convergence" not in exp
    assert "fresh-green" in exp
    assert "PARKED" in exp
    assert "no autopsy file" in text


def test_render_brief_includes_autopsy(tmp_path):
    _write_ledger(tmp_path, [])
    os.makedirs(tmp_path / "v2")
    from datetime import date
    today = date.today().isoformat()
    with open(tmp_path / "v2" / f"autopsy-{today}.json", "w") as f:
        json.dump({"runners": 20, "seen": 20, "recall": 1.0, "captured": 14,
                   "participation_pnl_usd": 28.2,
                   "giveback": {"banked_usd": 55.13, "peak_profit_usd": 740.35,
                                "capture_ratio": 0.074},
                   "vault": {"held": 15, "cost_usd": 28.19, "value_usd": 23.5,
                             "best": {"symbol": "BLUXEL", "value_usd": 9.98}}},
                  f)
    text = brief.render_brief(_cfg(tmp_path))
    assert "recall 1.0" in text
    assert "capture ratio 0.074" in text
    assert "BLUXEL" in text


def test_write_brief_creates_file(tmp_path):
    _write_ledger(tmp_path, [])
    path = brief.write_brief(_cfg(tmp_path))
    assert os.path.exists(path)
    assert path.endswith(".md")


def test_lane_split_reads_rotated_ledgers(tmp_path):
    # 'lifetime' must span rotated generations, and closes whose open row
    # rotated away must still find their lane
    old = tmp_path / "ledger.jsonl.1700000000"
    old.write_text(json.dumps({"kind": "open", "mint": "M1",
                               "reason": "copy:LEAD", "t": 1.0}) + "\n"
                   + json.dumps({"kind": "close", "mint": "M1",
                                 "pnl_usd": 5.0, "fraction": 0.5,
                                 "t": 2.0}) + "\n")
    (tmp_path / "ledger.jsonl").write_text(
        json.dumps({"kind": "close", "mint": "M1", "pnl_usd": 3.0,
                    "fraction": 1.0, "t": 3.0}) + "\n")
    lanes = brief.lane_split(str(tmp_path / "ledger.jsonl"))
    assert lanes["copy"]["closes"] == 2
    assert lanes["copy"]["pnl_usd"] == 8.0


def test_lane_split_junk_pnl_still_retires_the_open(tmp_path):
    rows = [
        {"kind": "open", "mint": "M1", "reason": "copy:LEAD", "t": 1.0},
        {"kind": "close", "mint": "M1", "pnl_usd": None,       # junk row
         "fraction": 1.0, "t": 2.0},
        {"kind": "open", "mint": "M1", "reason": "launch", "t": 3.0},
        {"kind": "close", "mint": "M1", "pnl_usd": 4.0,
         "fraction": 1.0, "t": 4.0},
    ]
    (tmp_path / "ledger.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows))
    lanes = brief.lane_split(str(tmp_path / "ledger.jsonl"))
    assert lanes["launch"]["pnl_usd"] == 4.0        # joined to the NEW open
    assert "copy" in lanes and lanes["copy"]["closes"] == 0


def _write_roster(tmp_path, roster):
    with open(tmp_path / "tracked.json", "w", encoding="utf-8") as f:
        json.dump(roster, f)


def test_leader_watch_lists_copied_leaders_worst_first(tmp_path):
    now = time.time()
    rows = []
    # BADLEAD: 6 closes, net -8; GOODLEAD: 5 closes, net +9
    for i in range(6):
        rows += [{"t": now, "kind": "open", "mint": f"b{i}",
                  "reason": "copy:BADLEAD"},
                 {"t": now + 1, "kind": "close", "mint": f"b{i}",
                  "fraction": 1.0, "pnl_usd": -8.0 / 6}]
    for i in range(5):
        rows += [{"t": now, "kind": "open", "mint": f"g{i}",
                  "reason": "copy:GOODLEAD"},
                 {"t": now + 1, "kind": "close", "mint": f"g{i}",
                  "fraction": 1.0, "pnl_usd": 9.0 / 5}]
    # THINLEAD: only 3 closes → below min, excluded
    for i in range(3):
        rows += [{"t": now, "kind": "open", "mint": f"t{i}",
                  "reason": "copy:THINLEAD"},
                 {"t": now + 1, "kind": "close", "mint": f"t{i}",
                  "fraction": 1.0, "pnl_usd": 1.0}]
    _write_ledger(tmp_path, rows)
    _write_roster(tmp_path, {
        "BADLEAD" + "0" * 30: {"net_sol": 8.0, "win_rate": 0.5,
                               "hands": "diamond",
                               "insider": {"verdict": "insider-ring"}},
        "GOODLEAD" + "1" * 30: {"net_sol": 15.0, "win_rate": 0.8,
                                "hands": "diamond",
                                "insider": {"verdict": "clean"}},
    })
    cfg = _cfg(tmp_path)
    lines = brief._leader_watch(cfg)
    body = "\n".join(lines)
    assert "Leader watch" in body
    assert "THINLEAD" not in body                       # below 5 closes
    # worst (BADLEAD) appears before GOODLEAD in the table
    assert body.index("BADLEAD") < body.index("GOODLEAD")
    assert "insider-ring" in body and "S💎" in body


def test_leader_watch_counts_uncopied_flagged(tmp_path):
    now = time.time()
    # one copied leader with >=5 closes, plus two flagged leaders never copied
    rows = []
    for i in range(5):
        rows += [{"t": now, "kind": "open", "mint": f"c{i}",
                  "reason": "copy:COPIED"},
                 {"t": now + 1, "kind": "close", "mint": f"c{i}",
                  "fraction": 1.0, "pnl_usd": 0.5}]
    _write_ledger(tmp_path, rows)
    _write_roster(tmp_path, {
        "COPIED" + "0" * 34: {"net_sol": 5.0, "win_rate": 0.7,
                              "insider": {"verdict": "clean"}},
        "RINGONE" + "1" * 33: {"net_sol": 5.0, "win_rate": 0.7,
                               "insider": {"verdict": "insider-ring"}},
        "SNIPER1" + "2" * 33: {"net_sol": 5.0, "win_rate": 0.7,
                               "insider": {"verdict": "sniper-profile"}},
    })
    lines = brief._leader_watch(_cfg(tmp_path))
    body = "\n".join(lines)
    assert "2 flagged leaders have no copy history" in body


def test_leader_watch_absent_without_enough_closes(tmp_path):
    now = time.time()
    _write_ledger(tmp_path, [
        {"t": now, "kind": "open", "mint": "m", "reason": "copy:X"},
        {"t": now + 1, "kind": "close", "mint": "m", "fraction": 1.0,
         "pnl_usd": 1.0},
    ])
    _write_roster(tmp_path, {})
    assert brief._leader_watch(_cfg(tmp_path)) == []      # nobody hit 5 closes


def test_grading_line_counts_last_24h_and_seats(tmp_path):
    now = time.time()
    with open(tmp_path / "graded.json", "w", encoding="utf-8") as f:
        json.dump({
            "W1": {"graded_at": now - 3600, "passed": True},
            "W2": {"graded_at": now - 7200, "passed": False},
            "W3": {"graded_at": now - 3 * 86400, "passed": True},  # too old
        }, f)
    with open(tmp_path / "tracked.json", "w", encoding="utf-8") as f:
        json.dump({"W1": {}}, f)
    with open(tmp_path / "sensors.json", "w", encoding="utf-8") as f:
        json.dump({"S1": {}, "S2": {}}, f)
    cfg = _cfg(tmp_path)
    line = brief.grading_line(cfg, now=now)
    assert "2 graded / 1 passed last 24h" in line
    assert f"roster 1/{cfg.scout.max_wallets}" in line
    assert f"sensors 2/{cfg.scout.max_sensors}" in line
    assert "graded pool 3" in line


def test_grading_line_survives_missing_files(tmp_path):
    line = brief.grading_line(_cfg(tmp_path))
    assert "0 graded / 0 passed" in line


def test_render_brief_includes_grading_line(tmp_path):
    _write_ledger(tmp_path, [])
    text = brief.render_brief(_cfg(tmp_path))
    assert "**Grading**:" in text


# ---- B4 (grader overhaul 2026-08-11): the bench line


def _write_bench(tmp_path, now, wallets=None, comebacks=None):
    with open(tmp_path / "bench.json", "w", encoding="utf-8") as f:
        json.dump({"wallets": wallets or {}, "comebacks": comebacks or []}, f)


def test_bench_line_counts_size_veterans_comebacks_and_due(tmp_path):
    now = time.time()
    _write_bench(
        tmp_path, now,
        wallets={
            "VET": {"veteran": True, "next_due": now + 3600},      # due <24h
            "PLAIN": {"veteran": False, "next_due": now + 3 * 86400},
            "OVERDUE": {"veteran": False, "next_due": now - 60},   # due <24h
        },
        comebacks=[
            {"w": "A", "t": now - 86400, "to": "roster"},          # counts
            {"w": "B", "t": now - 2 * 86400, "to": "watch"},       # counts
            {"w": "C", "t": now - 86400, "to": "sensor"},          # not r/w
            {"w": "D", "t": now - 20 * 86400, "to": "roster"},     # too old
        ])
    cfg = _cfg(tmp_path)
    line = brief.bench_line(cfg, now=now)
    assert line == ("**Bench**: 3 benched (1 veterans) · "
                    "2 comeback(s) this week · 2 due in 24h")


def test_bench_line_absent_without_the_file(tmp_path):
    cfg = _cfg(tmp_path)
    assert brief.bench_line(cfg) is None
    _write_ledger(tmp_path, [])
    assert "**Bench**" not in brief.render_brief(cfg)   # bench dark = no line


def test_render_brief_includes_the_bench_line(tmp_path):
    now = time.time()
    _write_ledger(tmp_path, [])
    _write_bench(tmp_path, now,
                 wallets={"W": {"veteran": False, "next_due": now + 9e5}})
    cfg = _cfg(tmp_path)
    text = brief.render_brief(cfg)
    assert "**Bench**: 1 benched (0 veterans)" in text


def test_bench_line_survives_junk_rows(tmp_path):
    now = time.time()
    _write_bench(tmp_path, now,
                 wallets={"W": {"next_due": "junk"}},
                 comebacks=[{"t": None, "to": "roster"}, "garbage-free"])
    cfg = _cfg(tmp_path)
    line = brief.bench_line(cfg, now=now)
    assert line.startswith("**Bench**: 1 benched (0 veterans)")


# --------------------------------------------------- C1 master governor line


def _write_gov(tmp_path, total, lines, day=None):
    day = day or time.strftime("%Y-%m-%d", time.gmtime())
    with open(tmp_path / "grading-spent.json", "w", encoding="utf-8") as f:
        # Category 3 part 1: a book with the per-host tally (real calls)
        json.dump({"day": day, "total": total, "lines": lines, "hosts": {}},
                  f)


def test_governor_line_shows_per_line_spend(tmp_path):
    _write_gov(tmp_path, 12_345, {"roster": 5000, "miner": 7000,
                                  "hunt": 345})
    cfg = _cfg(tmp_path)
    line = brief.governor_line(cfg)
    assert line == ("**Grading budget**: 12,345/100,000 real calls today "
                    "(12%) · roster 5,000 · hunt 345 · miner 7,000")


def test_governor_line_absent_without_file_or_on_a_stale_day(tmp_path):
    cfg = _cfg(tmp_path)
    assert brief.governor_line(cfg) is None       # disarmed = dark = no line
    _write_gov(tmp_path, 99, {"roster": 99}, day="2020-01-01")
    assert brief.governor_line(cfg) is None       # yesterday's book: no line
    _write_ledger(tmp_path, [])
    assert "**Grading budget**" not in brief.render_brief(cfg)


def test_render_brief_includes_the_governor_line(tmp_path):
    _write_ledger(tmp_path, [])
    _write_gov(tmp_path, 10, {"bench": 10})
    cfg = _cfg(tmp_path)
    assert "**Grading budget**: 10/100,000 real calls today (0%) · bench 10" \
        in brief.render_brief(cfg)
