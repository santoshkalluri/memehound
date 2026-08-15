"""build-mooner-handles: outcomes measured FROM the tweet (audit D9).

The old build bound the tweet's t and never used it, so 75.9% of credited
(handle, mint) pairs had the tweet arriving AFTER the run it was credited
for. Only tweets BEFORE the move may score."""
import importlib.util
import os
import sqlite3

_SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts",
                       "build-mooner-handles.py")
_spec = importlib.util.spec_from_file_location("build_mooner_handles",
                                               _SCRIPT)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def test_post_run_tweet_earns_no_credit():
    pts = [(100.0, 1.0), (1000.0, 5.0), (4000.0, 10.0)]
    # the coin already mooned; the tweet lands after all price truth
    assert mod.score_call(pts, 5000.0) is None


def test_tweet_before_the_run_scores_the_hit():
    pts = [(100.0, 1.0), (1000.0, 2.0), (4000.0, 6.0)]
    assert mod.score_call(pts, 50.0) is True


def test_mid_series_tweet_anchors_at_the_tweet_not_our_first_mark():
    # 10x before the tweet, flat after: the old build credited this
    pts = [(0.0, 0.1), (900.0, 1.0), (1000.0, 1.0), (2000.0, 1.1)]
    assert mod.score_call(pts, 950.0) is False


def test_stale_anchor_is_unscorable():
    lag = mod.ANCHOR_MAX_LAG_S
    pts = [(lag + 100.0, 1.0), (lag + 200.0, 9.0)]
    assert mod.score_call(pts, 0.0) is None            # first point too late
    assert mod.score_call(pts, 200.0) is True          # inside the bound


def test_peak_beyond_the_horizon_does_not_count():
    h = mod.HORIZON_S
    pts = [(0.0, 1.0), (600.0, 1.2), (h + 600.0, 10.0)]
    assert mod.score_call(pts, 0.0) is False


def test_anchor_only_pair_has_no_outcome():
    assert mod.score_call([(100.0, 1.0)], 50.0) is None


def test_first_calls_keeps_the_earliest_tweet(tmp_path):
    db = tmp_path / "e.db"
    con = sqlite3.connect(db)
    con.execute("create table events(t real, stage text, mint text,"
                " payload_json text)")
    rows = [
        (200.0, "gmgn_x", "M1", '{"token_address":"M1",'
                                '"screen_name":"@Alpha"}'),
        (100.0, "gmgn_x", "M1", '{"token_address":"M1",'
                                '"screen_name":"alpha"}'),
        (150.0, "gmgn_x", "M1", '{"token_address":"M1",'
                                '"screen_name":""}'),      # no handle
        (300.0, "other", "M1", '{"token_address":"M1",'
                               '"screen_name":"alpha"}'),  # wrong stage
    ]
    con.executemany("insert into events values(?,?,?,?)", rows)
    con.commit()
    calls = mod.first_calls(con)
    assert calls == {("alpha", "M1"): 100.0}   # case-folded, earliest wins
