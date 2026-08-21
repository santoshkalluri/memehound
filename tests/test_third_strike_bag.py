"""Third-strike bag (owner-approved 2026-08-04 at 30%): a mint the bot
opens 4+ times inside a week keeps a trailed bag on every normal full
exit, ANY pool size — the repeat-visit runner tell (CATE 20 opens netted
$4.50 on a 2,468x; YOTS 13 opens netted $24 on a 14.8x still near highs).
Stop-loss and rug-class exits keep nothing."""
import asyncio
import time

from memehound.models import Token
from memehound.trader import STRIKE_WINDOW_S, Trader

MINT = "STRIKEMINT111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def big_tok(mint=MINT, liq=80_000):
    # big pool on purpose: the micro-bag trigger (liq < 25k) must stay
    # silent so these tests exercise the third-strike trigger alone
    return Token(mint=mint, symbol="STRKY", price_usd=1.0,
                 liquidity_usd=liq, vol_m5=5_000, score=80, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def arm(cfg, min_opens=4, frac=0.30, max_bags=25, micro_liq=25_000):
    cfg._d["exits"]["third_strike_min_opens"] = min_opens
    cfg._d["exits"]["third_strike_bag_frac"] = frac
    cfg._d["exits"]["third_strike_max_bags"] = max_bags
    cfg._d["exits"]["micro_bag_liq_max"] = micro_liq
    return cfg


def cycle(t, mint=MINT, why="trailing-stop", liq=80_000, px=2.0):
    run(t.open(big_tok(mint=mint, liq=liq), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(mint, px, why, 80.0))


def test_fourth_open_flags_and_keeps_30pct(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    for _ in range(3):
        cycle(t)
        assert MINT not in t.micro_bags      # opens 1-3: exits sell 100%
        assert not t.third_strike_flagged(MINT) or len(
            t.strike_opens[MINT]) >= 4
    run(t.open(big_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))   # open #4
    assert t.third_strike_flagged(MINT)
    qty0 = t.positions[MINT].qty
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    bag = t.micro_bags[MINT]
    assert bag["kind"] == "third-strike"
    assert abs(bag["qty"] - qty0 * 0.30) < 1e-9
    # sold only 70% of the stack
    closed = t.closed[-1]
    entry = closed.entry_price
    full = (2.0 * (1 - t.cfg.copy.sim_haircut_pct / 100) - entry) * qty0
    assert abs(closed.realized_usd - full * 0.70) < 0.01


def test_rolling_window_forgets_old_opens(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    old = time.time() - STRIKE_WINDOW_S - 60
    t.strike_opens[MINT] = [old, old + 1, old + 2]     # ancient opens
    run(t.open(big_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))  # only fresh one
    assert not t.third_strike_flagged(MINT)            # 1 fresh < 4
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    assert MINT not in t.micro_bags


def test_counter_survives_restart(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    for _ in range(3):
        cycle(t)
    t.save()
    t2 = Trader(arm(cfg), cfg.data_dir)
    assert len(t2.strike_opens[MINT]) == 3             # restart kept the tell
    run(t2.open(big_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t2.close(MINT, 2.0, "max-hold", 80.0))
    assert t2.micro_bags[MINT]["kind"] == "third-strike"


def test_rug_class_and_stop_loss_keep_nothing(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    m1, m2 = "R1" + MINT[2:], "R2" + MINT[2:]
    for m in (m1, m2):
        for _ in range(3):
            cycle(t, mint=m)
    # 4th open then a rug-class exit: no bag
    run(t.open(big_tok(mint=m1), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(m1, 0.5, "dev-sold", 80.0, force=True))
    assert m1 not in t.micro_bags
    # 4th open then stop-loss: no bag (a stopped print is not a runner tell)
    run(t.open(big_tok(mint=m2), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(m2, 0.5, "stop-loss", 80.0))
    assert m2 not in t.micro_bags


def test_both_triggers_dedupe_larger_frac_wins(cfg):
    # small pool (micro trigger armed) AND 4th open (strike armed) at the
    # SAME close: one bag only, 30% > 12%, filed third-strike. Earlier
    # cycles use a big pool so no micro bag pre-exists (an existing bag is
    # left untouched on re-entry, per the one-bag-per-mint rule).
    t = Trader(arm(cfg), cfg.data_dir)
    for _ in range(3):
        cycle(t)
    run(t.open(big_tok(liq=12_000), 0.1, "copy:LEAD", "LEAD", 80.0))
    qty0 = t.positions[MINT].qty
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    bag = t.micro_bags[MINT]
    assert bag["kind"] == "third-strike"
    assert abs(bag["qty"] - qty0 * 0.30) < 1e-9


def test_cap_evicts_lowest_marked_bag(cfg):
    t = Trader(arm(cfg, max_bags=2), cfg.data_dir)
    mints = [f"C{i}" + MINT[2:] for i in range(3)]
    for m in mints:
        for _ in range(3):
            cycle(t, mint=m)
    # bag 3 mints; caps at 2 — the lowest-marked existing bag books out
    for m in mints:
        run(t.open(big_tok(mint=m), 0.1, "copy:LEAD", "LEAD", 80.0))
        run(t.close(m, 2.0, "trailing-stop", 80.0))
    strikes = [m for m, b in t.micro_bags.items()
               if b.get("kind") == "third-strike"]
    assert len(strikes) == 2
    assert mints[0] not in t.micro_bags        # equal marks: oldest evicted
    rows = [r for r in t.recent_close_rows()
            if r.get("reason") == "micro-bag-evicted"]
    assert rows and rows[-1]["mint"] == mints[0]


def test_knobs_off_is_legacy(cfg):
    t = Trader(arm(cfg, min_opens=0, frac=0.0), cfg.data_dir)
    for _ in range(5):
        cycle(t)
    assert MINT not in t.micro_bags            # feature dark: 100% exits
    assert not t.third_strike_flagged(MINT)


def test_micro_bag_still_12pct_below_four_opens(cfg):
    # regression: the micro-cap lane is untouched — a small-pool coin on
    # its FIRST open still keeps exactly the legacy 12%
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(big_tok(liq=12_000), 0.1, "copy:LEAD", "LEAD", 80.0))
    qty0 = t.positions[MINT].qty
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    bag = t.micro_bags[MINT]
    assert bag.get("kind") == "micro"
    assert abs(bag["qty"] - qty0 * 0.12) < 1e-9


def test_realized_split_accumulates(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    for _ in range(3):
        cycle(t)
    run(t.open(big_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    run(t._sweep_micro_bags({MINT: 5.0}, 80.0))
    run(t._sweep_micro_bags({MINT: 2.9}, 80.0))  # 42% off peak: banks
    assert t.bag_realized_third_strike > 0
    assert abs(t.bag_realized_third_strike - t.bag_realized_total) < 1e-9
    t.save()
    t2 = Trader(arm(cfg), cfg.data_dir)        # split survives restart
    assert abs(t2.bag_realized_third_strike
               - t.bag_realized_third_strike) < 1e-9
