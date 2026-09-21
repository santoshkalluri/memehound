"""Live money path: chain-truth fills, fail-closed gates, re-entry cooldown.

Pins the 2026-07-09 review fixes: live PnL must be what the chain returned
(not a feed print minus a paper haircut), the daily-loss breaker must fail
CLOSED when the SOL price is unknown, unverified authorities must never be
bought, a raced live buy must merge instead of orphaning tokens, and the
copy lane must respect the same re-entry cooldown as every other lane.
"""
import asyncio
import time

from memehound import safety
from memehound.models import Token, WalletEvent
from memehound.trader import REENTRY_COOLDOWN_S, Trader


def make_tok(mint="MINT1", price=1.0, score=80.0):
    return Token(mint=mint, symbol="T", price_usd=price, liquidity_usd=50_000,
                 vol_m5=10_000, score=score, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


# cold attack A3.2 (round 4): the trader books one chain signature
# once, so every fake swap needs its own
_SIGS = iter(range(1, 10_000_000))


def buy_ev(wallet="LEAD", mint="MINT1", qty=1000.0, sol=1.0):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint, token_amount=qty,
                       sol_amount=sol, sig=f"s{next(_SIGS)}", ts=time.time())


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


class FillExecutor:
    """Armed-executor stub that reports chain-truth fills."""

    def __init__(self, buy_fill=None, sell_fill=None):
        self.buy_fill = buy_fill
        self.sell_fill = sell_fill
        self.buys = []
        self.sells = []

    async def buy(self, tok, sol):
        self.buys.append((tok.mint, sol))
        return True, "sig-buy", dict(self.buy_fill)

    async def sell(self, pos, fraction):
        self.sells.append((pos.mint, fraction))
        fill = dict(self.sell_fill)
        fill.setdefault("operation_id", "test-live-sell")
        return True, "sig-sell", fill

    def mark_booked(self, _operation_id):
        pass


def test_live_open_books_chain_fill_not_feed_print(cfg):
    ex = FillExecutor(buy_fill={"qty": 100.0, "sol": 0.09, "src": "chain"})
    t = Trader(cfg, cfg.data_dir, executor=ex)
    run(t.open(make_tok(price=1.0), 0.1, "test", "", 80.0))
    pos = t.positions["MINT1"]
    # basis = real 0.09 SOL spent at $80 for 100 real tokens = $0.072 —
    # the $1.00 feed print and the sim haircut stay out of live accounting
    assert abs(pos.usd_in - 7.2) < 1e-9
    assert abs(pos.entry_price - 0.072) < 1e-9
    assert abs(pos.sol_in - 0.09) < 1e-9
    assert abs(t.day_spent_sol - 0.09) < 1e-9


def test_live_close_books_real_proceeds_and_breaker_reads_them(cfg):
    ex = FillExecutor(buy_fill={"qty": 100.0, "sol": 0.09, "src": "chain"},
                      sell_fill={"qty": 100.0, "sol": 0.2, "src": "chain",
                                 "wallet_pre_token_raw": 100_000_000,
                                 "wallet_post_token_raw": 0})
    t = Trader(cfg, cfg.data_dir, executor=ex)
    run(t.open(make_tok(price=1.0), 0.1, "test", "", 80.0))
    # feed claims $5.00 at close; the chain returned 0.2 SOL = $16 for the
    # whole stack — realized must be 16 - 7.2, not a haircut fantasy
    run(t.close("MINT1", 5.0, "test-exit", 80.0))
    closed = t.closed[-1]
    assert abs(closed.realized_usd - 8.8) < 1e-9
    assert abs(closed.exit_price - 0.16) < 1e-9
    assert abs(t.day_realized_usd - 8.8) < 1e-9


def test_live_raced_buy_merges_instead_of_orphaning_tokens(cfg):
    # a position for the mint appears while the live buy is in flight; the
    # bought tokens must merge into it, never be silently discarded
    ex = FillExecutor(buy_fill={"qty": 100.0, "sol": 0.09, "src": "chain"})
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.05, "first", "", 80.0))     # the "winner" position
    first = t.positions["MINT1"]
    first_qty, first_usd = first.qty, first.usd_in
    t.executor = ex
    run(t._open(make_tok(), 0.1, "second", "", 80.0))    # live fill must merge
    pos = t.positions["MINT1"]
    assert abs(pos.qty - (first_qty + 100.0)) < 1e-9
    assert abs(pos.usd_in - (first_usd + 7.2)) < 1e-9
    assert len(t.positions) == 1                         # merged, not orphaned


def test_breaker_fails_closed_without_sol_price(cfg):
    class Executor:
        pass

    live = Trader(cfg, cfg.data_dir, executor=Executor())
    assert live.breaker(0.0) == "sol price unavailable"
    assert live.breaker_status(0.0) == "sol price unavailable"
    paper = Trader(cfg, cfg.data_dir)
    assert paper.breaker(0.0) is None                    # advisory in paper
    assert paper.live_breaker_status(0.0) == "sol price unavailable"


def test_copy_lane_respects_reentry_cooldown(cfg):
    tok = make_tok(price=0.081)

    async def resolve(_mint):
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    run(t.on_wallet_event(buy_ev(), 80.0))
    assert "MINT1" in t.positions
    run(t.close("MINT1", 0.02, "stop-loss", 80.0))
    run(t.on_wallet_event(buy_ev(), 80.0))               # leader re-buys — we don't
    assert "MINT1" not in t.positions
    t.recently_closed["MINT1"] = time.time() - REENTRY_COOLDOWN_S - 1
    run(t.on_wallet_event(buy_ev(), 80.0))               # cooldown aged out
    assert "MINT1" in t.positions


def test_copy_rejects_unverified_authorities(cfg):
    tok = make_tok(price=0.081)
    tok.mint_renounced = None                            # RPC read failed

    async def resolve(_mint):
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    run(t.on_wallet_event(buy_ev(), 80.0))
    assert not t.positions


def test_live_open_blocked_when_authorities_unknown(cfg):
    ex = FillExecutor(buy_fill={"qty": 100.0, "sol": 0.09, "src": "chain"})
    t = Trader(cfg, cfg.data_dir, executor=ex)
    tok = make_tok()
    tok.freeze_renounced = None
    run(t.open(tok, 0.1, "test", "", 80.0))
    assert not ex.buys                                   # never reached the swap
    assert not t.positions


def test_score_unknowns_stay_low_and_never_green(cfg):
    tok = Token(mint="M", symbol="T", price_usd=1.0, liquidity_usd=50_000,
                vol_m5=10_000, vol_h1=20_000, buys_m5=30, sells_m5=10,
                chg_m5=5.0)                              # nothing verified
    safety.score(tok, cfg)
    assert tok.safety <= 25.0
    assert tok.verdict != "🟢"


def test_green_requires_affirmative_onchain_evidence(cfg):
    def strong_tok(**kw):
        return Token(mint="M", symbol="T", price_usd=1.0,
                     liquidity_usd=120_000, vol_m5=10_000, vol_h1=20_000,
                     buys_m5=30, sells_m5=10, chg_m5=5.0, top10_pct=10.0,
                     rug_score=0, roundtrip_pct=98.0, mint_renounced=True,
                     freeze_renounced=True, sources={"a", "b", "c"}, **kw)

    tok = strong_tok()
    safety.score(tok, cfg)
    assert tok.verdict == "🟢"
    for hole in ({"mint_renounced": None}, {"freeze_renounced": None},
                 {"roundtrip_pct": None}):
        tok = strong_tok()
        for k, v in hole.items():
            setattr(tok, k, v)
        safety.score(tok, cfg)
        assert tok.verdict != "🟢", hole


class _KP:
    def pubkey(self):
        return "MYWALLET"


class _Rpc:
    def __init__(self, tx):
        self.tx = tx

    async def transaction(self, _sig):
        return self.tx


def _tx(pre_sol, post_sol, pre_tok, post_tok, fee=5_000_000):
    return {
        "blockTime": 1000.0,
        "meta": {
            "err": None, "fee": fee,
            "preBalances": [pre_sol, 0], "postBalances": [post_sol, 0],
            "preTokenBalances": [{"owner": "MYWALLET", "mint": "MEME",
                                  "uiTokenAmount": {
                                      "uiAmount": pre_tok,
                                      "amount": str(int(pre_tok * 1_000_000))}}],
            "postTokenBalances": [{"owner": "MYWALLET", "mint": "MEME",
                                   "uiTokenAmount": {
                                       "uiAmount": post_tok,
                                       "amount": str(int(post_tok * 1_000_000))}}],
        },
        "transaction": {"message": {"accountKeys": [
            {"pubkey": "MYWALLET"}, {"pubkey": "POOL"}]}},
    }


def test_fill_includes_our_tx_fee_in_cost_and_proceeds(cfg):
    from memehound.live import LiveExecutor

    # BUY: wallet lost 0.100 SOL total (0.095 swap + 0.005 fee) for 100 MEME
    ex = LiveExecutor(cfg, _Rpc(_tx(1_000_000_000, 900_000_000, 0, 100)), _KP())
    fill = run(ex._fill("sig", "MEME", "BUY"))
    assert fill["src"] == "chain"
    assert abs(fill["sol"] - 0.1) < 1e-9        # fee is part of OUR cost
    assert abs(fill["qty"] - 100.0) < 1e-9

    # SELL: wallet gained 0.195 SOL net after the 0.005 fee for 100 MEME
    ex = LiveExecutor(cfg, _Rpc(_tx(900_000_000, 1_095_000_000, 100, 0)), _KP())
    fill = run(ex._fill("sig", "MEME", "SELL"))
    assert abs(fill["sol"] - 0.195) < 1e-9      # fee reduces OUR proceeds
    assert abs(fill["qty"] - 100.0) < 1e-9


def test_concurrent_opens_on_different_mints_respect_position_cap(cfg):
    cfg._d["copy"]["max_open_positions"] = 1
    t = Trader(cfg, cfg.data_dir)

    async def race():
        await asyncio.gather(t.open(make_tok("MINT1"), 0.1, "a", "L1", 80.0),
                             t.open(make_tok("MINT2"), 0.1, "b", "L2", 80.0))
    run(race())
    assert len(t.positions) == 1           # cap held even across mints


def test_concurrent_opens_cannot_overspend_daily_budget(cfg):
    cfg._d["copy"]["paper_daily_sol_budget"] = 0.15
    t = Trader(cfg, cfg.data_dir)

    async def race():
        await asyncio.gather(t.open(make_tok("MINT1"), 0.1, "a", "L1", 80.0),
                             t.open(make_tok("MINT2"), 0.1, "b", "L2", 80.0))
    run(race())
    assert t.day_spent_sol <= 0.15 + 1e-9  # second entry clamped, not stacked


def test_liquidity_rug_exit_fires_with_conviction_disabled(cfg):
    cfg._d["exits"]["conviction"] = False
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    t.positions["MINT1"].entry_liq = 50_000
    drained = make_tok()
    drained.liquidity_usd = 20_000          # pool lost 60% since entry
    run(t.tick("MINT1", 1.0, drained, 80.0))
    assert "MINT1" not in t.positions
    assert t.closed[-1].exit_reason == "liquidity-rug"


def test_early_quarter_banks_midsize_winners(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    qty0 = t.positions["MINT1"].qty
    run(t.tick("MINT1", 1.5, make_tok(price=1.5), 80.0))     # +50% peak
    pos = t.positions["MINT1"]
    assert pos.took_early and not pos.took_profit
    assert abs(pos.qty - qty0 * 0.75) < 1e-9                 # quarter banked
    run(t.tick("MINT1", 1.55, make_tok(price=1.55), 80.0))   # fires only once
    assert abs(t.positions["MINT1"].qty - qty0 * 0.75) < 1e-9
    run(t.tick("MINT1", 2.2, make_tok(price=2.2), 80.0))     # +120%: half rung
    assert t.positions["MINT1"].took_profit


def test_conviction_fade_never_sells_red(cfg, monkeypatch):
    from memehound.conviction import Verdict

    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    qty0 = t.positions["MINT1"].qty
    monkeypatch.setattr(t.conviction, "evaluate",
                        lambda *a, **k: Verdict(20.0, "half", 0.9, "fading"))
    run(t.tick("MINT1", 0.9, make_tok(price=0.9), 80.0))     # -10%: red
    assert abs(t.positions["MINT1"].qty - qty0) < 1e-9       # no red fade
    run(t.tick("MINT1", 1.2, make_tok(price=1.2), 80.0))     # +20%: allowed
    assert t.positions["MINT1"].qty < qty0                   # profit fade ok
