"""Lane-aware per-trade ceilings: the global 0.25 SOL cap was clipping the
concentration boost, so convergence and S-diamond copies get their own higher
ceiling while every other lane keeps the global cap. Daily budget still binds.
"""
from memehound.models import Token
from memehound.trader import Trader


def make_tok():
    t = Token(mint="C", symbol="T", price_usd=1.0, liquidity_usd=50_000,
              vol_m5=10_000_000, score=80.0, safety=80, momentum=70,
              verdict="🟢", roundtrip_pct=98.0, decimals=6,
              mint_renounced=True, freeze_renounced=True)
    return t


def _trader(cfg, **copy):
    cfg.as_dict()["copy"].update(copy)

    async def resolve(_m):
        return make_tok()
    return Trader(cfg, cfg.data_dir, resolve_token=resolve)


def test_convergence_uses_its_higher_ceiling(cfg):
    t = _trader(cfg, base_sol=5.0, convergence_size_mult=3.0,
                max_sol_per_trade=0.25, max_sol_per_trade_convergence=0.75)
    assert t._size_sol(make_tok(), True, 1.0) == 0.75


def test_convergence_falls_back_to_global_when_unset(cfg):
    t = _trader(cfg, base_sol=5.0, convergence_size_mult=3.0,
                max_sol_per_trade=0.25, max_sol_per_trade_convergence=0.0)
    assert t._size_sol(make_tok(), True, 1.0) == 0.25


def test_stier_diamond_uses_its_ceiling(cfg):
    t = _trader(cfg, base_sol=5.0, max_sol_per_trade=0.25,
                max_sol_per_trade_stier=0.40)
    t.lane_size_mult = lambda conv, leader="": 1.5 if leader else 1.0
    assert t._size_sol(make_tok(), False, 1.0, leader="WHALE") == 0.40


def test_plain_lane_keeps_the_global_cap(cfg):
    t = _trader(cfg, base_sol=5.0, max_sol_per_trade=0.25,
                max_sol_per_trade_convergence=0.75)
    assert t._size_sol(make_tok(), False, 1.0) == 0.25   # no boost -> global


def test_ceiling_respects_the_daily_budget(cfg):
    t = _trader(cfg, base_sol=5.0, convergence_size_mult=3.0,
                max_sol_per_trade=0.25, max_sol_per_trade_convergence=0.75,
                paper_daily_sol_budget=0.30)
    # the 0.30 budget floor binds under the 0.75 lane ceiling
    assert t._size_sol(make_tok(), True, 1.0) == 0.30
