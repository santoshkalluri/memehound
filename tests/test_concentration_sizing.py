"""Concentration sizing: bigger stake on the winning lanes (convergence 3x,
S-tier diamond-led copies 1.5x), experiments unchanged, budget guard intact."""
import asyncio

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok(mint="MINT1", score=80.0, vol=10_000):
    return Token(mint=mint, symbol="T", price_usd=1.0, liquidity_usd=50_000,
                 vol_m5=vol, score=score, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


S_DIAMOND = {"wallet": "W", "net_sol": 50.0, "win_rate": 0.8,
             "hands": "diamond"}
A_PAPER = {"wallet": "W", "net_sol": 5.0, "win_rate": 0.62, "hands": "paper"}
B_MID = {"wallet": "W", "net_sol": 1.0, "win_rate": 0.55, "hands": "mid"}


def _wide_room(t):
    # lift the per-trade + vol caps so a multiplier is visible, not clipped
    t.cfg.copy._d["max_sol_per_trade"] = 100.0
    t.cfg.copy._d["max_pct_of_m5_vol"] = 100_000.0
    t.cfg.copy._d["paper_daily_sol_budget"] = 100.0


def test_convergence_multiplier(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.copy._d["convergence_size_mult"] = 3.0
    assert t.lane_size_mult(True) == 3.0


def test_stier_diamond_copy_multiplier(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.copy._d["stier_diamond_size_mult"] = 1.5
    t._leader_row = lambda w: S_DIAMOND
    assert t.lane_size_mult(False, "W") == 1.5


def test_paper_and_mid_leaders_stay_1x(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.copy._d["stier_diamond_size_mult"] = 1.5
    t._leader_row = lambda w: A_PAPER
    assert t.lane_size_mult(False, "W") == 1.0
    t._leader_row = lambda w: B_MID
    assert t.lane_size_mult(False, "W") == 1.0


def test_unknown_leader_and_no_lookup_stay_1x(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.copy._d["stier_diamond_size_mult"] = 1.5
    assert t.lane_size_mult(False, "W") == 1.0        # _leader_row None
    t._leader_row = lambda w: None                    # rotated-off wallet
    assert t.lane_size_mult(False, "W") == 1.0


def test_defaults_are_no_op(cfg):
    t = Trader(cfg, cfg.data_dir)
    t._leader_row = lambda w: S_DIAMOND
    assert t.lane_size_mult(True) == 1.0
    assert t.lane_size_mult(False, "W") == 1.0


def test_size_sol_convergence_is_3x_base(cfg):
    t = Trader(cfg, cfg.data_dir)
    _wide_room(t)
    base = t._size_sol(tok(), False, 1.0)
    t.cfg.copy._d["convergence_size_mult"] = 3.0
    boosted = t._size_sol(tok(), True, 1.0)
    # convergence already carries convergence_boost (1.5); the 3x rides on top
    assert abs(boosted - base * t.cfg.copy.convergence_boost * 3.0) < 1e-6


def test_experiment_lane_size_unchanged(cfg):
    t = Trader(cfg, cfg.data_dir)
    _wide_room(t)
    t.cfg.copy._d["convergence_size_mult"] = 3.0
    t.cfg.copy._d["stier_diamond_size_mult"] = 1.5
    # whale-fomo/fresh-green call _size_sol with convergence=False, no leader
    assert t._size_sol(tok(), False, 1.0) == t.cfg.copy.base_sol * (0.5 + 0.8)


def test_budget_guard_clips_multiplied_entry(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.copy._d["convergence_size_mult"] = 3.0
    t.cfg.copy._d["max_pct_of_m5_vol"] = 100_000.0
    t.cfg.copy._d["paper_daily_sol_budget"] = 0.05   # tiny room
    sol = t._size_sol(tok(), True, 1.0)
    assert sol <= 0.05 + 1e-9                          # never exceeds budget


def test_size_mult_stamped_on_position(cfg):
    t = Trader(cfg, cfg.data_dir)
    _wide_room(t)
    t.cfg.copy._d["convergence_size_mult"] = 3.0
    run(t.open(tok(), 0.1, "convergence", "", 80.0))
    assert t.positions["MINT1"].size_mult == 3.0


def test_size_mult_stamped_stier_diamond_copy(cfg):
    t = Trader(cfg, cfg.data_dir)
    _wide_room(t)
    t.cfg.copy._d["stier_diamond_size_mult"] = 1.5
    t._leader_row = lambda w: S_DIAMOND
    run(t.open(tok(), 0.1, "copy:W", "W", 80.0))
    assert t.positions["MINT1"].size_mult == 1.5


def test_position_size_mult_survives_restart(cfg):
    t = Trader(cfg, cfg.data_dir)
    _wide_room(t)
    t.cfg.copy._d["convergence_size_mult"] = 3.0
    run(t.open(tok(), 0.1, "convergence", "", 80.0))
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    t2._load()
    assert t2.positions["MINT1"].size_mult == 3.0
