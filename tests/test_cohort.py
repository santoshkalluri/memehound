"""C5 COHORT TAGGING (plan-grader-overhaul-2026-08-11, success metric):
the pre-registered verdict instrument. Deploy marker written once;
seatings stamp their provenance; cohort_for resolves incumbent / plan /
other for EVERY wallet origin; the trader stamps rows; the brief renders
the two columns. Correct-by-construction is the whole point — the matrix
below is the proof."""
import json
import os
import time

import pytest

from memehound import bench, brief, cohort
from memehound.models import Position, WalletGrade
from memehound.scout import Store

NOW = 1_800_000_000.0


def _arm(cfg):
    cfg._d["scout"]["cohort_tagging"] = True
    return cfg


def _grade(w, net=5.0, closed=6, wins=5):
    return WalletGrade(wallet=w, closed_trades=closed, wins=wins,
                       net_sol=net)


def _store(cfg, stamp=True):
    s = Store(cfg.data_dir)
    s._stamp_seats = stamp
    return s


# ------------------------------------------------------------- the marker


def test_marker_written_once_with_the_incumbent_snapshot(cfg):
    _arm(cfg)
    store = _store(cfg)
    store.wallets["FASTINCUMBENT"] = {"net_sol": 9.0}
    store.slow["SLOWINCUMBENT"] = {"net_sol": 3.0}
    m1 = cohort.ensure_marker(cfg, store)
    assert m1["incumbents"] == ["FASTINCUMBENT", "SLOWINCUMBENT"]
    assert m1["deployed_at"] > 0
    # a later startup with a grown roster NEVER rewrites the marker
    store.wallets["NEWCOMER"] = {"net_sol": 99.0}
    m2 = cohort.ensure_marker(cfg, store)
    assert m2 == m1
    with open(os.path.join(cfg.data_dir, cohort.MARKER_FILE)) as fh:
        assert json.load(fh)["incumbents"] == m1["incumbents"]


def test_disarmed_no_marker_no_stamp_no_cohort(cfg):
    store = _store(cfg, stamp=False)
    store.wallets["W"] = {"net_sol": 1.0}
    assert cohort.enabled(cfg) is False
    assert cohort.ensure_marker(cfg, store) is None
    assert not os.path.exists(os.path.join(cfg.data_dir,
                                           cohort.MARKER_FILE))
    assert cohort.cohort_for(cfg, "W", store) is None
    # and Store.add writes byte-identical rows (no stamp keys)
    store.add(_grade("WALLETNEW"), max_wallets=8, via="winner")
    assert "seated_at" not in store.wallets["WALLETNEW"]
    assert "seat_origin" not in store.wallets["WALLETNEW"]


# ---------------------------------------------- the assignment matrix


@pytest.fixture()
def deployed(cfg):
    """Armed config + marker with one fast and one slow incumbent."""
    _arm(cfg)
    store = _store(cfg)
    store.wallets["FASTINCUMBENT"] = {"net_sol": 9.0}
    store.slow["SLOWINCUMBENT"] = {"net_sol": 3.0}
    cohort.ensure_marker(cfg, store)
    return cfg, store


def test_incumbents_read_incumbent_even_after_demotion(deployed):
    cfg, store = deployed
    assert cohort.cohort_for(cfg, "FASTINCUMBENT", store) == "incumbent"
    assert cohort.cohort_for(cfg, "SLOWINCUMBENT", store) == "incumbent"
    # demoted later: the snapshot still answers (closes after demotion)
    del store.wallets["FASTINCUMBENT"]
    assert cohort.cohort_for(cfg, "FASTINCUMBENT", store) == "incumbent"


def test_miner_find_is_plan(deployed):
    cfg, store = deployed
    store.record(_grade("MINERFINDWALLET"), True, "miner")
    store.add(_grade("MINERFINDWALLET"), max_wallets=8, via="miner")
    assert store.wallets["MINERFINDWALLET"]["seat_origin"] == "miner"
    assert cohort.cohort_for(cfg, "MINERFINDWALLET", store) == "plan"


def test_bench_comeback_is_plan(deployed, tmp_path):
    cfg, store = deployed
    store._bench = bench.Bench(cfg.data_dir)
    store._bench.add("BENCHCOMEBACKW", "roster", now=NOW)
    store.add(_grade("BENCHCOMEBACKW"), max_wallets=8, via="winner")
    assert store.wallets["BENCHCOMEBACKW"]["seat_origin"] == "bench"
    assert cohort.cohort_for(cfg, "BENCHCOMEBACKW", store) == "plan"


def test_bench_regrade_via_is_plan_even_after_the_pop(deployed):
    # the bench sweep records via="bench" and pops the row BEFORE the
    # adoption sweep seats it — the via channel must still carry the claim
    cfg, store = deployed
    store.record(_grade("BENCHVIAWALLETX"), True, "bench")
    store.add(_grade("BENCHVIAWALLETX"), max_wallets=8, via="bench")
    assert store.wallets["BENCHVIAWALLETX"]["seat_origin"] == "bench"
    assert cohort.cohort_for(cfg, "BENCHVIAWALLETX", store) == "plan"


def test_near_misser_who_later_passes_is_plan(deployed):
    cfg, store = deployed
    w = "NEARMISSCOMERXX"
    store.record(_grade(w, net=0.1), False, "winner", near=True)
    store.record(_grade(w), True, "winner")          # the passing grade
    assert store.graded[w]["was_near"] is True       # sticky breadcrumb
    store.add(_grade(w), max_wallets=8, via="winner")
    assert store.wallets[w]["seat_origin"] == "near"
    assert cohort.cohort_for(cfg, w, store) == "plan"


def test_sensor_seat_upgraded_to_roster_is_plan(deployed):
    cfg, store = deployed
    w = "SENSORUPGRADEDW"
    store.add_sensor(_grade(w), max_sensors=8, via="winner")
    store.add(_grade(w), max_wallets=8, via="winner")
    assert store.wallets[w]["seat_origin"] == "near"
    assert cohort.cohort_for(cfg, w, store) == "plan"


def test_post_deploy_legacy_pipes_are_other(deployed):
    cfg, store = deployed
    for w, via in (("DUNEIMPORTWALLET", "dune-20260815"),
                   ("HUNTDISCOVERYWLT", "winner"),
                   ("EARWALLETTGXXXX", "tg-ear")):
        store.record(_grade(w), True, via)
        store.add(_grade(w), max_wallets=8, via=via)
        assert store.wallets[w]["seat_origin"] == "other", w
        assert cohort.cohort_for(cfg, w, store) == "other", w


def test_unknown_post_deploy_wallet_is_other_never_a_crash(deployed):
    cfg, store = deployed
    assert cohort.cohort_for(cfg, "TOTALSTRANGERWL", store) == "other"
    assert cohort.cohort_for(cfg, "", store) is None


def test_reseating_keeps_the_original_stamp(deployed):
    cfg, store = deployed
    w = "MINERFINDWALLET"
    store.record(_grade(w), True, "miner")
    store.add(_grade(w), max_wallets=8, via="miner")
    first = dict(store.wallets[w])
    # a later re-adoption through a different channel refreshes stats,
    # never provenance
    store.add(_grade(w, net=50.0), max_wallets=8, via="winner")
    assert store.wallets[w]["seated_at"] == first["seated_at"]
    assert store.wallets[w]["seat_origin"] == "miner"


def test_slow_lane_seats_are_stamped_too(deployed):
    from memehound import scout as scout_mod
    cfg, store = deployed
    w = "SLOWMINERFINDWW"
    store.graded[w] = {"passed": False, "via": "miner", "first_via": "miner",
                       "net_sol": 5.0, "closed_trades": 6, "wins": 5,
                       "median_hold_min": 400.0, "bags_held": 0, "at": NOW}
    scout_mod.adopt_slow_passers(store, cfg.scout)
    assert store.slow[w]["seat_origin"] == "miner"
    assert cohort.cohort_for(cfg, w, store) == "plan"


def test_demoted_plan_wallet_still_reads_plan_from_the_graded_row(deployed):
    # roster row gone (demotion mid-position): the graded row's via
    # fallback must still answer plan for a miner find
    cfg, store = deployed
    w = "MINERFINDWALLET"
    store.record(_grade(w), True, "miner")
    assert w not in store.wallets
    assert cohort.cohort_for(cfg, w, store) == "plan"


# ------------------------------------------------------ trader stamping


def test_position_cohort_round_trips_and_defaults_empty():
    p = Position(mint="M", symbol="S", entry_price=1.0, qty=1.0,
                 sol_in=0.1, usd_in=10.0, opened=NOW, reason="copy:X",
                 cohort="plan")
    assert Position.from_dict(p.as_dict()).cohort == "plan"
    old = {k: v for k, v in p.as_dict().items() if k != "cohort"}
    assert Position.from_dict(old).cohort == ""      # pre-C5 state loads


def test_trader_cohort_stamp_is_failsafe():
    from memehound.trader import Trader
    stamp = Trader._cohort_stamp
    t = type("T", (), {"cohort_lookup": None})()
    assert stamp(t, "LEADER") == ""                  # unwired = no stamp
    t.cohort_lookup = lambda w: "plan"
    assert stamp(t, "LEADER") == "plan"
    assert stamp(t, "") == ""                        # no leader = no stamp
    t.cohort_lookup = lambda w: None
    assert stamp(t, "LEADER") == ""
    def boom(w):
        raise RuntimeError("marker unreadable")
    t.cohort_lookup = boom
    assert stamp(t, "LEADER") == ""                  # never blocks a fill


# ------------------------------------------------------------- the brief


def _ledger(tmp_path, rows):
    with open(tmp_path / "ledger.jsonl", "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def _bcfg(tmp_path):
    from memehound import config as config_mod
    c = config_mod.load(str(tmp_path / "no-such-config.yaml"))
    c.as_dict()["data_dir"] = str(tmp_path)
    return c


def test_cohort_line_renders_the_two_columns(tmp_path):
    _ledger(tmp_path, [
        {"kind": "close", "cohort": "plan", "pnl_usd": 3.0,
         "booked_full": True},
        {"kind": "close", "cohort": "plan", "pnl_usd": -1.0,
         "fraction": 0.5},                     # partial: pnl sums, no copy
        {"kind": "close", "cohort": "plan", "pnl_usd": 4.0,
         "booked_full": True},
        {"kind": "close", "cohort": "incumbent", "pnl_usd": -2.0,
         "fraction": 1.0},                     # legacy full-close fallback
        {"kind": "close", "cohort": "other", "pnl_usd": 9.0,
         "booked_full": True},
        {"kind": "close", "pnl_usd": 99.0, "fraction": 1.0},  # unstamped
    ])
    line = brief.cohort_line(_bcfg(tmp_path))
    assert line == ("**Cohorts**: plan $+3.00/copy (2 copies) vs "
                    "incumbent $-2.00/copy (1 copies) · other 1")


def test_cohort_line_dark_without_stamped_closes(tmp_path):
    cfg = _bcfg(tmp_path)
    assert brief.cohort_line(cfg) is None            # no ledger at all
    _ledger(tmp_path, [{"kind": "close", "pnl_usd": 5.0, "fraction": 1.0},
                       {"kind": "open", "mint": "M"}])
    assert brief.cohort_line(cfg) is None            # closes, none stamped
    assert "**Cohorts**" not in brief.render_brief(cfg)


def test_render_brief_places_the_cohort_line(tmp_path):
    _ledger(tmp_path, [{"kind": "close", "cohort": "incumbent",
                        "pnl_usd": 5.0, "booked_full": True}])
    text = brief.render_brief(_bcfg(tmp_path))
    assert "**Cohorts**: plan $+0.00/copy (0 copies) vs " \
           "incumbent $+5.00/copy (1 copies)" in text
