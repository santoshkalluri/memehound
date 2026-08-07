"""Shadow lab: purged walk-forward, stdlib isotonic/AUC, cost grid —
including the leakage canary (random outcomes must show NO edge)."""
import json
import random

from memehound.shadowlab import (Calibrator, auc, calibration_oos,
                                 cost_table, hour_table, kind_table,
                                 coverage, load_marks, pava, render_md, report,
                                 walk_forward)


def _mark(t0, kind="green", p0=1.0, p60=1.1, score=50.0):
    return {"mint": "m", "symbol": "s", "kind": kind, "t0": t0,
            "p0": p0, "p15": p0, "p60": p60, "p240": p60,
            "f": {"score": score}}


def _marks(n=400, seed=7, edge=True):
    """Synthetic ledger: with edge=True high scores win more often."""
    rng = random.Random(seed)
    out = []
    for i in range(n):
        s = rng.uniform(0, 100)
        p_up = 0.1 + 0.8 * s / 100 if edge else 0.5
        up = rng.random() < p_up
        out.append(_mark(1000.0 + i * 60,
                         kind="green" if i % 2 else "fresh-green",
                         p60=1.2 if up else 0.8, score=s))
    return out


def test_pava_monotone_and_pools_violators():
    steps = pava([1, 2, 3, 4], [0.9, 0.1, 0.5, 1.0])
    ps = [p for _, p in steps]
    assert ps == sorted(ps)                      # non-decreasing always
    assert abs(ps[0] - 0.5) < 1e-9               # 0.9,0.1,0.5 pool to 0.5
    cal = Calibrator().fit(list(range(40)), [0] * 20 + [1] * 20)
    assert cal(5) < 0.5 < cal(35)
    assert 0 < cal(-99) and cal(99) < 1          # clipped, never certain
    tiny = Calibrator().fit([1, 2, 3, 4, 5, 6], [0, 0, 0, 1, 1, 1])
    assert tiny(1) == tiny(6) == 0.5             # too thin: base rate only


def test_auc_separable_random_and_ties():
    assert auc([0, 0, 1, 1], [1, 2, 3, 4]) == 1.0
    assert auc([1, 1, 0, 0], [1, 2, 3, 4]) == 0.0
    assert auc([0, 1], [5, 5]) == 0.5            # all tied = coin flip
    assert auc([1, 1], [1, 2]) is None           # one class: unjudgeable
    rng = random.Random(3)
    ys = [rng.random() < 0.5 for _ in range(600)]
    ss = [rng.random() for _ in range(600)]
    assert abs(auc(ys, ss) - 0.5) < 0.08         # the canary: no fake edge


def test_walk_forward_expands_and_purges():
    marks = _marks(300)
    folds = walk_forward(marks, n_folds=3, gap_s=600, min_train=50)
    assert len(folds) == 3
    prev_train = 0
    for train, test in folds:
        assert len(train) > prev_train           # expanding window
        prev_train = len(train)
        cut = test[0]["t0"] - 600
        assert all(m["t0"] <= cut for m in train)          # purge honored
        ids = {id(m) for m in train}
        assert not any(id(m) in ids for m in test)         # no overlap
    assert walk_forward(_marks(20), min_train=80) == []    # too thin: none


def test_kind_and_cost_tables():
    marks = ([_mark(i, "green", p60=1.2) for i in range(40)]
             + [_mark(i + 100, "rug", p60=0.5) for i in range(40)])
    rows = kind_table(marks, [])
    green = next(r for r in rows if r["kind"] == "green")
    assert green["hit60"] == 1.0 and green["judged"]
    costs = cost_table(marks, (0.0, 100.0))
    rug = next(r for r in costs if r["kind"] == "rug")
    assert rug["dies_at_bps"] == 0.0             # negative edge dies at 0
    green_c = next(r for r in costs if r["kind"] == "green")
    assert green_c["dies_at_bps"] is None        # +20% survives 100 bps
    assert green_c["mean_100bps_pct"] < green_c["mean_0bps_pct"]


def test_calibration_oos_finds_real_edge_not_fake():
    real = calibration_oos(_marks(edge=True),
                           walk_forward(_marks(edge=True), gap_s=600,
                                        min_train=60))
    assert real and real["auc"] > 0.55           # planted edge is found
    assert real["brier"] < real["brier_base"]    # calibration adds lift
    fake_marks = _marks(edge=False, seed=11)
    fake = calibration_oos(fake_marks,
                           walk_forward(fake_marks, gap_s=600,
                                        min_train=60))
    assert fake and abs(fake["auc"] - 0.5) < 0.1     # canary: no invention
    assert fake["brier"] >= fake["brier_base"] - 0.01


def test_hour_table_buckets_by_local_block():
    # utc_h 20 -> local 13 (UTC-7): afternoon block; winners land there
    marks = ([_mark(i, p60=1.5) for i in range(10)]
             + [_mark(i + 50, p60=0.5) for i in range(10)])
    for m in marks[:10]:
        m["f"]["utc_h"] = 20
    for m in marks[10:]:
        m["f"]["utc_h"] = 0                      # local 17: evening block
    rows = hour_table(marks)
    aft = next(r for r in rows if r["block"] == "afternoon 13-15")
    eve = next(r for r in rows if r["block"] == "evening 16-18")
    assert aft["hit60"] == 1.0 and eve["hit60"] == 0.0
    assert hour_table([_mark(1)] * 3) == []      # thin + no utc_h: silent


def test_report_and_render(tmp_path):
    rep = report(_marks(), n_folds=3)
    assert rep["n_marks"] == 400 and rep["kinds"]
    assert any("fresh-green" in v for v in rep["verdict"])
    md = render_md(rep)
    assert "## Verdict" in md and "fresh-green" in md
    p = tmp_path / "scored.jsonl"
    p.write_text("\n".join(json.dumps(m) for m in _marks(50))
                 + "\nnot json\n" + json.dumps(_mark(1, p0=0)) + "\n")
    loaded = load_marks(str(p))
    assert len(loaded) == 50                     # junk + unpriced skipped
    assert loaded == sorted(loaded, key=lambda m: m["t0"])


def test_loader_keeps_verified_dead_and_excludes_legacy_unknown(tmp_path):
    priced = _mark(1, p60=2.0)
    dead = _mark(2, p60=0.0)
    dead["outcomes"] = {"p60": {"status": "dead",
                                "source": "jupiter-route",
                                "observed_at": 2.0,
                                "reason": "verified-no-route"}}
    unknown = _mark(3, p60=0.0)
    path = tmp_path / "marks.jsonl"
    path.write_text("\n".join(map(json.dumps, [priced, dead, unknown])) + "\n")
    rows = load_marks(str(path))
    assert [m["t0"] for m in rows] == [1, 2]
    assert rows[1]["p60"] == 0.0
    assert coverage(str(path)) == {
        "total": 3, "resolved": 2, "priced": 1,
        "dead": 1, "unknown": 1, "pending": 0}


def test_report_counts_coverage_and_caps_resolved_returns():
    winner = _mark(1, p60=2.0)
    dead = _mark(2, p60=0.0)
    dead["outcomes"] = {"p60": {"status": "dead",
                                "source": "jupiter-route",
                                "observed_at": 2.0,
                                "reason": "verified-no-route"}}
    outlier = _mark(3, p60=100.0)
    marks = [winner, dead, outlier]
    rep = report(marks, grid_bps=(0.0, 300.0), coverage_counts={
        "total": 4, "resolved": 3, "priced": 2, "dead": 1,
        "unknown": 1, "pending": 0})
    assert rep["coverage"]["unknown"] == 1
    row = rep["costs"][0]
    assert row["capped_mean_300pct"] == {0.0: 0.0, 300.0: -0.015}
    assert "## Capped returns" in render_md(rep)


def test_loader_skips_non_object_rows_and_canonicalizes_numeric_inputs(tmp_path):
    mark = _mark("4", p0="1", p60="2")
    path = tmp_path / "marks.jsonl"
    path.write_text("\n".join(map(json.dumps, [[], mark])) + "\n")
    rows = load_marks(str(path))
    assert len(rows) == 1
    assert rows[0]["p0"] == 1.0 and rows[0]["t0"] == 4.0
    assert rows[0]["p60"] == 2.0


def test_malformed_outcomes_does_not_stop_coverage_or_loading(tmp_path):
    malformed = _mark(1, p60="0")
    malformed["outcomes"] = []
    priced = _mark(2, p60=2.0)
    path = tmp_path / "marks.jsonl"
    path.write_text("\n".join(map(json.dumps, [malformed, priced])) + "\n")
    assert [row["t0"] for row in load_marks(str(path))] == [2.0]
    assert coverage(str(path)) == {
        "total": 2, "resolved": 1, "priced": 1,
        "dead": 0, "unknown": 1, "pending": 0}


def test_report_excludes_corrupt_gross_before_every_analysis():
    marks = _marks(200)
    clean = report(marks, n_folds=3, gap_s=600)
    corrupt = _mark(marks[-1]["t0"] + 60, kind="corrupt-only",
                    p60=51.0, score=100.0)
    guarded = report(marks + [corrupt], n_folds=3, gap_s=600)
    assert guarded["n_marks"] == clean["n_marks"] == 200
    assert guarded["n_corrupt_excluded"] == 1
    assert guarded["coverage"]["total"] == 201
    assert guarded["coverage"]["resolved"] == 201
    assert guarded["n_folds"] == clean["n_folds"]
    assert guarded["kinds"] == clean["kinds"]
    assert guarded["calibration"] == clean["calibration"]
    assert "corrupt-only" not in {row["kind"] for row in guarded["costs"]}
    assert "excluded 1 corrupt >50x" in render_md(guarded)


def test_capped_return_limits_included_ten_x_winner_to_300_percent():
    rep = report([_mark(1, p60=10.0)], grid_bps=(0.0, 300.0))
    capped = rep["costs"][0]["capped_mean_300pct"]
    assert capped == {0.0: 3.0, 300.0: 3.0}
