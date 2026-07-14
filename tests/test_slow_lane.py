"""Slow lane: moonbag grading evidence, candidacy, roster, day-scale exits."""
import time

from memehound import scout
from memehound.models import WalletEvent


def ev(side, mint, qty, sol, ts, wallet="W"):
    return WalletEvent(wallet=wallet, side=side, mint=mint, token_amount=qty,
                       sol_amount=sol, sig="s", ts=ts)


# ---------------------------------------------------------------- bag metric

def test_bag_counted_for_kept_position():
    """Buy 3 days ago, sell only half: the kept half is a bag."""
    t0 = time.time() - 3 * 86400
    events = [ev("BUY", "A", 1000, 1.0, t0),
              ev("SELL", "A", 500, 0.8, t0 + 600)]
    g = scout.grade(events, "W")
    assert g.bags_held == 1
    assert 71 < g.oldest_bag_h < 73          # ~72h old


def test_full_exit_is_not_a_bag():
    t0 = time.time() - 3 * 86400
    events = [ev("BUY", "A", 1000, 1.0, t0),
              ev("SELL", "A", 1000, 2.0, t0 + 600)]
    g = scout.grade(events, "W")
    assert g.bags_held == 0 and g.oldest_bag_h == 0.0


def test_fresh_keep_is_not_a_bag_yet():
    """Kept quantity younger than BAG_MIN_AGE_H doesn't count."""
    t0 = time.time() - 1800                   # 30 minutes ago
    g = scout.grade([ev("BUY", "A", 1000, 1.0, t0)], "W")
    assert g.bags_held == 0


def test_dust_keep_is_not_a_bag():
    t0 = time.time() - 3 * 86400
    g = scout.grade([ev("BUY", "A", 1000, 0.01, t0)], "W")   # cost < 0.05 SOL
    assert g.bags_held == 0


def test_lowercase_side_rows_still_grade():
    """Cached rows have shown up with lowercase sides; a case mismatch
    silently zeroes every metric (the 2026-07-14 measurement bug)."""
    t0 = time.time() - 3 * 86400
    events = [ev("buy", "A", 1000, 1.0, t0),
              ev("sell", "A", 500, 0.8, t0 + 600)]
    g = scout.grade(events, "W")
    assert g.bags_held == 1
    assert g.net_sol != 0.0


# ------------------------------------------------------------- slow candidacy

def _row(net=5.0, closed=6, wins=4, hold_min=300.0, bags=0, via="position"):
    return {"net_sol": net, "closed_trades": closed, "wins": wins,
            "median_hold_min": hold_min, "bags_held": bags, "via": via}


def test_slow_candidate_by_patient_holds(cfg):
    assert scout.slow_candidate(_row(hold_min=300), cfg.scout)


def test_slow_candidate_by_bags(cfg):
    assert scout.slow_candidate(_row(hold_min=1.0, bags=3), cfg.scout)


def test_fast_scalper_is_not_slow(cfg):
    assert not scout.slow_candidate(_row(hold_min=1.0, bags=0), cfg.scout)


def test_slow_candidate_needs_profit_bar(cfg):
    assert not scout.slow_candidate(_row(net=0.1, hold_min=300), cfg.scout)


def test_adopt_slow_respects_fast_roster_and_cap(cfg, tmp_path):
    store = scout.Store(str(tmp_path))
    scfg = cfg.scout
    # wallet already on the fast roster never joins the slow roster
    store.wallets["Wfast"] = {"net_sol": 20.0}
    store.graded["Wfast"] = _row(net=20.0)
    # fill past the cap: only the best slow_max_wallets survive
    for i in range(scfg.slow_max_wallets + 3):
        store.graded[f"W{i}"] = _row(net=float(i + 1))
    adopted = scout.adopt_slow_passers(store, scfg)
    assert "Wfast" not in store.slow
    assert len(store.slow) == scfg.slow_max_wallets
    kept_nets = sorted(float(r["net_sol"]) for r in store.slow.values())
    assert kept_nets[0] >= 4.0                    # weakest were cap-dropped
    # second run: below-floor candidates skip (no adopt/evict churn)
    store.graded["Wlow"] = _row(net=0.6)
    assert scout.adopt_slow_passers(store, scfg) == 0


def test_promotion_to_fast_roster_leaves_slow(cfg, tmp_path):
    store = scout.Store(str(tmp_path))
    store.graded["W1"] = _row(net=5.0)
    scout.adopt_slow_passers(store, cfg.scout)
    assert "W1" in store.slow
    store.wallets["W1"] = {"net_sol": 5.0}
    store.save()
    assert "W1" not in store.slow
