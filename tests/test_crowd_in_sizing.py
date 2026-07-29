"""Crowd-in sizing for the convergence lane (backtest 2026-07-28 on the 190
post-fix entries): half stake when the 30-min convergence window already
carries >= copy.crowd_in_sol_half tracked SOL (crowd already in, we're last
in line — that cell earned $0.35/pos vs lane avg $3.24), and a width-exactly-3
boost (copy.width3_boost; $5.54/pos best cell, 4+ measured WORSE so it never
scales wider). Both multipliers apply INSIDE _size_sol so every cap
(m5-volume, pool, lane per-trade ceiling, daily budget) still binds after
them, and both are stamped into the position evidence + an audit row so the
briefs can grade the change (size_mult precedent)."""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_tok(mint="CONV"):
    return Token(mint=mint, symbol="T", price_usd=1.0, liquidity_usd=50_000,
                 vol_m5=10_000, score=80.0, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def buy(wallet, ts=None, sol=1.0, mint="CONV"):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=0.0, sol_amount=sol, sig="s", ts=ts)


def make_trader(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    async def resolve(mint):
        return make_tok(mint=mint)

    return Trader(cfg, cfg.data_dir, resolve_token=resolve)


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append((stage, action, kw))


# baseline convergence stake under the default cfg fixture:
# base_sol 0.1 * (0.5 + score 80/100) * convergence_boost 1.5 = 0.195
BASE = 0.195


def _converge(t, sensors=1, sol=1.0):
    """N sensor buys then one roster buy => convergence width sensors+1."""
    now = time.time()
    for i in range(sensors):
        run(t.on_wallet_event(buy(f"S{i}", now - 60 + i, sol=sol), 80.0,
                              copy_allowed=False))
    run(t.on_wallet_event(buy("ROSTER", now, sol=sol), 80.0,
                          copy_allowed=True))


# ---- per-buy SOL rides in the window bookkeeping (no parallel structure) --

def test_windows_retain_per_buy_sol(cfg):
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("S1", now - 60, sol=7.5), 80.0,
                          copy_allowed=False))
    run(t.on_wallet_event(buy("R1", now, sol=2.5), 80.0, copy_allowed=True))
    ts, sol = t.sensor_buys["CONV"]["S1"]
    assert (abs(ts - (now - 60)) < 1e-6 and sol == 7.5)
    ts, sol = t.recent_buys["CONV"]["R1"]
    assert (abs(ts - now) < 1e-6 and sol == 2.5)


def test_stale_buys_prune_from_tuple_windows(cfg):
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("OLD", now - 31 * 60, sol=9.0), 80.0,
                          copy_allowed=True))
    run(t.on_wallet_event(buy("NEW", now, sol=1.0), 80.0, copy_allowed=True))
    assert "OLD" not in t.recent_buys["CONV"]      # outside the 30-min window


def test_refresh_gc_sweeps_tuple_windows(cfg):
    t = make_trader(cfg)
    now = time.time()
    t.recent_buys["GONE"] = {"A": (now - 31 * 60, 4.0)}
    t.recent_buys["LIVE"] = {"B": (now - 60, 4.0)}
    t.sensor_buys["GONE"] = {"C": (now - 31 * 60, 4.0)}
    run(t.refresh({}, {}, 80.0))
    assert "GONE" not in t.recent_buys and "LIVE" in t.recent_buys
    assert "GONE" not in t.sensor_buys


# ---- crowd-in half sizing ------------------------------------------------

def test_defaults_are_legacy_no_op(cfg):
    t = make_trader(cfg)                 # crowd_in_sol_half 0 = off
    _converge(t, sensors=1, sol=50.0)    # 100 SOL already piled in
    pos = t.positions["CONV"]
    assert abs(pos.sol_in - BASE) < 1e-9
    assert pos.evidence["crowd_in_mult"] == 1.0
    assert pos.evidence["width3_mult"] == 1.0


def test_crowd_in_halves_the_stake(cfg):
    cfg.as_dict()["copy"]["crowd_in_sol_half"] = 10.0
    t = make_trader(cfg)
    t.audit = Aud()
    _converge(t, sensors=1, sol=6.0)     # 12 tracked SOL in-window >= 10
    pos = t.positions["CONV"]
    assert abs(pos.sol_in - BASE * 0.5) < 2e-4
    assert pos.evidence["crowd_in_mult"] == 0.5
    assert pos.evidence["crowd_sol_window"] == 12.0
    rows = [r for r in t.audit.rows
            if r[1] == "size" and r[2].get("reason") == "convergence-crowd-sizing"]
    assert len(rows) == 1
    assert rows[0][2]["evidence"]["crowd_in_mult"] == 0.5


def test_small_crowd_keeps_full_stake(cfg):
    cfg.as_dict()["copy"]["crowd_in_sol_half"] = 10.0
    t = make_trader(cfg)
    t.audit = Aud()
    _converge(t, sensors=1, sol=2.0)     # 4 SOL < 10: not a crowd
    pos = t.positions["CONV"]
    assert abs(pos.sol_in - BASE) < 1e-9
    assert pos.evidence["crowd_in_mult"] == 1.0
    assert not [r for r in t.audit.rows
                if r[2].get("reason") == "convergence-crowd-sizing"]


# ---- width-3 boost -------------------------------------------------------

def test_width3_boost_at_exactly_three(cfg):
    cfg.as_dict()["copy"]["width3_boost"] = 1.5
    cfg.as_dict()["copy"]["max_sol_per_trade"] = 100.0   # boost visible
    t = make_trader(cfg)
    _converge(t, sensors=2)              # width 3 at entry
    pos = t.positions["CONV"]
    assert abs(pos.sol_in - BASE * 1.5) < 2e-4
    assert pos.evidence["width3_mult"] == 1.5
    assert pos.evidence["quorum_width"] == 3


def test_width2_gets_no_boost(cfg):
    cfg.as_dict()["copy"]["width3_boost"] = 1.5
    cfg.as_dict()["copy"]["max_sol_per_trade"] = 100.0
    t = make_trader(cfg)
    _converge(t, sensors=1)              # width 2
    pos = t.positions["CONV"]
    assert abs(pos.sol_in - BASE) < 1e-9
    assert pos.evidence["width3_mult"] == 1.0
    assert pos.evidence["quorum_width"] == 2


def test_width4_gets_no_boost(cfg):
    # 4+ measured WORSE than 3 — the boost must never scale with width
    cfg.as_dict()["copy"]["width3_boost"] = 1.5
    cfg.as_dict()["copy"]["max_sol_per_trade"] = 100.0
    t = make_trader(cfg)
    _converge(t, sensors=3)              # width 4
    pos = t.positions["CONV"]
    assert abs(pos.sol_in - BASE) < 1e-9
    assert pos.evidence["width3_mult"] == 1.0
    assert pos.evidence["quorum_width"] == 4


# ---- composition + caps --------------------------------------------------

def test_multipliers_compose(cfg):
    cfg.as_dict()["copy"]["crowd_in_sol_half"] = 10.0
    cfg.as_dict()["copy"]["width3_boost"] = 1.5
    t = make_trader(cfg)
    _converge(t, sensors=2, sol=6.0)     # width 3 AND 18 SOL crowd
    pos = t.positions["CONV"]
    assert abs(pos.sol_in - BASE * 0.5 * 1.5) < 2e-4
    assert pos.evidence["crowd_in_mult"] == 0.5
    assert pos.evidence["width3_mult"] == 1.5


def test_lane_ceiling_still_binds_after_boost(cfg):
    cfg.as_dict()["copy"]["width3_boost"] = 1.5
    cfg.as_dict()["copy"]["convergence_size_mult"] = 3.0
    cfg.as_dict()["copy"]["max_sol_per_trade_convergence"] = 0.30
    t = make_trader(cfg)
    _converge(t, sensors=2)              # 0.195*3*1.5=0.8775 wants through
    assert t.positions["CONV"].sol_in == 0.30       # ceiling wins


def test_budget_still_binds_after_boost(cfg):
    cfg.as_dict()["copy"]["width3_boost"] = 1.5
    cfg.as_dict()["copy"]["max_sol_per_trade"] = 100.0
    cfg.as_dict()["copy"]["paper_daily_sol_budget"] = 0.05
    t = make_trader(cfg)
    _converge(t, sensors=2)
    for pos in t.positions.values():
        assert pos.sol_in <= 0.05 + 1e-9


def test_stamps_survive_restart(cfg):
    cfg.as_dict()["copy"]["crowd_in_sol_half"] = 10.0
    t = make_trader(cfg)
    _converge(t, sensors=1, sol=6.0)
    t.save()
    t2 = Trader(cfg, cfg.data_dir, resolve_token=t.resolve_token)
    assert t2.positions["CONV"].evidence["crowd_in_mult"] == 0.5
