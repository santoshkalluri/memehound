"""2026-07-14 blow-off bank: sell INTO the frenzy (promoted from the ghost).

Winner study 2026-07-11: a frenzy print (vol5>=50k / breadth>=0.60 /
trend>=10) while in profit had ZERO of 24 winners continue to 3x — that
print IS the top. The real book banked at fixed heights and trailed after
the peak; nothing sold AT the top until this rung. Behavior: at
>= blowoff_min_pnl_pct with a fresh frenzy reading, sell 50% of remaining
(reason "blow-off-bank"), then trail the rest tight (blowoff_trail_pct).
One-shot per position, restart-safe, slow-copy excluded by lane doctrine.
"""
import asyncio
import json
import os
import time

from memehound.models import Position, Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="BLOW", symbol="Blow", frenzy=False, **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, score=80.0, safety=80, momentum=70,
                  verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True,
                  seen_at=time.time(),
                  pair_created_ms=int((time.time() - 30 * 60) * 1000))
    if frenzy:
        fields["vol_m5"] = 60_000          # >= BLOWOFF_VOL5
        fields["buys_m5"], fields["sells_m5"] = 10, 10   # calm ratio: vol is
    else:                                                # the firing tell
        fields["vol_m5"] = 5_000
        fields["buys_m5"], fields["sells_m5"] = 10, 10   # ratio 0.5, trend 0
    fields.update(over)
    return Token(**fields)


def arm(cfg):
    cfg._d["exits"]["blowoff_bank"] = True
    return cfg


def ledger_reasons(t: Trader):
    path = os.path.join(t.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    return [json.loads(l).get("reason") for l in open(path)
            if '"close"' in l]


def opened(t: Trader, tok: Token, reason="whale-fomo"):
    assert run(t.open(tok, 0.1, reason, "", 80.0))
    pos = t.positions[tok.mint]
    pos.opened = time.time() - 10 * 60      # past every entry grace
    return pos


def test_blowoff_banks_half_into_frenzy(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_(frenzy=True)
    pos = opened(t, tok)
    qty0 = pos.qty
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.45,
                       80.0, time.time()))
    assert "blow-off-bank" in ledger_reasons(t)
    pos = t.positions[tok.mint]
    assert pos.blowoff_fired and pos.took_profit
    assert 0 < pos.qty < qty0 * 0.6         # half of remaining sold


def test_blowoff_tightens_trail(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_(frenzy=True)
    pos = opened(t, tok)
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.45,
                       80.0, time.time()))
    pos = t.positions[tok.mint]
    peak = pos.peak_price
    # -27% from peak: inside the default 30% trail, outside the tight 25%
    calm = tok_(frenzy=False)
    run(t._exit_ladder(tok.mint, pos, calm, peak * 0.73, 80.0, time.time()))
    assert tok.mint not in t.positions
    assert "trailing-stop" in ledger_reasons(t)


def test_no_fire_below_profit_floor(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_(frenzy=True)
    pos = opened(t, tok)
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.20,
                       80.0, time.time()))
    assert "blow-off-bank" not in ledger_reasons(t)
    assert not t.positions[tok.mint].blowoff_fired


def test_one_shot_per_position(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_(frenzy=True)
    pos = opened(t, tok)
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.45,
                       80.0, time.time()))
    pos = t.positions[tok.mint]
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.60,
                       80.0, time.time()))
    assert ledger_reasons(t).count("blow-off-bank") == 1


def test_calm_tape_falls_through_to_early_quarter(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_(frenzy=False)
    pos = opened(t, tok)
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.45,
                       80.0, time.time()))
    reasons = ledger_reasons(t)
    assert "blow-off-bank" not in reasons
    assert "take-profit-quarter" in reasons  # legacy rung untouched


def test_unknown_readings_never_fire(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    # frenzy numbers but a STALE reading: freshness gate refuses
    stale = tok_(frenzy=True, seen_at=time.time() - 3600)
    pos = opened(t, stale)
    run(t._exit_ladder(stale.mint, pos, stale, pos.entry_price * 1.45,
                       80.0, time.time()))
    assert "blow-off-bank" not in ledger_reasons(t)
    # absent token entirely
    pos2 = t.positions[stale.mint]
    run(t._exit_ladder(stale.mint, pos2, None, pos2.entry_price * 1.50,
                       80.0, time.time()))
    assert "blow-off-bank" not in ledger_reasons(t)


def test_restart_preserves_fired_flag(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_(frenzy=True)
    pos = opened(t, tok)
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.45,
                       80.0, time.time()))
    reborn = Position.from_dict(t.positions[tok.mint].as_dict())
    assert reborn.blowoff_fired and reborn.took_profit
    t2 = Trader(arm(cfg), cfg.data_dir)
    t2.positions[tok.mint] = reborn
    run(t2._exit_ladder(tok.mint, reborn, tok, reborn.entry_price * 1.70,
                        80.0, time.time()))
    assert "blow-off-bank" not in ledger_reasons(t2) or \
        ledger_reasons(t2).count("blow-off-bank") == 1  # t2 shares no file;
    assert reborn.blowoff_fired                          # flag survived


def test_flag_off_keeps_legacy_ladder(cfg):
    t = Trader(cfg, cfg.data_dir)                        # default: off
    tok = tok_(frenzy=True)
    pos = opened(t, tok)
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.45,
                       80.0, time.time()))
    reasons = ledger_reasons(t)
    assert "blow-off-bank" not in reasons
    assert "take-profit-quarter" in reasons


def test_slow_copy_excluded(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_(frenzy=True)
    pos = opened(t, tok, reason="slow-copy:LEADER")
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 1.45,
                       80.0, time.time()))
    assert "blow-off-bank" not in ledger_reasons(t)
