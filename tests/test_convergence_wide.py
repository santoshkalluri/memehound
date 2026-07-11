"""Wide-window convergence experiment: measurement only, no entry change."""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_tok(mint="WIDE"):
    return Token(mint=mint, symbol="T", price_usd=1.0, liquidity_usd=50_000,
                 vol_m5=10_000, score=80.0, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def buy(wallet, ts, mint="WIDE"):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=0.0, sol_amount=1.0, sig="sig", ts=ts)


def make_trader(cfg):
    async def resolve(_mint):
        return make_tok()
    # entries sized below the 0.01 SOL floor: bookkeeping runs, nothing opens,
    # so the second event isn't short-circuited by already-held
    cfg.as_dict()["copy"]["base_sol"] = 0.001
    return Trader(cfg, cfg.data_dir, resolve_token=resolve)


def test_wide_but_not_normal_window_marks_convergence_wide(cfg):
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("A", now - 35 * 60), 80.0))   # outside 30m…
    run(t.on_wallet_event(buy("B", now), 80.0))             # …inside 45m

    kinds = {m["kind"] for m in t.shadow.marks}
    assert "convergence-wide" in kinds
    assert "convergence" not in kinds          # normal window really was empty
    assert not t.positions                     # measurement only


def test_normal_window_convergence_takes_priority(cfg):
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("A", now - 60), 80.0))
    run(t.on_wallet_event(buy("B", now), 80.0))

    kinds = {m["kind"] for m in t.shadow.marks}
    assert "convergence" in kinds
    assert "convergence-wide" not in kinds


def test_wide_window_width_comes_from_config(cfg):
    cfg.as_dict()["copy"]["convergence_window_wide_min"] = 33
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("A", now - 35 * 60), 80.0))   # outside 33m too
    run(t.on_wallet_event(buy("B", now), 80.0))

    assert "convergence-wide" not in {m["kind"] for m in t.shadow.marks}


def test_refresh_gc_prunes_the_wide_window(cfg):
    t = make_trader(cfg)
    now = time.time()
    t.recent_buys_wide["WIDE"] = {"A": now - 46 * 60, "B": now - 60}
    t.recent_buys_wide["OLD"] = {"C": now - 46 * 60}

    run(t.refresh({}, {}, 80.0))

    assert set(t.recent_buys_wide["WIDE"]) == {"B"}
    assert "OLD" not in t.recent_buys_wide
