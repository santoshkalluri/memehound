"""Real-book leader-keep (2026-07-14, user "follow the leader today"): the
twin of the ghost's leader_keep A/B rung, promoted into the live trader.

The max-hold CLOCK on a copy of a 💎-hands leader is suppressed while that
leader observably still holds; we leave when THEY sell >=50% of what we
watched them buy (reason "leader-exit"). Every JUDGMENT exit (stop-loss,
rug, trail, blow-off, dev-sold) stays armed. Never holds blind: an
unobservable (unseeded), non-diamond, or non-copy leader keeps the clock.
"""
import asyncio
import json
import os
import time

from memehound.models import Position, Token, WalletEvent
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="LKP", symbol="Keep", **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, score=80.0, safety=80, momentum=70,
                  verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True,
                  seen_at=time.time(),
                  pair_created_ms=int((time.time() - 30 * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def arm(cfg):
    cfg._d["exits"]["leader_keep"] = True
    return cfg


def ledger_reasons(t: Trader):
    path = os.path.join(t.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    return [json.loads(l).get("reason") for l in open(path)
            if '"close"' in l]


def keep_logs(t: Trader):
    # the audit trail is a NullAudit under the test config, so the
    # once-per-position log line is the observable suppression signal
    return [m for m in t._log_sink if "max-hold suppressed" in m]


def open_copy(t, tok, leader="LDR", hands="diamond", seed=1000.0,
              reason=None):
    t._log_sink = []
    t.log = t._log_sink.append
    t.hands_lookup = lambda w: hands
    if seed:
        t._leader_buy_tokens[(tok.mint, leader)] = (seed, time.time())
    assert run(t.open(tok, 0.1, reason or f"copy:{leader}", leader, 80.0))
    pos = t.positions[tok.mint]
    pos.opened = time.time() - 400 * 60      # past max_hold_min (360)
    return pos


def ladder(t, tok, pos, mult=1.05):
    # +5%: clear of stop-loss/momentum-fade (needs pnl<0) and every TP rung,
    # so the exit ladder reaches the max-hold branch cleanly.
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * mult,
                       80.0, time.time()))


def test_diamond_leader_suppresses_max_hold(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond", seed=1000.0)
    assert pos.leader_hands == "diamond" and pos.ldr_bought == 1000.0
    ladder(t, tok, pos)
    assert tok.mint in t.positions               # not closed
    assert "max-hold" not in ledger_reasons(t)
    assert t.positions[tok.mint].leader_kept
    assert keep_logs(t)                          # suppression announced


def test_audit_and_log_fire_once(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok)
    ladder(t, tok, pos)
    ladder(t, tok, t.positions[tok.mint])
    ladder(t, tok, t.positions[tok.mint])
    assert len(keep_logs(t)) == 1                    # once, not per refresh
    assert tok.mint in t.positions


def test_paper_leader_clock_fires(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="paper")
    ladder(t, tok, pos)
    assert "max-hold" in ledger_reasons(t)
    assert tok.mint not in t.positions


def test_mid_leader_clock_fires(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="mid")
    ladder(t, tok, pos)
    assert "max-hold" in ledger_reasons(t)


def test_unobservable_leader_never_holds_blind(cfg):
    # diamond hands but ZERO observed buy (seed 0) -> unobservable -> clock
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond", seed=0.0)
    assert pos.ldr_bought == 0.0
    ladder(t, tok, pos)
    assert "max-hold" in ledger_reasons(t)


def test_non_copy_lane_clock_fires(cfg):
    # a whale-fomo position with a diamond wallet is not a copy — no keep
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond", reason="whale-fomo")
    ladder(t, tok, pos)
    assert "max-hold" in ledger_reasons(t)


def test_convergence_lane_is_kept(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond", reason="convergence")
    ladder(t, tok, pos)
    assert "max-hold" not in ledger_reasons(t)
    assert t.positions[tok.mint].leader_kept


def test_stop_loss_fires_during_suppression(cfg):
    # judgment exits stay armed while the clock is suppressed
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond")
    ladder(t, tok, pos)                            # kept
    assert tok.mint in t.positions
    run(t._exit_ladder(tok.mint, t.positions[tok.mint], tok,
                       pos.entry_price * 0.60, 80.0, time.time()))  # -40%
    assert "stop-loss" in ledger_reasons(t)
    assert tok.mint not in t.positions


def test_leader_sell_half_closes_leader_exit(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond", seed=1000.0)
    ladder(t, tok, pos)                            # kept
    ev = WalletEvent(wallet="LDR", side="SELL", mint=tok.mint,
                     token_amount=600.0, sol_amount=0.06, sig="s1",
                     ts=time.time(), symbol="Keep")
    run(t.on_wallet_event(ev, 80.0))               # 600/1000 >= 50%
    assert "leader-exit" in ledger_reasons(t)
    assert tok.mint not in t.positions


def test_leader_small_trim_does_not_exit(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond", seed=1000.0)
    ladder(t, tok, pos)
    ev = WalletEvent(wallet="LDR", side="SELL", mint=tok.mint,
                     token_amount=200.0, sol_amount=0.02, sig="s2",
                     ts=time.time(), symbol="Keep")       # 20% < 50%
    run(t.on_wallet_event(ev, 80.0))
    assert "leader-exit" not in ledger_reasons(t)
    assert tok.mint in t.positions


def test_restart_preserves_keep_state(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond", seed=1000.0)
    ladder(t, tok, pos)
    reborn = Position.from_dict(t.positions[tok.mint].as_dict())
    assert reborn.leader_kept and reborn.leader_hands == "diamond"
    assert reborn.ldr_bought == 1000.0
    t2 = Trader(arm(cfg), cfg.data_dir)
    t2.positions[tok.mint] = reborn
    t2.hands_lookup = lambda w: "diamond"
    ladder(t2, tok, reborn)
    assert "max-hold" not in ledger_reasons(t2)    # still suppressed
    assert reborn.leader_kept


def test_flag_off_keeps_legacy_clock(cfg):
    t = Trader(cfg, cfg.data_dir)                  # leader_keep default off
    tok = tok_()
    pos = open_copy(t, tok, hands="diamond", seed=1000.0)
    ladder(t, tok, pos)
    assert "max-hold" in ledger_reasons(t)
