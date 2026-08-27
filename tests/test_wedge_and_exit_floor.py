"""The wedged book, the unreachable retry, and the sale that costs more than
it returns.

Measured on the live book 2026-08-11 (40 seats, 26 convergence + 14 copy, no
buy in 3h, 382 `no-evictable-slot` refusals):

  * 30 of 40 positions had ONE distinct price across every sample since the
    daemon came up.  Jupiter `/price/v3` returned those same figures to the
    last digit on a read-only check, with `blockId` up to ~10 days stale and
    no `priceChange24h` field at all.  The pools have stopped trading.  Every
    judgment exit in `_exit_ladder` is a function of price, so on a price
    that cannot move, no exit can ever fire.
  * one position sat 11h on a `paper_exit_pending` stop-loss whose `retry_at`
    had passed, because the retry lives inside `_exit_ladder` and a price-less
    position `continue`s before ever reaching it.
  * 3 of the first 20 fee-bearing closes returned less gross than the fee they
    paid; one sold 10 lamports of a coin to pay 105,000.

Every test here runs the REAL `_paper_exit_quote` (module marker) against a
stubbed router, so the exit actually prices through the production path
instead of conftest's simulated fill.
"""
import asyncio
import json
import os
import time

import pytest

from memehound.models import Token
from memehound.trader import Trader


MINT = "STALLED1111111111111111111111111111111111111"
pytestmark = pytest.mark.real_paper_exit_quote

# lamports returned per raw token unit: 6 decimals at $1.00 with SOL at $80
#   raw/1e6 tokens * $1 / $80 per SOL * 1e9 lamports per SOL == raw * 12.5
OUT_PER_RAW = 12.5


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        coro)


@pytest.fixture(autouse=True)
def routed_jupiter(monkeypatch):
    """A router that always answers, so closes price through the real quote.

    `out_per_raw[0]` is the knob: the fee-floor tests turn the proceeds down
    until the sale cannot pay for itself.
    """
    out_per_raw = [OUT_PER_RAW]

    async def jup(in_mint, out_mint, raw, _slippage=250, **kwargs):
        outcome = kwargs.get("outcome")
        if outcome is not None:
            outcome["kind"] = "ok"
        return {"inAmount": str(int(raw)),
                "outAmount": str(max(1, int(raw * out_per_raw[0]))),
                "priceImpactPct": "0.01", "contextSlot": 1,
                "routePlan": [{"swapInfo": {"label": "Raydium"}}]}

    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)
    return out_per_raw


class SpyAudit:
    """The real audit sink is a file; the rows are what the tests care about."""

    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


def live_config(cfg):
    """The owner's live exit doctrine: no clock, sell on evidence only."""
    cfg._d["exits"]["max_hold_min"] = 0
    cfg._d["exits"]["slow_max_hold_h"] = 0
    return cfg


def token(price=1.0, liquidity=250_000.0):
    return Token(mint=MINT, symbol="STALL", price_usd=price,
                 liquidity_usd=liquidity, vol_m5=10_000, score=80, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True,
                 seen_at=time.time())


def opened(cfg, reason="convergence"):
    t = Trader(live_config(cfg), cfg.data_dir, audit=SpyAudit())
    assert run(t.open(token(), 0.1, reason, "", 80.0))
    return t


def ledger(t):
    path = os.path.join(t.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def closes(t):
    return [r for r in ledger(t) if r.get("kind") == "close"]


def audited(t, action):
    return [r for r in t.audit.rows if r.get("action") == action]


def scan(t, pos, price, now, tok=None):
    """One sweep of the real ladder at an explicit clock reading."""
    run(t._exit_ladder(MINT, pos, tok, price, 80.0, now))


# --------------------------------------------------------------- defect 1
# A price that cannot move is a market that has stopped, not a coin we are
# waiting on.  The old 6h max-hold clock was recycling these seats; it was
# removed 2026-08-09 on purpose and must not come back.


def test_a_position_whose_market_stopped_is_released(cfg):
    """The wedge itself: entry price, frozen forever, seat never returns."""
    t = opened(cfg)
    pos = t.positions[MINT]
    frozen = pos.entry_price          # pnl 0: no stop, no rung, no trail
    now = pos.opened

    for _ in range(24 * 20):          # 24h of 3-minute sweeps
        now += 180.0
        scan(t, pos, frozen, now)
        if MINT not in t.positions:
            break

    assert MINT not in t.positions, (
        "a coin with no trades for a full day still holds its seat: every "
        "exit rule reads a price that cannot change")
    assert closes(t)[-1]["reason"] == "market-stalled"


def test_a_coin_that_still_trades_keeps_its_seat_no_matter_how_old(cfg):
    """The guard against a clock in disguise: same age, price still moves."""
    t = opened(cfg)
    pos = t.positions[MINT]
    now = pos.opened

    for i in range(24 * 20):
        now += 180.0
        # a real tape: small moves, never near the stop or the first rung
        scan(t, pos, pos.entry_price * (1.0 + 0.001 * (i % 9)), now)

    assert MINT in t.positions, (
        "a position that keeps printing new prices was closed on elapsed "
        "time — that is the max-hold clock the owner removed")


def test_the_stop_loss_still_outranks_a_stalled_market(cfg):
    """Ladder order is unchanged: sharper evidence books first."""
    t = opened(cfg)
    pos = t.positions[MINT]
    now = pos.opened
    frozen = pos.entry_price * 0.5    # -50%, past the -35% default stop

    for _ in range(24 * 20):
        now += 180.0
        scan(t, pos, frozen, now)
        if MINT not in t.positions:
            break

    assert MINT not in t.positions
    assert closes(t)[-1]["reason"] == "stop-loss"


def test_operator_hold_survives_a_stalled_market(cfg):
    """HOLD stands every judgment exit down. A new one is no exception."""
    t = opened(cfg)
    pos = t.positions[MINT]
    pos.hold = True
    now = pos.opened

    for _ in range(24 * 20):
        now += 180.0
        scan(t, pos, pos.entry_price, now)

    assert MINT in t.positions


def test_one_stale_reading_is_not_a_stalled_market(cfg):
    """Two samples a day apart prove nothing about what we were watching."""
    t = opened(cfg)
    pos = t.positions[MINT]
    now = pos.opened

    for _ in range(6):                # 8h apart: we were not observing
        now += 8 * 3600.0
        scan(t, pos, pos.entry_price, now)

    assert MINT in t.positions, (
        "a handful of far-apart samples was read as a proven no-trade window")


def test_an_observation_gap_restarts_the_proven_window(cfg):
    """Downtime is our blindness, not the market's silence."""
    t = opened(cfg)
    pos = t.positions[MINT]
    now = pos.opened

    for _ in range(4 * 20):           # 4h of watching
        now += 180.0
        scan(t, pos, pos.entry_price, now)
    assert MINT in t.positions
    now += 30 * 3600.0                # 30h dark
    for _ in range(4 * 20):           # 4h of watching again
        now += 180.0
        scan(t, pos, pos.entry_price, now)

    assert MINT in t.positions, (
        "a 30h blind gap was credited as observed no-trade time")


def test_a_dark_feed_is_not_credited_as_market_silence(cfg):
    """The window has to be time we WATCHED, not time we were blind for.

    The walk rejects gaps BETWEEN samples, but the stretch between the newest
    sample and now is a gap it cannot see from the inside. A position whose
    feed died would otherwise have its own darkness handed to it as proof
    that nobody traded.
    """
    t = opened(cfg)
    pos = t.positions[MINT]
    now = pos.opened
    for _ in range(4 * 20):           # 4h genuinely observed, price frozen
        now += 180.0
        scan(t, pos, pos.entry_price, now)

    dark = now + 20 * 3600.0          # the feed dies; we record nothing
    stalled, _stall_h, _n = t._market_stalled(pos, dark)

    assert not stalled, (
        "20h in which we observed nothing was counted as a proven no-trade "
        "window")


def test_a_freed_seat_is_visible_in_the_audit(cfg):
    """The owner has to be able to see the mechanism working."""
    t = opened(cfg)
    pos = t.positions[MINT]
    now = pos.opened
    for _ in range(24 * 20):
        now += 180.0
        scan(t, pos, pos.entry_price, now)
        if MINT not in t.positions:
            break

    stalled = audited(t, "market-stalled")
    assert stalled, "no audit row explains why the seat was freed"
    assert stalled[0]["evidence"]["stall_h"] >= 12.0
    assert stalled[0]["evidence"]["samples"] > 1


# --------------------------------------------------------------- defect 2
# The pending-exit retry lives inside `_exit_ladder`; a position with no price
# `continue`s before reaching it, so the retry it is waiting for never comes.


def pending_stop(pos, trigger=0.8, ago=3600.0):
    now = time.time()
    pos.evidence["paper_exit_pending"] = {
        "reason": "stop-loss", "fraction": 1.0, "trigger_price": trigger,
        "trigger_src": "", "outcome": "unknown", "detail": "client_error",
        "attempts": 2, "first_at": now - ago, "last_at": now - ago,
        "retry_at": now - 60.0, "retry_exhausted": False,
        "last_alert_at": now - ago}
    return pos


def spy_on_close(monkeypatch):
    seen = []
    original = Trader.close

    async def close(self, mint, price, why, sol_price, fraction=1.0, **kw):
        seen.append({"mint": mint, "price": price, "why": why,
                     "retry": kw.get("_pending_retry", False)})
        return await original(self, mint, price, why, sol_price, fraction,
                              **kw)

    monkeypatch.setattr(Trader, "close", close)
    return seen


def test_a_priceless_position_still_gets_its_pending_retry(cfg, monkeypatch):
    """The live position that sat 10.5h on a stop-loss it never re-tried."""
    t = opened(cfg)
    pending_stop(t.positions[MINT])
    seen = spy_on_close(monkeypatch)

    run(t.refresh({}, {}, 80.0))      # no price for this mint anywhere

    assert seen, ("a position with no price never reached its due retry: the "
                  "retry lives behind the `continue` that skips the ladder")
    assert seen[0]["retry"] is True


def test_the_retry_uses_the_stored_trigger_price_never_an_invented_one(
        cfg, monkeypatch):
    """A retry must re-offer the decision's own price, not a fresh guess."""
    t = opened(cfg)
    pending_stop(t.positions[MINT], trigger=0.8)
    seen = spy_on_close(monkeypatch)

    run(t.refresh({}, {}, 80.0))

    assert seen and seen[0]["price"] == 0.8


def test_a_feed_outage_still_never_books_a_write_off(cfg, monkeypatch):
    """The reaper's 3-way verdict is the thing this must not break."""
    t = opened(cfg)
    pos = t.positions[MINT]
    pos.opened = time.time() - 7200.0
    t.last_price_at[MINT] = time.time() - 7200.0

    async def unreachable(_self, _mint, _qty, _decimals, _sol_price):
        return "unknown", 0.0

    monkeypatch.setattr(Trader, "_probe_exit_route", unreachable)
    run(t.refresh({}, {}, 80.0))

    assert MINT in t.positions, "a Jupiter outage booked a fake -100%"
    assert audited(t, "reaper_deferred")


def test_a_verified_dead_route_still_writes_the_position_off(cfg, monkeypatch):
    t = opened(cfg)
    pos = t.positions[MINT]
    pos.opened = time.time() - 7200.0
    t.last_price_at[MINT] = time.time() - 7200.0

    async def gone(_self, _mint, _qty, _decimals, _sol_price):
        return "dead", 0.0

    monkeypatch.setattr(Trader, "_probe_exit_route", gone)
    run(t.refresh({}, {}, 80.0))

    assert MINT not in t.positions
    assert closes(t)[-1]["reason"] == "dead-token"


def test_a_live_route_still_runs_the_full_ladder(cfg, monkeypatch):
    """`alive` with a price must still reach every exit rule."""
    t = opened(cfg)
    pos = t.positions[MINT]
    pos.opened = time.time() - 7200.0
    t.last_price_at[MINT] = time.time() - 7200.0

    async def alive(_self, _mint, _qty, _decimals, _sol_price):
        return "alive", pos.entry_price * 0.4      # far past the stop

    monkeypatch.setattr(Trader, "_probe_exit_route", alive)
    run(t.refresh({}, {}, 80.0))

    assert MINT not in t.positions
    assert closes(t)[-1]["reason"] == "stop-loss"


# --------------------------------------------------------------- defect 3
# A sale whose gross proceeds are below its own network fee destroys value.
# The floor is expressed against the fee on the quote, never a lamport
# constant, because the fee constant is being reduced separately.


def fees_on(cfg, base=5_000, priority=100_000):
    cfg._d["fees"]["paper_network_fees"] = True
    cfg._d["fees"]["paper_base_fee_lamports"] = base
    cfg._d["fees"]["paper_priority_fee_fallback_lamports"] = priority
    return cfg


def test_a_full_exit_that_cannot_pay_its_own_fee_is_not_sold(
        cfg, routed_jupiter):
    """Rampage: 10 lamports of gross, 105,000 lamports of fee."""
    fees_on(cfg)
    t = opened(cfg)
    routed_jupiter[0] = 1e-9          # the whole stack quotes ~1 lamport

    assert run(t.close(MINT, 1.0, "trailing-stop", 80.0)) is True

    assert MINT not in t.positions, "the seat must still be released"
    row = closes(t)[-1]
    assert row["exit_quote"].get("below_fee_floor") is True
    assert row["price"] == 0.0
    # the fee is the only thing this sale would have destroyed: don't pay it
    assert t.day_realized_usd == pytest.approx(-t.closed[-1].usd_in, rel=1e-6)
    assert audited(t, "exit-below-fee-floor")


def test_the_floor_is_the_fee_on_the_quote_not_a_lamport_constant(
        cfg, routed_jupiter):
    """Same gross, smaller fee: the sale becomes worth making."""
    fees_on(cfg, base=1_000, priority=2_000)      # 3,000 lamport fee
    t = opened(cfg)
    routed_jupiter[0] = 0.5           # gross well above 3,000 lamports

    assert run(t.close(MINT, 1.0, "trailing-stop", 80.0)) is True

    row = closes(t)[-1]
    assert not row["exit_quote"].get("below_fee_floor")
    assert row["price"] > 0


def test_a_partial_exit_below_the_floor_keeps_the_whole_position(
        cfg, routed_jupiter):
    """Never pay a fee to move dust off a position that stays open."""
    fees_on(cfg)
    t = opened(cfg)
    qty = t.positions[MINT].qty
    routed_jupiter[0] = 1e-9

    assert run(t.close(MINT, 1.0, "take-profit-half", 80.0, 0.5)) is False

    assert MINT in t.positions
    assert t.positions[MINT].qty == qty


def test_a_healthy_exit_is_untouched_by_the_floor(cfg, routed_jupiter):
    fees_on(cfg)
    t = opened(cfg)
    routed_jupiter[0] = OUT_PER_RAW

    assert run(t.close(MINT, 1.0, "trailing-stop", 80.0)) is True
    row = closes(t)[-1]
    assert not row["exit_quote"].get("below_fee_floor")
    assert row["price"] > 0


def test_a_bag_trail_below_the_floor_pays_no_fee(cfg, routed_jupiter):
    """All three live value-destroying closes were micro-bag trails."""
    fees_on(cfg)
    t = opened(cfg)
    run(t.close(MINT, 1.0, "manual-all", 80.0))
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "STALL", "qty": 1.0, "qty_raw": 1_000_000,
        "entry_price": 1.0, "keep_px": 1.0, "peak": 1.0, "last_px": 1.0,
        "last_px_t": time.time(), "t": time.time(), "from": "test",
        "kind": "micro", "decimals": 6}
    before = t.bag_realized_total
    routed_jupiter[0] = 1e-9

    assert run(t._close_micro_bag(MINT, 1.0, "micro-bag-trail", 80.0)) is True

    assert MINT not in t.micro_bags, "the bag must still leave the book"
    # the fee was the only thing destroyed here; it must not be charged
    assert t.bag_realized_total == pytest.approx(before - 1.0, abs=1e-6)


def test_a_partial_bag_trail_below_the_floor_keeps_every_unit(
        cfg, routed_jupiter):
    """A trail that shaves a slice off a bag must not pay to move dust."""
    fees_on(cfg)
    t = opened(cfg)
    run(t.close(MINT, 1.0, "manual-all", 80.0))
    t.micro_bags[MINT] = {
        "mint": MINT, "symbol": "STALL", "qty": 1.0, "qty_raw": 1_000_000,
        "entry_price": 1.0, "keep_px": 1.0, "peak": 1.0, "last_px": 1.0,
        "last_px_t": time.time(), "t": time.time(), "from": "test",
        "kind": "micro", "decimals": 6}
    before = t.bag_realized_total
    routed_jupiter[0] = 1e-9

    assert run(t.close_micro_bag_fraction(
        MINT, 1.0, "micro-bag-trail", 0.5, sol_price=80.0)) is False

    assert t.micro_bags[MINT]["qty_raw"] == 1_000_000, "units left the bag"
    assert t.bag_realized_total == before, "a refused sale still cost money"


def test_a_position_that_can_never_clear_its_fee_does_not_become_immortal(
        cfg, routed_jupiter):
    """Defect 1's disease must not be reintroduced by defect 3's cure."""
    fees_on(cfg)
    t = opened(cfg)
    routed_jupiter[0] = 1e-9
    pos = t.positions[MINT]
    now = pos.opened

    for _ in range(24 * 20):
        now += 180.0
        scan(t, pos, pos.entry_price, now)
        if MINT not in t.positions:
            break

    assert MINT not in t.positions, (
        "a bag that can never be sold profitably kept its seat forever")
