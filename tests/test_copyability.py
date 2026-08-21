"""Copyability: their PnL is not our PnL. Guards, mute, revalidation."""
import asyncio
import time

from memehound import scout
from memehound.models import Token, WalletEvent, WalletGrade
from memehound.trader import Trader


def make_tok(mint="MINT1", price=1.0, chg_m5=5.0):
    return Token(mint=mint, symbol="T", price_usd=price, liquidity_usd=50_000,
                 vol_m5=10_000, score=80.0, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6, chg_m5=chg_m5,
                 mint_renounced=True, freeze_renounced=True)


def buy_ev(wallet="LEAD", mint="MINT1", qty=1000.0, sol=1.0):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint, token_amount=qty,
                       sol_amount=sol, sig="s", ts=time.time())


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def trader_with_tok(cfg, tok):
    async def resolve(_mint):
        return tok
    return Trader(cfg, cfg.data_dir, resolve_token=resolve)


def test_slip_guard_skips_late_fills(cfg):
    # leader filled at 1 SOL/1000 tokens = $0.08 at SOL=$80; price now $0.10
    # = +25% over their fill -> we'd be their exit liquidity
    tok = make_tok(price=0.10)
    t = trader_with_tok(cfg, tok)
    run(t.on_wallet_event(buy_ev(qty=1000.0, sol=1.0), 80.0))
    assert not t.positions
    assert any(m["kind"] == "copy-skipped" for m in t.shadow.marks)


def test_copy_taken_when_slip_small(cfg):
    # leader fill $0.08, price now $0.081 (+1.2%) -> copy proceeds
    tok = make_tok(price=0.081)
    t = trader_with_tok(cfg, tok)
    run(t.on_wallet_event(buy_ev(qty=1000.0, sol=1.0), 80.0))
    assert "MINT1" in t.positions
    assert any(m["kind"] == "copy-taken" for m in t.shadow.marks)


def test_chase_guard_skips_hot_candles(cfg):
    tok = make_tok(price=0.081, chg_m5=60.0)         # +60% in 5 minutes
    t = trader_with_tok(cfg, tok)
    run(t.on_wallet_event(buy_ev(qty=1000.0, sol=1.0), 80.0))
    assert not t.positions


def test_leader_mute_after_k_losses_and_timed_redemption(cfg):
    tok = make_tok(price=0.081)
    t = trader_with_tok(cfg, tok)
    now = time.time()
    t.leader_stats["LEAD"] = [[now, -2.0], [now, -1.0], [now, -0.5]]
    assert t._leader_muted("LEAD")
    # a mute now REDUCES size instead of skipping: copy-muted graded
    # identical to copy-taken (hit 0.40 vs 0.42, median -3.2% vs -3.7%,
    # n=129) — the size cut keeps the caution without the skipped upside
    full = t._size_sol(tok, False, 80.0)
    run(t.on_wallet_event(buy_ev(qty=1000.0, sol=1.0), 80.0))
    pos = t.positions["MINT1"]
    assert abs(pos.sol_in - round(full * cfg.copy.muted_size_mult, 4)) < 1e-9
    assert any(m["kind"] == "copy-muted" for m in t.shadow.marks)
    # one win in the window clears it
    t.leader_stats["LEAD"][-1][1] = +0.5
    assert not t._leader_muted("LEAD")
    # all losses but stale -> timed redemption
    old = now - (cfg.copy.mute_hours + 1) * 3600
    t.leader_stats["LEAD"] = [[old, -2.0], [old, -1.0], [old, -0.5]]
    assert not t._leader_muted("LEAD")


def test_close_books_pnl_to_leader(cfg):
    tok = make_tok(price=0.081)
    t = trader_with_tok(cfg, tok)
    run(t.on_wallet_event(buy_ev(qty=1000.0, sol=1.0), 80.0))
    run(t.close("MINT1", 0.02, "stop-loss", 80.0))
    rows = t.leader_stats.get("LEAD")
    assert rows and rows[-1][1] < 0


def _grade(closed, wins, net):
    return WalletGrade(wallet="W", closed_trades=closed, wins=wins, net_sol=net)


def test_revalidation_kept_resets_strikes(cfg):
    row = {"via": "winner", "strikes": 1}
    assert scout.apply_revalidation(row, _grade(6, 4, 2.0), cfg.scout) == "kept"
    assert row["strikes"] == 0 and "revalidated_at" in row


def test_revalidation_two_strikes_demotes(cfg):
    row = {"via": "winner"}
    g = _grade(2, 1, 0.1)                            # below bar, not bleeding
    assert scout.apply_revalidation(row, g, cfg.scout) == "strike"
    assert scout.apply_revalidation(row, g, cfg.scout) == "demoted"


def test_revalidation_bleeding_demotes_instantly(cfg):
    row = {"via": "winner"}
    assert scout.apply_revalidation(row, _grade(3, 2, -1.5),
                                    cfg.scout) == "demoted"


def test_parasite_pool_cannot_downgrade_pair(cfg):
    from memehound.scanner import merge_pair_fields
    tok = make_tok(price=0.0003)
    tok.pair_address, tok.liquidity_usd, tok.pair_created_ms = "REAL", 52_000, 111
    # $139 clone pool: fantasy price, fresh age — must be ignored wholesale
    merge_pair_fields(tok, {"pair_address": "CLONE", "liquidity_usd": 139.0,
                            "price_usd": 1.43, "pair_created_ms": 999,
                            "chg_h24": 112055.0})
    assert (tok.pair_address, tok.price_usd, tok.pair_created_ms) == ("REAL", 0.0003, 111)
    # a genuinely deeper pool (graduation/migration) upgrades normally
    merge_pair_fields(tok, {"pair_address": "DEEPER", "liquidity_usd": 90_000.0,
                            "price_usd": 0.00031})
    assert tok.pair_address == "DEEPER" and tok.liquidity_usd == 90_000.0
    # same-pair updates always land (a real collapse must be recorded)
    merge_pair_fields(tok, {"pair_address": "DEEPER", "liquidity_usd": 5_000.0,
                            "price_usd": 0.0001})
    assert tok.liquidity_usd == 5_000.0 and tok.price_usd == 0.0001


def test_parasite_pool_cannot_upgrade_with_fantasy_price(cfg):
    from memehound.scanner import merge_pair_fields
    tok = make_tok(price=0.000257201)
    tok.pair_address = "77WQKX8D7e89LZXLk3qus2Xmqn4tNQjJrL6kwjDpj91L"
    tok.liquidity_usd = 43_465.79
    tok.fdv = 276_900.0
    tok.market_cap_usd = 276_900.0
    tok.dex = "pumpswap"

    applied = merge_pair_fields(tok, {
        "pair_address": "EizwovHgAM4oXGpGyyapGp8gMaKE7STcbxYoM6aqMty5",
        "dex": "meteora",
        "price_usd": 1.5,
        "liquidity_usd": 329_998.79,
        "fdv": 1_500_685_786.0,
        "market_cap_usd": 1_500_685_786.0,
        "chg_m5": 562_479.0,
    })

    assert applied is False
    assert tok.pair_address.startswith("77WQ")
    assert tok.price_usd == 0.000257201
    assert tok.fdv == 276_900.0


def test_entry_rejected_when_feed_disagrees_with_jupiter(cfg, monkeypatch):
    async def jup(_mints, **_kwargs):
        return {"MINT1": 0.0004}
    monkeypatch.setattr("memehound.sources.jup_prices", jup)
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(price=1.43), 0.1, "fresh-green", "", 80.0))
    assert not t.positions                        # 3600x phantom refused
    run(t.open(make_tok(price=0.00042), 0.1, "fresh-green", "", 80.0))
    assert "MINT1" in t.positions                 # ±5% of routed price is fine
