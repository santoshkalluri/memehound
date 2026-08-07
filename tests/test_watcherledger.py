"""Watcher-ledger attribution and fixed-rule walk-forward tests."""
import copy
import sqlite3

from memehound.watcherledger import (
    AnalysisRow,
    Attribution,
    associate_wallets,
    cohort_breakdown,
    evaluate_rule,
)


def events_db():
    con = sqlite3.connect(":memory:")
    con.execute("""create table events (
        id integer primary key autoincrement, t real not null,
        stage text not null, action text not null, decision text,
        reason text, mint text, symbol text, wallet text, side text,
        mode text, payload_json text not null)""")
    return con


def add_buy(con, t, mint, wallet):
    con.execute(
        "insert into events (t,stage,action,mint,wallet,side,payload_json) "
        "values (?,?,?,?,?,?,?)",
        (t, "wallet", "event", mint, wallet, "BUY", "{}"))


def resolved_row(index, p60, *, wallet=None, mint=None):
    wallet = wallet or f"W{index}"
    status = "dead" if p60 == 0.0 else "priced"
    return AnalysisRow(
        mark={"mint": mint or f"M{index}",
              "t0": 1_000_000.0 + index * 20_000,
              "p0": 1.0, "p60": p60,
              "outcomes": {"p60": {"status": status,
                                      "source": ("jupiter-route"
                                                 if status == "dead"
                                                 else "test"),
                                      "observed_at": 1.0}}, "f": {}},
        attribution=Attribution(
            wallets=(wallet,), roles={wallet: "watcher"},
            cluster_ids=(wallet,), independent_count=1,
            minimum_independent_count=1, threshold_verified=True,
            nonroster_verified=True,
            roles_verified=True, clusters_verified=True,
            source="frozen-mark"))


def unknown_row(index):
    row = resolved_row(index, 1.0)
    mark = copy.deepcopy(row.mark)
    mark["p60"] = None
    mark["outcomes"]["p60"] = {
        "status": "unknown", "source": "gmgn-kline-1m",
        "observed_at": 1.0, "reason": "no-nearby-candle"}
    return AnalysisRow(mark=mark, attribution=row.attribution)


def test_frozen_attribution_wins_over_database_reconstruction():
    con = events_db()
    add_buy(con, 900.0, "M", "DB_ONLY")
    mark = {"mint": "M", "t0": 1000.0, "f": {
        "quorum_wallets": ["W2", "W1"],
        "quorum_roles": {"W1": "watcher", "W2": "sensor"},
        "quorum_clusters": {"W1": "C1", "W2": "C2"},
        "independent_count": 2}}
    got = associate_wallets(mark, con)
    assert got.wallets == ("W1", "W2")
    assert got.roles == {"W1": "watcher", "W2": "sensor"}
    assert got.cluster_ids == ("C1", "C2")
    assert got.independent_count == 2
    assert got.minimum_independent_count == 2
    assert got.threshold_verified and got.nonroster_verified
    assert got.roles_verified and got.clusters_verified
    assert got.source == "frozen-mark"


def test_reconstruction_is_bounded_distinct_and_explicitly_unverified():
    con = events_db()
    add_buy(con, -801.0, "M", "TOO_OLD")
    add_buy(con, -800.0, "M", "W2")
    add_buy(con, 900.0, "M", "W1")
    add_buy(con, 950.0, "M", "W1")
    add_buy(con, 999.0, "OTHER", "WRONG_MINT")
    got = associate_wallets({"mint": "M", "t0": 1000.0, "f": {}}, con)
    assert got.wallets == ("W1", "W2")
    assert got.roles == {}
    assert got.cluster_ids == ()
    assert got.independent_count is None
    assert got.minimum_independent_count == 2
    assert got.threshold_verified and got.nonroster_verified
    assert not got.roles_verified and not got.clusters_verified
    assert got.source == "reconstructed-events"


def test_rule_cannot_pass_on_wallet_profit_concentration():
    rows = [resolved_row(i, 1.20, wallet="ONE") for i in range(400)]
    result = evaluate_rule(rows, lambda _row: True, cost=0.03,
                           folds=5, gap_s=14400)
    assert not result["passed"]
    assert "wallet-profit-concentration" in result["failures"]


def test_unknown_sensitivity_can_block_an_apparent_positive_rule():
    rows = [resolved_row(i, 1.20) for i in range(400)]
    rows += [unknown_row(10_000 + i) for i in range(100)]
    result = evaluate_rule(rows, lambda _row: True, cost=0.03,
                           folds=5, gap_s=14400)
    assert "unknown-coverage-reverses-sign" in result["failures"]


def test_duplicate_mints_cannot_manufacture_a_pass():
    rows = [resolved_row(i, 1.20, mint="REPEATED") for i in range(300)]
    rows.append(resolved_row(999, 0.0, mint="ONE_REAL_LOSER"))
    result = evaluate_rule(rows, lambda _row: True, cost=0.03,
                           folds=1, gap_s=0)
    assert result["mean"] > 0
    assert result["mint_clustered_mean"] <= 0
    assert "duplicate-mint-dependence" in result["failures"]


def test_three_percent_cost_and_fifty_x_guard_are_applied():
    rows = [resolved_row(1, 1.02), resolved_row(2, 60.0)]
    result = evaluate_rule(rows, lambda _row: True, cost=0.03,
                           folds=1, gap_s=0)
    assert result["n_corrupt_excluded"] == 1
    assert result["returns"] == [-0.01]


def test_reconstructed_rows_can_describe_but_never_authorize():
    row = resolved_row(1, 2.0)
    reconstructed = Attribution(
        wallets=("W1", "W2"), roles={}, cluster_ids=(),
        independent_count=None, minimum_independent_count=2,
        threshold_verified=True, nonroster_verified=True,
        roles_verified=False, clusters_verified=False,
        source="reconstructed-events")
    rows = [AnalysisRow(mark=copy.deepcopy(row.mark),
                        attribution=reconstructed) for _ in range(300)]
    result = evaluate_rule(rows, lambda _row: True, folds=1, gap_s=0)
    assert result["wallet_concentration_authority"] == "descriptive"
    assert "unverified-wallet-profit-concentration" in result["failures"]
    assert not result["passed"]


def test_exact_rule_rejects_unverified_historical_attribution():
    row = resolved_row(1, 2.0)
    unverified = Attribution(
        wallets=("W1", "W2"), roles={}, cluster_ids=(),
        independent_count=None, minimum_independent_count=2,
        threshold_verified=True, nonroster_verified=True,
        roles_verified=False, clusters_verified=False,
        source="reconstructed-events")
    result = evaluate_rule(
        [AnalysisRow(mark=row.mark, attribution=unverified)] * 300,
        lambda _row: True, folds=1, gap_s=0,
        require_exact_attribution=True)
    assert "unverified-historical-attribution" in result["failures"]
    assert not result["passed"]


def test_folds_are_time_intervals_and_purge_their_left_edge():
    rows = [resolved_row(i, 1.20 if i != 2 else 0.0) for i in range(5)]
    result = evaluate_rule(rows, lambda _row: True, folds=2, gap_s=20_000)
    assert len(result["folds"]) == 2
    assert result["folds"][0]["n_resolved"] == 2
    # The row at the second fold's exact left edge is purged.
    assert result["folds"][1]["n_resolved"] == 2
    assert result["folds"][0]["left_t"] < result["folds"][0]["right_t"]
    assert result["folds"][1]["includes_right_boundary"]


def test_cohort_breakdown_reports_only_thirty_observation_wallets_and_pairs():
    rows = []
    for i in range(30):
        row = resolved_row(i, 1.20, wallet="A")
        attr = Attribution(
            wallets=("A", "B"), roles={"A": "watcher", "B": "sensor"},
            cluster_ids=("A", "B"), independent_count=2,
            minimum_independent_count=2, threshold_verified=True,
            nonroster_verified=True, roles_verified=True,
            clusters_verified=True, source="frozen-mark")
        rows.append(AnalysisRow(mark=row.mark, attribution=attr))
    rows.append(resolved_row(100, 1.20, wallet="TOO_THIN"))
    got = cohort_breakdown(rows)
    assert set(got) == {"wallet:A", "wallet:B", "pair:A+B"}
    assert all(item["n"] == 30 for item in got.values())
