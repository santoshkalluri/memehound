"""2026-07-15 early-entry profile: recruit for EARLINESS, not headcount.

A wallet's typical entry mcap, from cached buys; the cheapest buyers (the
ones who catch $8k→$380k moves) get a mild roster-ranking preference.
Unknown profile ranks neutrally — never penalized."""
import time

from memehound.models import WalletEvent, WalletGrade
from memehound.scout import (Store, early_entry_mcap, earliness_mult,
                             label_for)


def buy(mint, price, ts):
    # price = sol per token; token_amount chosen so sol_amount = price*tok
    return WalletEvent(wallet="W", side="BUY", mint=mint, token_amount=1000.0,
                       sol_amount=price * 1000.0, sig=f"{mint}{ts}", ts=ts)


def test_median_entry_mcap_over_resolvable_mints():
    now = time.time()
    # three buys: price → mcap = price*1e9*160
    events = [buy("a", 1e-7, now), buy("b", 2e-7, now + 1),
              buy("c", 3e-7, now + 2)]
    mc = early_entry_mcap(events, None)
    # median price 2e-7 → 2e-7 * 1e9 * 160 = 32000
    assert mc == 32000.0


def test_live_solp_changes_the_conversion_not_the_mints():
    """A1 grader overhaul (2026-08-11): the conversion rate goes live; the
    resolvable-mint logic and the fixed dollar buckets do not move."""
    now = time.time()
    events = [buy("a", 1e-7, now), buy("b", 2e-7, now + 1),
              buy("c", 3e-7, now + 2)]
    # live $74: median 2e-7 * 1e9 * 74 = 14800 — same mints, real dollars
    assert early_entry_mcap(events, None, solp=74.0) == 14800.0
    # the buckets are unchanged absolute thresholds: at the live price this
    # wallet is a sub-$50k early bird; at the stale $160 it read mid-bucket
    assert earliness_mult(14800.0) == 1.5
    assert earliness_mult(32000.0) == 1.5


def test_missing_live_price_falls_back_to_legacy_constant():
    """Flag off (None) and cold-start (0.0) both keep the $160 legacy math —
    code default = today's behavior exactly."""
    now = time.time()
    events = [buy("a", 1e-7, now), buy("b", 2e-7, now + 1),
              buy("c", 3e-7, now + 2)]
    assert early_entry_mcap(events, None, solp=None) == 32000.0
    assert early_entry_mcap(events, None, solp=0.0) == 32000.0


def test_grade_live_sol_price_defaults_off(cfg):
    assert cfg.scout.grade_live_sol_price is False


def test_fewer_than_three_mints_is_unknown_not_zero():
    now = time.time()
    events = [buy("a", 1e-7, now), buy("b", 2e-7, now + 1)]
    assert early_entry_mcap(events, None) is None


def test_first_buy_per_mint_only():
    now = time.time()
    events = [buy("a", 1e-7, now), buy("a", 9e-7, now + 5),   # 2nd ignored
              buy("b", 1e-7, now), buy("c", 1e-7, now)]
    # all firsts at 1e-7 → 16000
    assert early_entry_mcap(events, None) == 16000.0


def test_earliness_mult_tiers():
    assert earliness_mult(None) == 1.0        # unknown neutral
    assert earliness_mult(40_000) == 1.5      # very cheap
    assert earliness_mult(120_000) == 1.25    # cheap
    assert earliness_mult(2_000_000) == 1.0   # late


def test_bonus_flips_a_close_pair(cfg):
    store = Store(cfg.data_dir)
    store._early_bonus = True
    # A: more net but enters late; B: less net but enters cheap
    a = {"net_sol": 10.0, "entry_mcap_med": 3_000_000}
    b = {"net_sol": 9.0, "entry_mcap_med": 40_000}
    # raw net ranks A above B; earliness bonus flips it (9*1.5=13.5 > 10)
    assert store._rank(b) > store._rank(a)
    store._early_bonus = False
    assert store._rank(a) > store._rank(b)     # flag off → raw net wins


def test_label_renders_median_entry():
    g = WalletGrade(wallet="W", closed_trades=5, wins=4, net_sol=6.0,
                    entry_mcap_med=80_000)
    assert "med-entry $80k" in label_for(g, "import")
    g2 = WalletGrade(wallet="W", closed_trades=5, wins=4, net_sol=6.0,
                     entry_mcap_med=None)
    assert "med-entry" not in label_for(g2, "import")     # unknown omitted


def test_ranking_keeps_the_earlier_of_two_at_cap(cfg):
    store = Store(cfg.data_dir)
    store._early_bonus = True
    late = WalletGrade(wallet="LATE", closed_trades=5, wins=4, net_sol=10.0,
                       entry_mcap_med=5_000_000)
    early = WalletGrade(wallet="EARLY", closed_trades=5, wins=4, net_sol=8.0,
                        entry_mcap_med=30_000)
    store.add(late, max_wallets=2)
    store.add(early, max_wallets=2)
    # a third, mediocre late wallet is evicted, not the cheap earner
    filler = WalletGrade(wallet="FILL", closed_trades=5, wins=4, net_sol=9.0,
                         entry_mcap_med=9_000_000)
    store.add(filler, max_wallets=2)
    assert "EARLY" in store.wallets       # 8*1.5=12 beats 10 and 9


# ---- B3 (2026-08-11 overhaul): re-grades must not wipe the stored profile


def _scfg(preserve: bool):
    class S:
        min_closed_trades = 4
        min_win_rate = 0.55
        min_net_sol = 0.5
        demote_strikes = 2
        preserve_entry_mcap = preserve
    return S()


def _regrade(net=6.0):
    # a re-grade path's WalletGrade: real stats, NO computed entry profile
    return WalletGrade(wallet="W", closed_trades=6, wins=5, net_sol=net)


def test_revalidation_preserves_entry_mcap_when_armed():
    from memehound.scout import apply_revalidation
    row = {"net_sol": 4.0, "entry_mcap_med": 42_000, "via": "winner"}
    action = apply_revalidation(row, _regrade(), _scfg(True))
    assert action == "kept"
    assert row["entry_mcap_med"] == 42_000       # preserved, not wiped
    assert row["net_sol"] == 6.0                 # stats still refreshed


def test_revalidation_wipe_is_the_legacy_default():
    from memehound.scout import apply_revalidation
    row = {"net_sol": 4.0, "entry_mcap_med": 42_000, "via": "winner"}
    apply_revalidation(row, _regrade(), _scfg(False))
    assert row["entry_mcap_med"] is None         # flag off = today's wipe


def test_revalidation_fresh_value_still_replaces():
    from memehound.scout import apply_revalidation
    row = {"net_sol": 4.0, "entry_mcap_med": 42_000, "via": "winner"}
    g = _regrade()
    g.entry_mcap_med = 90_000.0                  # a re-grade that DID compute
    apply_revalidation(row, g, _scfg(True))
    assert row["entry_mcap_med"] == 90_000.0     # real value wins


def test_record_merges_entry_mcap_for_compute_nothing_regrade(cfg):
    store = Store(cfg.data_dir)
    g0 = WalletGrade(wallet="W", closed_trades=6, wins=5, net_sol=6.0,
                     entry_mcap_med=42_000.0)
    store.record(g0, True, "winner")
    store._keep_entry_mcap = True                # armed by cfg-holding caller
    store.record(_regrade(), False, "bench")
    assert store.graded["W"]["entry_mcap_med"] == 42_000.0
    store._keep_entry_mcap = False               # legacy: wiped
    store.record(_regrade(), False, "bench")
    assert store.graded["W"]["entry_mcap_med"] is None


def test_preserve_entry_mcap_defaults_off(cfg):
    assert cfg.scout.preserve_entry_mcap is False
