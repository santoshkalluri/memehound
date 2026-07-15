"""2026-07-14 fade-guard: momentum-fade age gate + per-mint churn breaker.

TripleT (J8PSdNP3…, 140 days old, $18M mcap): whale prints re-opened it 17
times in 4 days and momentum-fade cut each entry within minutes — -$1.50 by
paper cuts on a coin that never ran. Two guards close the loop:
  * the fade only applies to coins younger than momentum_fade_max_age_h;
  * fade_churn_max_losses losing fades on one mint inside 24h block NEW
    experiment-lane entries on that mint (proven-wallet lanes exempt).
"""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="TRIPLET", symbol="TripleT", age_min=5.0, **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=80.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - age_min * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def fade_shape(t: Trader, tok: Token):
    """Sell-heavy tape past the grace window: the fade's trigger shape."""
    tok.buys_m5, tok.sells_m5 = 2, 20
    pos = t.positions[tok.mint]
    pos.opened = time.time() - 10 * 60
    return pos


# ------------------------------------------------------------- age gate

def test_fade_skips_months_old_coins(cfg):
    t = Trader(cfg, cfg.data_dir)
    old = tok_(age_min=140 * 24 * 60)              # the TripleT profile
    run(t.open(old, 0.1, "whale-fomo", "", 80.0))
    pos = fade_shape(t, old)
    run(t._exit_ladder(old.mint, pos, old, pos.entry_price * 0.99,
                       80.0, time.time()))
    assert old.mint in t.positions                 # no fade on a grown-up


def test_fade_still_cuts_young_coins(cfg):
    t = Trader(cfg, cfg.data_dir)
    young = tok_(mint="YOUNG", age_min=30.0)
    run(t.open(young, 0.1, "whale-fomo", "", 80.0))
    pos = fade_shape(t, young)
    run(t._exit_ladder("YOUNG", pos, young, pos.entry_price * 0.99,
                       80.0, time.time()))
    assert "YOUNG" not in t.positions              # legacy behavior intact


def test_fade_age_uses_graduation_when_observed(cfg):
    t = Trader(cfg, cfg.data_dir)
    # born 3 days ago but graduated 10 minutes ago: graduation age wins,
    # the coin counts as young and the fade stays armed
    migrated = tok_(mint="GRAD", age_min=3 * 24 * 60)
    migrated.graduated_at = time.time() - 600
    assert t._fade_age_ok(migrated)


def test_unknown_age_keeps_the_fade_armed(cfg):
    t = Trader(cfg, cfg.data_dir)
    unknown = tok_(mint="NOAGE", pair_created_ms=0)
    assert unknown.trade_age_min is None           # no birth stamp at all
    assert t._fade_age_ok(unknown)                 # unknown = fade stays on


# ------------------------------------------------------- churn breaker

def churn(t: Trader, mint="TRIPLET", n=3):
    """n losing momentum-fade round-trips on one mint."""
    for _ in range(n):
        tok = tok_(mint=mint, age_min=30.0)
        assert run(t.open(tok, 0.1, "whale-fomo", "", 80.0))
        run(t.close(mint, t.positions[mint].entry_price * 0.9,
                    "momentum-fade", 80.0))
        t.recently_closed.pop(mint, None)   # isolate the breaker under test


def test_third_fade_loss_blocks_experiment_reentry(cfg):
    t = Trader(cfg, cfg.data_dir)
    churn(t, n=2)
    assert not t.fade_churn_blocked("TRIPLET")     # two losses: still open
    churn(t, n=1)
    assert t.fade_churn_blocked("TRIPLET")         # third loss: blocked
    assert not run(t.open(tok_(age_min=30.0), 0.1, "whale-fomo", "", 80.0))
    assert "TRIPLET" not in t.positions


def test_winning_fade_does_not_count(cfg):
    t = Trader(cfg, cfg.data_dir)
    for _ in range(3):
        tok = tok_(mint="WINNER", age_min=30.0)
        run(t.open(tok, 0.1, "whale-fomo", "", 80.0))
        run(t.close("WINNER", t.positions["WINNER"].entry_price * 3.0,
                    "momentum-fade", 80.0))
        t.recently_closed.pop("WINNER", None)
    assert not t.fade_churn_blocked("WINNER")


def test_proven_wallet_lanes_ignore_the_block(cfg):
    t = Trader(cfg, cfg.data_dir)
    churn(t, n=3)
    assert t.fade_churn_blocked("TRIPLET")
    assert run(t.open(tok_(age_min=30.0), 0.1, "copy:LEADER", "LEADER", 80.0))
    assert "TRIPLET" in t.positions


def test_block_survives_restart(cfg):
    t = Trader(cfg, cfg.data_dir)
    churn(t, n=3)
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    assert t2.fade_churn_blocked("TRIPLET")
    assert not run(t2.open(tok_(age_min=30.0), 0.1, "whale-fomo", "", 80.0))


def test_block_expires_with_the_window(cfg):
    t = Trader(cfg, cfg.data_dir)
    old = time.time() - 25 * 3600
    t.fade_losses["STALE"] = [old, old + 1, old + 2]
    assert not t.fade_churn_blocked("STALE")
