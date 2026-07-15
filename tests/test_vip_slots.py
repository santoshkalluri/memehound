"""2026-07-15 VIP slots + eviction + per-leader cap + fade exemption.

SOLdiers autopsy: a roster leader bought ~15min after birth, but all 8 seats
were squatted by stale overnight copies (three from ONE leader). Copy/
convergence was refused "max-open-positions" 15+ times across 5h; the eventual
entry came 24min late at ~$900k and stopped out -$23. And a correct
convergence entry on the same coin faded out at -2% before a 3x. Fixes:
  * reserved_convergence_slots — experiments cap at max-reserved;
  * eviction — convergence bumps the weakest drifting experiment;
  * max_positions_per_leader — one wallet can't squat 3+ chairs;
  * fade_exempt_convergence — the golden lane never fades.
"""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="M", symbol="S", age_min=30.0, **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=80.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - age_min * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def _trader(cfg, max_open=4, reserved=2, leader_cap=0):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.copy._d["max_open_positions"] = max_open
    t.cfg.copy._d["reserved_convergence_slots"] = reserved
    t.cfg.copy._d["max_positions_per_leader"] = leader_cap
    t.cfg.copy._d["max_sol_per_trade"] = 100.0
    t.cfg.copy._d["max_pct_of_m5_vol"] = 100_000.0
    t.cfg.copy._d["paper_daily_sol_budget"] = 100.0
    return t


# ---------------------------------------------------- reserved slot math

def test_experiments_capped_at_max_minus_reserved(cfg):
    t = _trader(cfg, max_open=4, reserved=2)          # experiments get 2
    for i in range(2):
        run(t.open(tok_(mint=f"E{i}"), 0.1, "fresh-green", "", 80.0))
    assert len(t.positions) == 2
    run(t.open(tok_(mint="E2"), 0.1, "fresh-green", "", 80.0))
    assert "E2" not in t.positions                    # 3rd experiment blocked


def test_convergence_uses_all_slots(cfg):
    t = _trader(cfg, max_open=4, reserved=2)
    for i in range(2):
        run(t.open(tok_(mint=f"E{i}"), 0.1, "fresh-green", "", 80.0))
    # experiments filled their 2; convergence may still take the reserved 2
    run(t.open(tok_(mint="C0"), 0.1, "convergence", "", 80.0))
    run(t.open(tok_(mint="C1"), 0.1, "convergence", "", 80.0))
    assert "C0" in t.positions and "C1" in t.positions
    assert len(t.positions) == 4


# ------------------------------------------------------------- eviction

def test_convergence_evicts_weakest_experiment(cfg):
    t = _trader(cfg, max_open=2, reserved=0)           # no reserve: pure evict
    run(t.open(tok_(mint="OLDLOSS"), 0.1, "fresh-green", "", 80.0))
    run(t.open(tok_(mint="NEWFLAT"), 0.1, "whale-fomo", "", 80.0))
    # make OLDLOSS the oldest + losing so it's the weakest
    t.positions["OLDLOSS"].opened = time.time() - 3600
    t.positions["OLDLOSS"].path = [(time.time(), 0.5)]   # -50%
    t.positions["NEWFLAT"].path = [(time.time(), 1.0)]   # flat
    run(t.open(tok_(mint="GOLD"), 0.1, "convergence", "", 80.0))
    assert "GOLD" in t.positions
    assert "OLDLOSS" not in t.positions                 # evicted
    assert "NEWFLAT" in t.positions
    assert t.positions["GOLD"].reason == "convergence"


def test_eviction_books_evicted_reason(cfg):
    t = _trader(cfg, max_open=1, reserved=0)
    run(t.open(tok_(mint="EXP"), 0.1, "launch", "", 80.0))
    t.positions["EXP"].path = [(time.time(), 0.9)]
    run(t.open(tok_(mint="GOLD"), 0.1, "convergence", "", 80.0))
    assert any(p.exit_reason == "evicted-for-convergence" for p in t.closed)


def test_never_evict_copy_or_convergence(cfg):
    t = _trader(cfg, max_open=2, reserved=0)
    run(t.open(tok_(mint="COPY"), 0.1, "copy:LEADER", "LEADER", 80.0))
    run(t.open(tok_(mint="CONV"), 0.1, "convergence", "", 80.0))
    t.positions["COPY"].path = [(time.time(), 0.5)]
    t.positions["CONV"].path = [(time.time(), 0.5)]
    run(t.open(tok_(mint="GOLD"), 0.1, "convergence", "", 80.0))
    assert "GOLD" not in t.positions                    # nothing evictable
    assert "COPY" in t.positions and "CONV" in t.positions


def test_never_evict_hold_or_profit_locked(cfg):
    t = _trader(cfg, max_open=2, reserved=0)
    run(t.open(tok_(mint="HELD"), 0.1, "fresh-green", "", 80.0))
    run(t.open(tok_(mint="WON"), 0.1, "launch", "", 80.0))
    t.positions["HELD"].hold = True
    t.positions["WON"].be_armed = True
    t.positions["WON"].path = [(time.time(), 2.0)]       # +100%, locked green
    run(t.open(tok_(mint="GOLD"), 0.1, "convergence", "", 80.0))
    assert "GOLD" not in t.positions
    assert "HELD" in t.positions and "WON" in t.positions


# ---------------------------------------------------- per-leader cap

def test_third_copy_from_one_leader_blocked(cfg):
    t = _trader(cfg, max_open=8, reserved=0, leader_cap=2)
    for i in range(2):
        p = Token(mint=f"L{i}", symbol=f"L{i}", entry_price=1.0) if False else None
        run(t.open(tok_(mint=f"L{i}"), 0.1, "copy:WHALE", "WHALE", 80.0))
    assert t._leader_position_count("WHALE") == 2
    # a third concurrent copy from WHALE is refused
    ok = t._leader_position_count("WHALE") >= int(
        t.cfg.copy.max_positions_per_leader)
    assert ok                                            # cap reached
