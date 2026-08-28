"""Second-look entries (slip/chase skips that disprove themselves) and the
muted-leader half-size rule."""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_tok(mint="SLIP", price=1.0, whale_net=5.0, large_buyers=0):
    return Token(mint=mint, symbol="T", price_usd=price, liquidity_usd=50_000,
                 vol_m5=10_000, score=80.0, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True,
                 whale_net_sol=whale_net, large_buyers=large_buyers)


def slip_event(mint="SLIP", wallet="LEADER"):
    # leader fill = 1.0/100*80 = $0.80; token trades at $1.00 → +25% slip
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=100.0, sol_amount=1.0, sig="sig",
                       ts=time.time())


def make_trader(cfg, tok):
    async def resolve(_mint):
        return tok
    return Trader(cfg, cfg.data_dir, resolve_token=resolve)


def test_refresh_never_runs_second_look(cfg, monkeypatch):
    trader = make_trader(cfg, make_tok())
    called = 0

    async def forbidden(_sol):
        nonlocal called
        called += 1

    monkeypatch.setattr(trader, "_second_look_sweep", forbidden)
    run(trader.refresh({}, {}, 100.0))
    assert called == 0


def test_slip_skip_records_a_second_look_watch(cfg):
    t = make_trader(cfg, make_tok())
    run(t.on_wallet_event(slip_event(), 80.0))
    assert not t.positions                          # the slip guard held
    rec = t.second_look["SLIP"]
    assert abs(rec["leader_px"] - 0.8) < 1e-9
    assert rec["wallet"] == "LEADER"


def test_chase_skip_records_a_second_look_watch(cfg):
    tok = make_tok(mint="CHASE")
    tok.chg_m5 = 60.0                               # chasing a hot candle
    t = make_trader(cfg, tok)
    ev = WalletEvent(wallet="LEADER", side="BUY", mint="CHASE",
                     token_amount=80.0, sol_amount=1.0, sig="sig",
                     ts=time.time())
    run(t.on_wallet_event(ev, 80.0))
    assert not t.positions
    assert "CHASE" in t.second_look


def test_second_look_flag_off_records_nothing(cfg):
    cfg.as_dict()["copy"]["second_look"] = False
    t = make_trader(cfg, make_tok())
    run(t.on_wallet_event(slip_event(), 80.0))
    assert not t.second_look


def test_disproved_skip_reenters_at_half_size(cfg):
    tok = make_tok(price=0.9)                    # ≥ leader_px 0.8: disproved
    t = make_trader(cfg, tok)
    run(t.on_wallet_event(slip_event(), 80.0))
    t.second_look["SLIP"]["t"] = time.time() - 40 * 60
    expected = round(t._size_sol(tok, False, 80.0) * 0.5, 4)

    run(t.run_second_look(80.0))

    pos = t.positions["SLIP"]
    assert pos.reason == "second-look"
    assert pos.leader == "LEADER"
    assert abs(pos.sol_in - expected) < 1e-9
    assert "SLIP" not in t.second_look
    assert any(m["kind"] == "second-look" for m in t.shadow.marks)


def test_second_look_waits_out_the_minimum_window(cfg):
    t = make_trader(cfg, make_tok(price=0.9))
    run(t.on_wallet_event(slip_event(), 80.0))
    t.second_look["SLIP"]["t"] = time.time() - 10 * 60   # too fresh
    run(t.run_second_look(80.0))
    assert not t.positions
    assert "SLIP" in t.second_look                       # kept for later


def test_second_look_watch_expires_after_90_min(cfg):
    t = make_trader(cfg, make_tok(price=0.9))
    run(t.on_wallet_event(slip_event(), 80.0))
    t.second_look["SLIP"]["t"] = time.time() - 100 * 60
    run(t.run_second_look(80.0))
    assert not t.positions
    assert not t.second_look                             # expired, not entered


def test_second_look_needs_price_at_or_above_leader_fill(cfg):
    t = make_trader(cfg, make_tok(price=0.5))            # below 0.8: skip stood
    t.second_look["SLIP"] = {"leader_px": 0.8,
                             "t": time.time() - 40 * 60, "wallet": "LEADER"}
    run(t.run_second_look(80.0))
    assert not t.positions
    assert "SLIP" in t.second_look


def test_second_look_needs_supportive_whale_flow(cfg):
    t = make_trader(cfg, make_tok(price=0.9, whale_net=0.0, large_buyers=1))
    run(t.on_wallet_event(slip_event(), 80.0))
    t.second_look["SLIP"]["t"] = time.time() - 40 * 60
    run(t.run_second_look(80.0))
    assert not t.positions                               # no whales behind it


def test_second_look_respects_reentry_cooldown(cfg):
    t = make_trader(cfg, make_tok(price=0.9))
    run(t.on_wallet_event(slip_event(), 80.0))
    t.second_look["SLIP"]["t"] = time.time() - 40 * 60
    t.recently_closed["SLIP"] = time.time()              # just stopped out
    run(t.run_second_look(80.0))
    assert not t.positions


def test_second_look_drops_a_token_that_turned_unsafe(cfg):
    tok = make_tok(price=0.9)
    tok.safety = 10.0
    tok.verdict = "🔴"
    t = make_trader(cfg, tok)
    t.second_look["SLIP"] = {"leader_px": 0.8,
                             "t": time.time() - 40 * 60, "wallet": "LEADER"}
    run(t.run_second_look(80.0))
    assert not t.positions
    assert not t.second_look                       # failed vetting: watch gone


def test_muted_leader_now_copies_at_reduced_size(cfg):
    tok = make_tok(mint="MUTED")
    t = make_trader(cfg, tok)
    t.leader_stats["LOSER"] = [[time.time() - 60, -1.0]] * 3   # 3 straight reds
    assert t._leader_muted("LOSER")
    expected = round(t._size_sol(tok, False, 80.0)
                     * cfg.copy.muted_size_mult, 4)
    ev = WalletEvent(wallet="LOSER", side="BUY", mint="MUTED",
                     token_amount=0.0, sol_amount=1.0, sig="sig",
                     ts=time.time())

    run(t.on_wallet_event(ev, 80.0))

    pos = t.positions["MUTED"]
    assert abs(pos.sol_in - expected) < 1e-9
    assert any(m["kind"] == "copy-muted" for m in t.shadow.marks)


def test_muted_size_mult_zero_restores_the_old_skip(cfg):
    cfg.as_dict()["copy"]["muted_size_mult"] = 0.0
    t = make_trader(cfg, make_tok(mint="MUTED"))
    t.leader_stats["LOSER"] = [[time.time() - 60, -1.0]] * 3
    ev = WalletEvent(wallet="LOSER", side="BUY", mint="MUTED",
                     token_amount=0.0, sol_amount=1.0, sig="sig",
                     ts=time.time())

    run(t.on_wallet_event(ev, 80.0))

    assert not t.positions                               # shadow only, as before
    assert any(m["kind"] == "copy-muted" for m in t.shadow.marks)
