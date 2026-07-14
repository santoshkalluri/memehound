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
