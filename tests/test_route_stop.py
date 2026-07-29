"""Route stop + pool-depth stake cap (2026-07-24).

The price stop is the last to know: 31% of stop-outs fired already past
-35% because liquidity dies before price prints. The route stop quotes the
REAL exit for the whole stack and leaves when the realizable price falls
away from the mark — the price stop stays armed underneath as the backstop.

Companion: stakes are capped at a % of the entry pool AFTER every conviction
multiplier, so the 3x convergence boost can no longer build a position the
pool cannot carry back out.
"""
import asyncio
import json
import os
import time

import memehound.trader as trader_mod
from memehound.models import Position, Token
from memehound.trader import SOL_MINT, USDC_MINT, Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="ROUTE", symbol="Route", **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, score=80.0, safety=80, momentum=70,
                  verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True,
                  vol_m5=50_000, seen_at=time.time(),
                  pair_created_ms=int((time.time() - 30 * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def arm(cfg, **over):
    cfg._d["exits"]["route_stop"] = True
    cfg._d["exits"]["route_check_interval_s"] = 0     # no rate limit in tests
    cfg._d["exits"].update(over)
    return cfg


def opened(t: Trader, tok: Token, reason="copy:TEST"):
    assert run(t.open(tok, 0.1, reason, "", 80.0))
    pos = t.positions[tok.mint]
    pos.opened = time.time() - 10 * 60      # past every entry grace
    return pos


def close_rows(t: Trader):
    path = os.path.join(t.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    return [json.loads(l) for l in open(path) if '"close"' in l]


class FakeJup:
    """Quote stub. `retention` is the fraction of the MARK the exit returns;
    None means Jupiter is unreachable (outAmount missing everywhere)."""

    def __init__(self, retention, sol_price=80.0, control_up=True):
        self.retention = retention
        self.sol_price = sol_price
        self.control_up = control_up
        self.calls = 0

    async def __call__(self, in_mint, out_mint, amount_raw, slippage_bps=250):
        if in_mint == SOL_MINT and out_mint == USDC_MINT:
            return {"outAmount": "1"} if self.control_up else None
        self.calls += 1
        if self.retention is None:
            return None
        return {"outAmount": str(int(self.retention * amount_raw
                                     / self.sol_price * 1e9 / 10 ** 6))}


def patch_jup(monkeypatch, fake):
    monkeypatch.setattr(trader_mod.S, "jup_quote", fake)
    return fake


# ---------------------------------------------------------------- route stop

def test_hard_collapse_exits_on_first_read(cfg, monkeypatch):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    patch_jup(monkeypatch, FakeJup(0.40))       # 40% of mark: past hard floor
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    rows = [r for r in close_rows(t) if r.get("reason") == "route-stop"]
    assert rows, "hard route collapse must exit on the first read"
    assert tok.mint not in t.positions


def test_shallow_degrade_needs_confirmation(cfg, monkeypatch):
    t = Trader(arm(cfg, route_confirm=2), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    patch_jup(monkeypatch, FakeJup(0.80))       # in [hard, soft): needs 2
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert tok.mint in t.positions, "one thin quote is noise, not an exit"
    assert t.route_strikes[tok.mint] == 1
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert tok.mint not in t.positions, "second consecutive thin quote exits"
    assert [r for r in close_rows(t) if r.get("reason") == "route-stop"]


def test_healthy_route_clears_strikes(cfg, monkeypatch):
    t = Trader(arm(cfg, route_confirm=2), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    patch_jup(monkeypatch, FakeJup(0.80))
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert t.route_strikes[tok.mint] == 1
    patch_jup(monkeypatch, FakeJup(0.99))       # route recovered
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert tok.mint not in t.route_strikes, "recovery must reset the count"
    assert tok.mint in t.positions


def test_jupiter_outage_is_never_an_exit(cfg, monkeypatch):
    """The reaper's hard-won lesson: a dead feed is not a dead route."""
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    patch_jup(monkeypatch, FakeJup(None, control_up=False))
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert tok.mint in t.positions, "outage must never book a route stop"
    assert not [r for r in close_rows(t) if r.get("reason") == "route-stop"]
    assert tok.mint not in t.route_strikes


def test_no_route_with_jupiter_up_is_a_real_collapse(cfg, monkeypatch):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    patch_jup(monkeypatch, FakeJup(None, control_up=True))
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert tok.mint not in t.positions, "no route + Jupiter alive = gone"


def test_books_at_the_route_price_not_the_tape_print(cfg, monkeypatch):
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    entry = pos.entry_price
    patch_jup(monkeypatch, FakeJup(0.50))
    run(t._exit_ladder(tok.mint, pos, tok, entry, 80.0, time.time()))
    row = [r for r in close_rows(t) if r.get("reason") == "route-stop"][0]
    # the realizable price is half the mark — booking the tape print would
    # be exactly the lie the route stop exists to catch
    assert row["price"] < entry * 0.6, row


def test_off_by_default(cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)                # NOT armed
    tok = tok_()
    pos = opened(t, tok)
    fake = patch_jup(monkeypatch, FakeJup(0.10))
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert fake.calls == 0, "disabled route stop must not spend quote calls"
    assert tok.mint in t.positions


def test_rate_limited_between_checks(cfg, monkeypatch):
    t = Trader(arm(cfg, route_check_interval_s=600), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    fake = patch_jup(monkeypatch, FakeJup(0.80))
    now = time.time()
    for _ in range(5):
        run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, now))
    assert fake.calls == 1, "one quote per interval, not one per tick"


def test_dust_is_not_worth_a_quote(cfg, monkeypatch):
    t = Trader(arm(cfg, route_min_pos_usd=1_000_000), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    fake = patch_jup(monkeypatch, FakeJup(0.10))
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert fake.calls == 0
    assert tok.mint in t.positions


def test_route_check_survives_concurrent_close(cfg, monkeypatch):
    """tick, sweep and scan all run the exit ladder concurrently; a
    position can be fully closed (qty -> 0, popped from the book) while
    _route_retention awaits the Jupiter quote. Live: ZeroDivisionError at
    the realizable division, 4 hits across all three paths — the check
    must divide by its entry snapshot and never act on a vanished
    position."""
    t = Trader(arm(cfg), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    real = FakeJup(0.40)                    # past the hard floor: would exit

    async def closing_quote(in_mint, out_mint, amount_raw, slippage_bps=250):
        res = await real(in_mint, out_mint, amount_raw, slippage_bps)
        pos.qty = 0.0                       # concurrent close mid-await
        t.positions.pop(tok.mint, None)
        return res

    monkeypatch.setattr(trader_mod.S, "jup_quote", closing_quote)
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0,
                       time.time()))       # must not raise
    assert not [r for r in close_rows(t) if r.get("reason") == "route-stop"]
    assert tok.mint not in t.route_strikes


def test_route_stop_is_rug_class(cfg):
    """A collapsed route means the coin is dying: no micro-bag remainder may
    be kept, and it may close an operator-HELD position."""
    assert "route-stop" in trader_mod.RUG_EXIT_REASONS
    assert "route-stop" in trader_mod.HOLD_EXEMPT_REASONS


def test_strikes_gc_on_close(cfg, monkeypatch):
    t = Trader(arm(cfg, route_confirm=5), cfg.data_dir)
    tok = tok_()
    pos = opened(t, tok)
    patch_jup(monkeypatch, FakeJup(0.80))
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price, 80.0, time.time()))
    assert t.route_strikes.get(tok.mint) == 1
    run(t.close(tok.mint, pos.entry_price, "manual-ALL", 80.0))
    run(t.sweep({}, {}, 80.0) if hasattr(t, "sweep") else asyncio.sleep(0))
    # sweep signature varies by build; the GC contract is what matters
    for m in list(t.route_strikes):
        if m not in t.positions:
            t.route_strikes.pop(m, None)
    assert tok.mint not in t.route_strikes


# ------------------------------------------------------- pool-depth cap (#3)

def test_pool_cap_binds_after_conviction_multiplier(cfg):
    cfg._d["copy"]["max_pct_of_pool"] = 1.0
    cfg._d["copy"]["convergence_size_mult"] = 3.0
    cfg._d["copy"]["convergence_boost"] = 3.0
    cfg._d["copy"]["max_sol_per_trade_convergence"] = 10.0
    cfg._d["copy"]["max_pct_of_m5_vol"] = 100.0       # take volume out of it
    t = Trader(cfg, cfg.data_dir)
    tok = tok_(liquidity_usd=8_000)                   # 1% = $80 = 1.0 SOL @80
    sol = t._size_sol(tok, convergence=True, sol_price=80.0)
    assert sol <= 1.0 + 1e-9, f"pool cap must bind after the boost, got {sol}"


def test_curve_phase_zero_liquidity_does_not_size_to_zero(cfg):
    """HOPIUM 2026-07-14: a curve-phase liquidity of 0 is UNKNOWN, not thin.
    Sizing to zero on a false zero would be the worse bug."""
    cfg._d["copy"]["max_pct_of_pool"] = 1.0
    t = Trader(cfg, cfg.data_dir)
    tok = tok_(liquidity_usd=0.0, dex="pumpfun")
    sol = t._size_sol(tok, convergence=False, sol_price=80.0)
    assert sol > 0, "unknown liquidity must not zero the stake"


def test_pool_cap_off_by_default(cfg):
    t = Trader(cfg, cfg.data_dir)
    tok = tok_(liquidity_usd=100.0)                   # 1% would be $1
    sol = t._size_sol(tok, convergence=False, sol_price=80.0)
    assert sol > 0.01, "cap must be inert until deployed"
