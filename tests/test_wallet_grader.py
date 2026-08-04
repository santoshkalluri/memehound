import json
import sqlite3

from memehound.models import WalletGrade
from memehound.wallet_grader import (
    build_population,
    build_parser,
    build_wallet_day_rows,
    gate_result,
    grade_bucket,
    main,
    outcome_bucket,
    read_cached_events,
    reduce_predictions,
    recommend_actions,
    score_predictions,
    stream_active_wallets,
    write_shadow_report,
)


def _write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def _logdb(path):
    con = sqlite3.connect(path)
    con.execute(
        """
        create table events (
            id integer primary key autoincrement,
            t real not null,
            stage text not null,
            action text not null,
            decision text,
            reason text,
            mint text,
            symbol text,
            wallet text,
            side text,
            mode text,
            payload_json text not null
        )
        """
    )
    return con


def _cache(path):
    con = sqlite3.connect(path)
    con.execute(
        """
        create table wallet_events (
            wallet text not null,
            sig text not null,
            mint text not null,
            side text not null,
            token_amount real not null,
            sol_amount real not null,
            ts real not null,
            primary key (wallet, sig, mint, side)
        )
        """
    )
    return con


def test_population_uses_copy_watch_and_recent_demoted_without_mutating_rosters(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    tracked = {"copyA": {"net_sol": 5}, "overlap": {"net_sol": 3}}
    _write_json(data / "tracked.json", tracked)
    _write_json(data / "sensors.json", {"sensorA": {}})
    _write_json(data / "slow-tracked.json", {"slowA": {}})
    _write_json(
        data / "graded.json",
        {
            "watchA": {"net_sol": 9.0, "closed_trades": 5},
            "watchThin": {"net_sol": 8.0, "closed_trades": 2},
            "watchLoss": {"net_sol": -1.0, "closed_trades": 8},
            "overlap": {"net_sol": 99.0, "closed_trades": 9},
        },
    )
    con = _logdb(data / "memehound.db")
    con.execute(
        "insert into events(t,stage,action,decision,wallet,payload_json) values(?,?,?,?,?,?)",
        (190000.0, "scout", "revalidate", "demoted", "demotedA", "{}"),
    )
    con.execute(
        "insert into events(t,stage,action,decision,wallet,payload_json) values(?,?,?,?,?,?)",
        (100.0, "scout", "revalidate", "demoted", "oldDemoted", "{}"),
    )
    con.commit()
    con.close()

    rows = build_population(data, as_of=200000.0, watch_limit=2, demoted_days=1)
    by_wallet = {r.wallet: r for r in rows}

    assert by_wallet["copyA"].groups == ("copy",)
    assert by_wallet["overlap"].groups == ("copy",)
    assert by_wallet["watchA"].groups == ("watch",)
    assert by_wallet["demotedA"].groups == ("demoted",)
    assert "watchThin" not in by_wallet
    assert "watchLoss" not in by_wallet
    assert "oldDemoted" not in by_wallet
    assert json.loads((data / "tracked.json").read_text(encoding="utf-8")) == tracked


def test_stream_activity_and_cache_amounts_are_read_separately(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    log = _logdb(data / "memehound.db")
    log.execute(
        "insert into events(t,stage,action,wallet,side,payload_json) values(?,?,?,?,?,?)",
        (100.0, "wallet", "event", "W1", "BUY", "{}"),
    )
    log.execute(
        "insert into events(t,stage,action,wallet,side,payload_json) values(?,?,?,?,?,?)",
        (101.0, "wallet", "event", "W2", "SELL", "{}"),
    )
    log.execute(
        "insert into events(t,stage,action,wallet,side,payload_json) values(?,?,?,?,?,?)",
        (102.0, "wallet", "event", "W3", "BUY", "{}"),
    )
    log.commit()
    log.close()

    cache = _cache(data / "wallet-events.db")
    cache.executemany(
        "insert into wallet_events(wallet,sig,mint,side,token_amount,sol_amount,ts) values(?,?,?,?,?,?,?)",
        [
            ("W1", "sig1", "M1", "BUY", 10.0, 1.0, 100.0),
            ("W1", "sig2", "M1", "SELL", 10.0, 1.5, 110.0),
        ],
    )
    cache.commit()
    cache.close()

    assert stream_active_wallets(data / "memehound.db", {"W1", "W2"}, 99.0, 102.0) == {
        "W1",
        "W2",
    }
    events = read_cached_events(data / "wallet-events.db", "W1", 99.0, 120.0)
    assert [e.side for e in events] == ["BUY", "SELL"]
    assert [e.sol_amount for e in events] == [1.0, 1.5]


def test_wallet_day_rows_separate_backfill_dormant_and_coverage_gap(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _write_json(data / "tracked.json", {})
    _write_json(data / "sensors.json", {})
    _write_json(data / "slow-tracked.json", {})
    _write_json(data / "graded.json", {})
    log = _logdb(data / "memehound.db")
    log.execute(
        "insert into events(t,stage,action,wallet,side,payload_json) values(?,?,?,?,?,?)",
        (100.0, "wallet", "event", "activeNoCache", "BUY", "{}"),
    )
    log.commit()
    log.close()

    rows = build_wallet_day_rows(
        [
            type("P", (), {"wallet": "activeNoCache", "groups": ("watch",)})(),
            type("P", (), {"wallet": "inactiveWatch", "groups": ("watch",)})(),
            type("P", (), {"wallet": "inactiveCopy", "groups": ("copy",)})(),
        ],
        stream_db=data / "memehound.db",
        cache_paths=[data / "wallet-events.db"],
        start_ts=99.0,
        end_ts=120.0,
    )
    by_wallet = {r["wallet"]: r for r in rows}
    assert by_wallet["activeNoCache"]["outcome"] == "unknown"
    assert by_wallet["activeNoCache"]["outcome_detail"] == "needs_backfill"
    assert by_wallet["inactiveWatch"]["outcome"] == "unknown"
    assert by_wallet["inactiveWatch"]["outcome_detail"] == "coverage_gap"
    assert by_wallet["inactiveCopy"]["outcome"] == "not_useful"
    assert by_wallet["inactiveCopy"]["outcome_detail"] == "dormant"

    missing_db_rows = build_wallet_day_rows(
        [type("P", (), {"wallet": "noCoverage", "groups": ("watch",)})()],
        stream_db=data / "missing.db",
        cache_paths=[data / "wallet-events.db"],
        start_ts=99.0,
        end_ts=120.0,
    )
    assert missing_db_rows[0]["outcome"] == "unknown"
    assert missing_db_rows[0]["outcome_detail"] == "coverage_gap"


def test_bucket_rules_make_mixed_and_dormant_explicit():
    assert grade_bucket(WalletGrade("G", closed_trades=4, wins=3, net_sol=0.1)) == "good"
    assert grade_bucket(WalletGrade("G", closed_trades=5, wins=3, net_sol=0.1)) == "good"
    assert grade_bucket(WalletGrade("B", closed_trades=4, wins=1, net_sol=-0.1)) == "bad"
    assert grade_bucket(WalletGrade("B", closed_trades=5, wins=2, net_sol=-0.1)) == "bad"
    assert grade_bucket(WalletGrade("M1", closed_trades=6, wins=3, net_sol=1.0)) == "mixed"
    assert grade_bucket(WalletGrade("M2", closed_trades=20, wins=13, net_sol=-0.5)) == "mixed"
    assert grade_bucket(WalletGrade("U", closed_trades=3, wins=3, net_sol=9.0)) == "unknown"
    assert grade_bucket(WalletGrade("Z", closed_trades=4, wins=4, net_sol=0.0)) == "mixed"

    assert outcome_bucket(None, coverage_known=True) == "not_useful"
    assert outcome_bucket(None, coverage_known=False) == "unknown"
    assert outcome_bucket(WalletGrade("D", closed_trades=0, wins=0, net_sol=0.0), coverage_known=True) == "not_useful"
    assert outcome_bucket(WalletGrade("G", closed_trades=5, wins=3, net_sol=0.1), coverage_known=True) == "useful"
    assert outcome_bucket(WalletGrade("M", closed_trades=5, wins=3, net_sol=-0.1), coverage_known=True) == "not_useful"


def test_reduce_predictions_dedupes_wallet_days_and_conflicts_become_mixed():
    predictions = reduce_predictions(
        [
            {"wallet": "sameGood", "wallet_day": "2026-08-03", "bucket": "good"},
            {"wallet": "sameGood", "wallet_day": "2026-08-03", "bucket": "good"},
            {"wallet": "conflict", "wallet_day": "2026-08-03", "bucket": "good"},
            {"wallet": "conflict", "wallet_day": "2026-08-03", "bucket": "bad"},
            {"wallet": "unknown", "wallet_day": "2026-08-03", "bucket": "unknown"},
        ]
    )

    by_key = {(r["wallet"], r["wallet_day"]): r for r in predictions}
    assert by_key[("sameGood", "2026-08-03")]["bucket"] == "good"
    assert by_key[("conflict", "2026-08-03")]["bucket"] == "mixed"
    assert by_key[("conflict", "2026-08-03")]["prediction_count"] == 2
    assert len(predictions) == 3


def test_scoring_abstains_on_mixed_predictions_and_recomputes_baseline():
    predictions = [
        {"wallet": "good", "wallet_day": "2026-08-03", "bucket": "good"},
        {"wallet": "bad", "wallet_day": "2026-08-03", "bucket": "bad"},
        {"wallet": "quiet", "wallet_day": "2026-08-03", "bucket": "good"},
        {"wallet": "mixed", "wallet_day": "2026-08-03", "bucket": "mixed"},
        {"wallet": "unknown", "wallet_day": "2026-08-03", "bucket": "unknown"},
        {"wallet": "outage", "wallet_day": "2026-08-03", "bucket": "bad"},
    ]
    outcomes = {
        "good@2026-08-03": {"outcome": "useful"},
        "bad@2026-08-03": {"outcome": "not_useful"},
        "quiet@2026-08-03": {"outcome": "not_useful", "outcome_detail": "dormant"},
        "mixed@2026-08-03": {"outcome": "useful"},
        "unknown@2026-08-03": {"outcome": "not_useful"},
        "outage@2026-08-03": {"outcome": "unknown"},
    }

    score = score_predictions(predictions, outcomes)

    assert score["actionable_wallet_days"] == 3
    assert score["abstained_wallet_days"] == 2
    assert score["not_useful_actionable_wallet_days"] == 2
    assert score["actionable_correct"] == 2
    assert round(score["actionable_accuracy"], 4) == round(2 / 3, 4)
    assert round(score["baseline_all_good_accuracy"], 4) == round(1 / 3, 4)
    assert round(score["actionable_coverage"], 4) == round(3 / 5, 4)
    assert score["rows"][2]["correct"] is False


def test_scoring_counts_same_wallet_on_different_days_as_two_wallet_days():
    predictions = [
        {"wallet": "repeat", "wallet_day": "2026-08-02", "bucket": "good"},
        {"wallet": "repeat", "wallet_day": "2026-08-03", "bucket": "bad"},
    ]
    outcomes = {
        "repeat@2026-08-02": {"outcome": "useful"},
        "repeat@2026-08-03": {"outcome": "not_useful"},
    }

    score = score_predictions(predictions, outcomes)

    assert score["actionable_wallet_days"] == 2
    assert score["actionable_correct"] == 2


def test_day_stamped_prediction_does_not_fall_back_to_bare_wallet_outcome():
    score = score_predictions(
        [{"wallet": "repeat", "wallet_day": "2026-08-03", "bucket": "good"}],
        {"repeat": {"outcome": "useful"}},
    )

    assert score["evaluable_wallet_days"] == 0
    assert score["actionable_wallet_days"] == 0


def test_reduced_conflicting_predictions_abstain_when_scored():
    predictions = reduce_predictions(
        [
            {"wallet": "conflict", "wallet_day": "2026-08-03", "bucket": "good"},
            {"wallet": "conflict", "wallet_day": "2026-08-03", "bucket": "bad"},
        ]
    )
    score = score_predictions(
        predictions,
        {"conflict@2026-08-03": {"outcome": "not_useful"}},
    )

    assert score["evaluable_wallet_days"] == 1
    assert score["actionable_wallet_days"] == 0
    assert score["abstained_wallet_days"] == 1


def test_gate_boundaries_and_bad_sample_count_outcomes():
    passing = {
        "actionable_accuracy": 0.65,
        "lift_vs_baseline": 0.05,
        "actionable_wallet_days": 100,
        "not_useful_actionable_wallet_days": 25,
        "actionable_coverage": 0.40,
    }
    assert gate_result(passing)["passed"] is True

    low_accuracy = dict(passing, actionable_accuracy=0.64999)
    assert gate_result(low_accuracy)["checks"]["accuracy_floor"] is False

    low_lift = dict(passing, lift_vs_baseline=0.04999)
    assert gate_result(low_lift)["checks"]["baseline_lift"] is False

    low_bad_sample = dict(passing, not_useful_actionable_wallet_days=24)
    assert gate_result(low_bad_sample)["checks"]["bad_sample_size"] is False

    low_coverage = dict(passing, actionable_coverage=0.39999)
    assert gate_result(low_coverage)["checks"]["coverage_floor"] is False


def test_recommendations_are_shadow_only_and_write_under_output_dir(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    tracked_path = data / "tracked.json"
    original = {"copyBad": {"net_sol": 2}, "copyGood": {"net_sol": 5}}
    _write_json(tracked_path, original)

    rows = [
        {"wallet": "copyBad", "groups": ["copy"], "bucket": "bad", "outcome": "not_useful"},
        {"wallet": "copyGood", "groups": ["copy"], "bucket": "good", "outcome": "useful"},
        {"wallet": "watchGood", "groups": ["watch"], "bucket": "good", "outcome": "useful"},
        {"wallet": "oldGood", "groups": ["demoted"], "bucket": "good", "outcome": "useful"},
        {"wallet": "watchMixed", "groups": ["watch"], "bucket": "mixed", "outcome": "not_useful"},
    ]

    recs = recommend_actions(rows)
    by_wallet = {r["wallet"]: r["action"] for r in recs}
    assert by_wallet == {
        "copyBad": "warn_copy_wallet",
        "copyGood": "keep_copy_wallet",
        "watchGood": "promote_candidate",
        "oldGood": "rehabilitation_candidate",
        "watchMixed": "no_action",
    }

    out = tmp_path / "shadow-out"
    written = write_shadow_report(out, "2026-08-03", {"summary": 1}, rows, recs)

    assert {p.name for p in written} == {
        "2026-08-03-summary.json",
        "2026-08-03-wallet-days.jsonl",
        "2026-08-03-recommendations.jsonl",
    }
    assert json.loads(tracked_path.read_text(encoding="utf-8")) == original


def test_cli_rejects_output_outside_wallet_grader_namespace(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    _write_json(data / "tracked.json", {})
    _write_json(data / "sensors.json", {})
    _write_json(data / "slow-tracked.json", {})
    _write_json(data / "graded.json", {})

    rc = main(
        [
            "snapshot",
            "--data-dir",
            str(data),
            "--out-dir",
            str(tmp_path / "elsewhere"),
        ]
    )

    assert rc == 2
    assert not (tmp_path / "elsewhere").exists()


def test_parser_keeps_helius_backfill_explicitly_off_by_default():
    args = build_parser().parse_args(["snapshot"])
    assert args.allow_helius is False
    assert args.out_dir == "data/wallet-grader"
