"""Whale-FOMO paper lane: big independent money, no smart wallets required."""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def fomo_tok(mint="FOMO", **over):
    fields = dict(mint=mint, symbol="W", price_usd=1.0, liquidity_usd=60_000,
                  vol_m5=10_000, score=80.0, safety=80, momentum=70,
                  verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True,
                  large_buyers=2, whale_net_sol=10.0, flow_breadth=15,
                  tape_organic=60.0)
    fields.update(over)
    return Token(**fields)


def test_whale_fomo_enters_at_half_size(cfg):
    t = Trader(cfg, cfg.data_dir)
    tok = fomo_tok()
    expected = round(t._size_sol(tok, False, 80.0) * 0.5, 4)

    run(t.maybe_whale_fomo(tok, 80.0))

    pos = t.positions["FOMO"]
    assert pos.reason == "whale-fomo"
    assert abs(pos.sol_in - expected) < 1e-9
    assert any(m["kind"] == "whale-fomo" for m in t.shadow.marks)


def test_whale_fomo_refuses_to_run_live(cfg):
    class Executor:
        pass

    t = Trader(cfg, cfg.data_dir, executor=Executor())
    run(t.maybe_whale_fomo(fomo_tok(), 80.0))
    assert not t.positions


def test_whale_fomo_flag_gates_the_lane(cfg):
    cfg.as_dict()["copy"]["whale_fomo_paper"] = False
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_whale_fomo(fomo_tok(), 80.0))
    assert not t.positions
    # parked lanes keep scoring (2026-07-12): the mark accrues, the spend doesn't
    assert any(m["kind"] == "whale-fomo" for m in t.shadow.marks)


def test_whale_fomo_demands_every_condition(cfg):
    t = Trader(cfg, cfg.data_dir)
    for miss in (dict(large_buyers=1), dict(whale_net_sol=7.9),
                 dict(flow_breadth=11), dict(tape_organic=None),
                 dict(tape_organic=30.0), dict(verdict="🟡"),
                 dict(safety=10.0)):
        run(t.maybe_whale_fomo(fomo_tok(**miss), 80.0))
    assert not t.positions
    assert not t.shadow.marks          # unmet conditions never accrue evidence


def test_whale_fomo_marks_shadow_even_when_entry_is_blocked(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.recently_closed["FOMO"] = time.time()      # reentry cooldown blocks it

    run(t.maybe_whale_fomo(fomo_tok(), 80.0))

    assert not t.positions
    assert any(m["kind"] == "whale-fomo" for m in t.shadow.marks)
