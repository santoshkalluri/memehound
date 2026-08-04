"""Watch-tier seat selection: active wallets outrank retired legends.

2026-08-04: 70% of the 500 live seats had gone to wallets with no event in
3+ days (18 never) because selection ranked lifetime net_sol over a graded
book flooded with mined-historic winners. The live ear must point at wallets
that still trade.
"""
import json
import os
import time

from memehound.scout import select_watch_tier

NOW = 1_800_000_000.0
DAY = 86400.0


def g(net, closed=5, at=None):
    return {"net_sol": net, "closed_trades": closed,
            "at": NOW if at is None else at}


def picks(sel):
    return [w for w, _ in sel]


def test_legacy_default_is_pure_net_sol():
    graded = {"LEGEND": g(500), "WORKER": g(5)}
    sel = select_watch_tier(graded, set(), 1, active_map={"WORKER": NOW},
                            now=NOW, active_days=0)
    assert picks(sel) == ["LEGEND"]


def test_active_worker_outranks_sleeping_legend():
    graded = {"LEGEND": g(500), "WORKER": g(5)}
    amap = {"LEGEND": NOW - 30 * DAY, "WORKER": NOW - 1 * DAY}
    sel = select_watch_tier(graded, set(), 1, active_map=amap, now=NOW,
                            active_days=7)
    assert picks(sel) == ["WORKER"]
    # legend still fills a leftover seat rather than vanishing
    sel2 = select_watch_tier(graded, set(), 2, active_map=amap, now=NOW,
                             active_days=7)
    assert picks(sel2) == ["WORKER", "LEGEND"]


def test_fair_trial_seats_fresh_import_without_history():
    # a fresh Dune import has a grade but no walk history yet — it must get
    # seated and observed, not treated as inactive-forever
    graded = {"LEGEND": g(500, at=NOW - 40 * DAY), "NEWBIE": g(4, at=NOW)}
    amap = {"LEGEND": NOW - 30 * DAY}          # NEWBIE absent = never walked
    sel = select_watch_tier(graded, set(), 1, active_map=amap, now=NOW,
                            active_days=7, trial_days=7)
    assert picks(sel) == ["NEWBIE"]


def test_stale_grade_without_history_waits_in_leftover_band():
    graded = {"OLDMYSTERY": g(50, at=NOW - 40 * DAY), "WORKER": g(5)}
    amap = {"WORKER": NOW}                     # OLDMYSTERY never walked
    sel = select_watch_tier(graded, set(), 1, active_map=amap, now=NOW,
                            active_days=7, trial_days=7)
    assert picks(sel) == ["WORKER"]


def test_quality_bar_and_already_still_apply():
    graded = {"ROSTERED": g(90), "NOPROFIT": g(-1), "THIN": g(9, closed=2),
              "OK": g(1)}
    amap = {w: NOW for w in graded}
    sel = select_watch_tier(graded, {"ROSTERED"}, 4, active_map=amap,
                            now=NOW, active_days=7)
    assert picks(sel) == ["OK"]


def test_sticky_incumbents_and_churn_bound():
    graded = {"INC_A": g(10), "INC_B": g(9), "NEW_HI": g(100),
              "NEW_MID": g(50), "SLEEPER": g(400)}
    amap = {"INC_A": NOW, "INC_B": NOW, "NEW_HI": NOW, "NEW_MID": NOW,
            "SLEEPER": NOW - 30 * DAY}
    # 2 seats, both held; churn budget 1: only the single best newcomer
    # displaces the weakest incumbent — the other seat survives the re-sort
    sel = select_watch_tier(graded, set(), 2, active_map=amap, now=NOW,
                            active_days=7, max_churn=1,
                            incumbents=["INC_A", "INC_B"])
    assert picks(sel) == ["NEW_HI", "INC_A"]
    # churn 0 = no stickiness (legacy full re-sort of the live band)
    sel2 = select_watch_tier(graded, set(), 2, active_map=amap, now=NOW,
                             active_days=7, max_churn=0,
                             incumbents=["INC_A", "INC_B"])
    assert picks(sel2) == ["NEW_HI", "NEW_MID"]


def test_dormant_incumbent_freed_without_spending_churn():
    graded = {"INC_DEAD": g(300), "INC_LIVE": g(8), "NEW_A": g(20),
              "NEW_B": g(15)}
    amap = {"INC_DEAD": NOW - 30 * DAY, "INC_LIVE": NOW, "NEW_A": NOW,
            "NEW_B": NOW}
    # INC_DEAD went dormant: its seat frees OUTSIDE the churn budget — proof:
    # even with max_churn=1 the freed seat goes to NEW_A and the budget is
    # still available for NEW_B to displace the weakest live incumbent
    sel = select_watch_tier(graded, set(), 2, active_map=amap, now=NOW,
                            active_days=7, max_churn=1,
                            incumbents=["INC_DEAD", "INC_LIVE"])
    assert set(picks(sel)) == {"NEW_A", "NEW_B"}
    # and no budget size ever protects a dormant incumbent: stickiness only
    # applies to seats whose holders still make the live band
    sel0 = select_watch_tier(graded, set(), 2, active_map=amap, now=NOW,
                             active_days=7, max_churn=1_000_000,
                             incumbents=["INC_DEAD", "INC_LIVE"])
    assert "INC_DEAD" not in picks(sel0)


def test_v2_compute_streamed_prefers_export(tmp_path):
    from v2.bridge import compute_streamed
    d = str(tmp_path)
    json.dump({"ROSTER": {}}, open(os.path.join(d, "tracked.json"), "w"))
    json.dump({"LEGEND": g(500), "WORKER": g(5)},
              open(os.path.join(d, "graded.json"), "w"))
    # no export file -> legacy mirror ranks by net_sol
    assert "LEGEND" in compute_streamed(d)
    # export file wins outright: it is v1's actual pick
    json.dump({"ts": time.time(), "watch": ["WORKER"]},
              open(os.path.join(d, "watch-tier.json"), "w"))
    got = compute_streamed(d)
    assert "WORKER" in got and "LEGEND" not in got and "ROSTER" in got
    # corrupt export falls back to the mirror instead of crashing
    open(os.path.join(d, "watch-tier.json"), "w").write("{broken")
    assert "LEGEND" in compute_streamed(d)
