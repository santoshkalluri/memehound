"""Operator HOLD: h key / run.py hold — bot exits stand down, user decides."""
import asyncio
import time

from memehound.app import _normalize_ui_command, _ui_command_for_trade_action
from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok(mint="HODL", **over):
    fields = dict(mint=mint, symbol="H", price_usd=1.0, liquidity_usd=60_000,
                  vol_m5=10_000, score=80.0, safety=80, momentum=70,
                  verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True)
    fields.update(over)
    return Token(**fields)


def open_held(cfg, mint="HODL"):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok(mint=mint), 0.1, "convergence", "", 80.0))
    t.positions[mint].hold = True
    return t


def test_hold_blocks_every_judgment_exit(cfg):
    t = open_held(cfg)
    pos = t.positions["HODL"]
    pos.opened = time.time() - 10 * 3600          # way past max-hold
    tk = tok()
    tk.buys_m5, tk.sells_m5 = 2, 30               # momentum-fade tape
    # -90% print: stop-loss, trail, fade, max-hold ALL want out — none may
    run(t._exit_ladder("HODL", pos, tk, pos.entry_price * 0.1,
                       80.0, time.time()))
    assert "HODL" in t.positions


def test_hold_keeps_the_liquidity_rug_reflex(cfg):
    t = open_held(cfg)
    pos = t.positions["HODL"]
    rug = tok(liquidity_usd=pos.entry_liq * 0.3)  # pool lost 70% of depth
    run(t._exit_ladder("HODL", pos, rug, pos.entry_price, 80.0, time.time()))
    assert "HODL" not in t.positions
    assert t.closed[-1].exit_reason == "liquidity-rug"


def test_hold_keeps_the_hard_rug_reflex(cfg):
    t = open_held(cfg)
    pos = t.positions["HODL"]
    honeypot = tok(gmgn_is_honeypot=True)
    run(t._exit_ladder("HODL", pos, honeypot, pos.entry_price,
                       80.0, time.time()))
    assert "HODL" not in t.positions
    assert t.closed[-1].exit_reason == "rug-risk"


def test_hold_blocks_direct_close_callers_but_not_manual(cfg):
    t = open_held(cfg)
    # leader-sold arrives via a direct close() call, not the ladder
    assert run(t.close("HODL", 2.0, "leader-sold", 80.0)) is False
    assert "HODL" in t.positions
    # the operator's own sell always works
    assert run(t.close("HODL", 2.0, "manual-ALL", 80.0)) is True
    assert "HODL" not in t.positions


def test_hold_survives_restart(cfg):
    t = open_held(cfg)
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    assert t2.positions["HODL"].hold is True


def test_hold_ui_command_shapes(cfg):
    assert _normalize_ui_command({"kind": "hold", "mint": "M1"}) == {
        "kind": "hold", "mint": "M1"}
    assert _normalize_ui_command({"kind": "hold"}) is None
    assert _ui_command_for_trade_action(("hold", None, ""), "M1") == {
        "kind": "hold", "mint": "M1"}
    assert _ui_command_for_trade_action(("hold", None, ""), None) is None
