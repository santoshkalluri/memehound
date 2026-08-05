"""Experiment 3: AG attention/heat stamps — record-only correctness.

The stamps are evidence for the 08-11 readout; a wrong freshness number
or a fake "not called" would poison the very split (+$301 vs −$267) the
experiment exists to re-measure, so the math is pinned here.
"""
import json
import time
from pathlib import Path

from memehound.ag_stamps import AgStamps
from memehound import brief


MINT_A = "A" * 32
MINT_B = "B" * 32


def _alert(t, mint, alert_type="sm_buy", source_key=None, raw=""):
    return {"t": t, "mint": mint, "alert_type": alert_type,
            "source_key": source_key or f"ch:{t}:{mint[:4]}",
            "raw": raw, "channel": "god-mode"}


def _write_alerts(data_dir: Path, rows):
    with open(data_dir / "ag-alerts.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def test_attention_fields_and_kind_filter(tmp_path):
    now = time.time()
    _write_alerts(tmp_path, [
        _alert(now - 5400, MINT_A, "kyc_freshy_buy"),      # first call, 90m
        _alert(now - 600, MINT_A, "fomo"),                 # second call, 10m
        _alert(now - 300, MINT_A, "freshy_sell"),          # sell: not a call
        _alert(now - 60, MINT_B, "new_mints"),             # firehose: no
        {"t": now - 30, "mint": "notbase58!!", "alert_type": "sm_buy",
         "source_key": "junk:1", "raw": ""},               # bad mint
    ])
    ag = AgStamps(str(tmp_path))
    ag.seed()
    a = ag.attention(MINT_A)
    assert a["called"] is True
    assert a["calls"] == 2                       # sell/firehose excluded
    assert 89.0 <= a["first_call_min_ago"] <= 91.0   # earliest call wins
    assert set(a["kinds"]) == {"kyc_freshy_buy", "fomo"}
    # flowing feed + absent mint = a real False, not unknown
    assert ag.attention(MINT_B)["called"] is False


def test_edit_recaptures_never_double_count(tmp_path):
    now = time.time()
    _write_alerts(tmp_path, [
        _alert(now - 120, MINT_A, "sm_buy", source_key="god:77"),
        _alert(now - 60, MINT_A, "sm_buy", source_key="god:77"),  # edit
    ])
    ag = AgStamps(str(tmp_path))
    ag.seed()
    assert ag.attention(MINT_A)["calls"] == 1


def test_absent_feed_is_unknown_not_false(tmp_path):
    ag = AgStamps(str(tmp_path))       # no files at all
    ag.seed()
    assert ag.attention(MINT_A)["called"] is None
    h = ag.heat()
    assert h["pctile"] is None


def test_live_tail_picks_up_new_calls(tmp_path):
    now = time.time()
    _write_alerts(tmp_path, [_alert(now - 3600, MINT_A)])
    ag = AgStamps(str(tmp_path))
    ag.seed()
    assert ag.attention(MINT_B)["called"] is False
    with open(tmp_path / "ag-alerts.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(_alert(now, MINT_B)) + "\n")
    ag._last_drain = 0.0               # bypass the 5s throttle
    assert ag.attention(MINT_B)["called"] is True


def test_heat_percentile_ranks_current_hour(tmp_path):
    now = time.time()
    rows = []
    # 30 completed hours: hour -k gets k calls (k=2..31); current hour: 40
    for k in range(2, 32):
        base = now - k * 3600
        rows += [_alert(base + i, MINT_A, source_key=f"h{k}:{i}")
                 for i in range(k)]
    rows += [_alert(now - 30 - i, MINT_B, source_key=f"cur:{i}")
             for i in range(40)]
    _write_alerts(tmp_path, rows)
    ag = AgStamps(str(tmp_path))
    ag.seed()
    h = ag.heat()
    assert h["calls_hr"] >= 40
    assert h["pctile"] == 1.0          # hotter than every completed hour
    # marks seeding uses t0 + the same source_key dedupe
    assert ag.attention(MINT_A)["called"] is True


def test_marks_seed_and_dedupe_against_alerts(tmp_path):
    now = time.time()
    with open(tmp_path / "ag-marks.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "ag:sm_buy", "mint": MINT_A,
                            "t0": now - 7200,
                            "source_key": "god:1"}) + "\n")
    _write_alerts(tmp_path, [
        _alert(now - 7200, MINT_A, "sm_buy", source_key="god:1"),  # same call
        _alert(now - 300, MINT_A, "sm_buy", source_key="god:2"),
    ])
    ag = AgStamps(str(tmp_path))
    ag.seed()
    a = ag.attention(MINT_A)
    assert a["calls"] == 2             # god:1 counted once across both seeds
    assert 119.0 <= a["first_call_min_ago"] <= 121.0
    # first successful seed writes the experiment's start stamp
    started = json.loads((tmp_path / "ag-stamps-started.json").read_text())
    assert started["experiment"] == "ag-stamps"


def test_brief_experiments_line_renders(cfg):
    data = Path(cfg.data_dir)
    (data / "wallet-grader").mkdir(parents=True)
    (data / "v2").mkdir()
    (data / "wallet-grader" / "20260802-225724-summary.json").write_text("{}")
    with open(data / "v2" / "refined-signals-runs.jsonl", "w") as f:
        f.write(json.dumps({"started_at": time.mktime(
            time.strptime("2026-08-03", "%Y-%m-%d"))}) + "\n")
    (data / "ag-stamps-started.json").write_text(
        json.dumps({"started_at": time.mktime(
            time.strptime("2026-08-04", "%Y-%m-%d"))}))
    line = brief.experiments_line(cfg)
    assert "wallet-grader verdict 2026-08-09" in line
    assert "refined first-finder verdict 2026-08-10" in line
    assert "ag-stamps verdict 2026-08-11" in line


def test_brief_experiments_line_honest_when_missing(cfg):
    line = brief.experiments_line(cfg)
    assert line.count("not started") == 7     # exp 1-5 + relook-ab +
                                              # whale-ab, all clock-derived,
                                              # none hardcoded
