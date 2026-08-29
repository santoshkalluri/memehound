"""Bag fast feed (2026-08-05, owner: "put the bags on 2 seconds feed").

A bag is the position's own money with the position's 40%-off-peak trail
still running on it, but it was the only held size priced by SWEEP alone —
the 45s scan when Jupiter's batch API indexed the coin, the 10-minute route
probe when it did not. A trail on a 10-minute price is not a trail.

Bags above `exits.bag_fast_feed_min_usd` now join the position price path:
pool WSS subscription, tick-loop re-price, trail judged on the fresh print
in the SAME pass. Under test: value tiering and automatic promotion, the
position tier's absolute priority over bags, the same-pass trail, the byte
governor shedding bags first, route-dead exclusion, and knob-off = legacy.

Byte math behind the design (measured on the live node 2026-08-05, 7-min
window): a POSITION pool sub streams 91.1 MB/day; a BAG pool sub streams
0.0-1.1 MB/day. The bag tier is ~1/90th the bytes of the position tier.
"""
import asyncio
import time

import pytest

from memehound.app import POOL_POSITION_SUBS, App
from memehound.feeds import PoolFeedGovernor
from memehound.models import Position

BAG = "BAGFAST1111111111111111111111111111111111111"
BAG2 = "BAGFAST2222222222222222222222222222222222222"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


class FakeFeed:
    """The WsFeed surface _sync_pool_subs touches."""

    def __init__(self, max_subs=POOL_POSITION_SUBS):
        self.max_subs = max_subs
        self.wanted = set()
        self.priority = {}
        self.bytes_in = 0

    def want(self, pair, priority=100):
        self.wanted.add(pair)
        self.priority[pair] = priority

    def unwant(self, pair):
        self.wanted.discard(pair)
        self.priority.pop(pair, None)

    def window(self):
        """What the feed would actually subscribe: best max_subs wanted."""
        return set(sorted(self.wanted,
                          key=lambda p: (self.priority.get(p, 100), p)
                          )[: self.max_subs])


def arm(cfg, min_usd=2.0, cap=24):
    cfg._d["exits"]["bag_fast_feed_min_usd"] = min_usd
    cfg._d["exits"]["bag_fast_feed_max_subs"] = cap
    return cfg


def app_with(cfg, feed=None):
    app = App(cfg)
    app.sol = 80.0
    app.poolfeed = feed if feed is not None else FakeFeed()
    return app


def add_bag(app, mint, qty=100.0, px=0.05, pair="POOL-" + BAG[:6],
            route="alive"):
    app.trader.micro_bags[mint] = {
        "mint": mint, "symbol": "BAGGY", "qty": qty, "entry_price": px,
        "keep_px": px, "peak": px, "last_px": px, "last_px_t": time.time(),
        "t": time.time(), "from": "test", "kind": "micro", "decimals": 6,
        "pair_address": pair, "route": route, "probe_t": 0.0}
    return app.trader.micro_bags[mint]


def add_position(app, mint, pair, qty=10.0, px=1.0):
    app.trader.positions[mint] = Position(
        mint=mint, symbol="POS", qty=qty, entry_price=px, opened=time.time(),
        pair_address=pair, sol_in=0.1, usd_in=qty * px, reason="test")
    app.prices[mint] = px


def bag_closes(trader):
    """Bag closes are journal rows, not `closed` entries — read them off the
    trader's own log line, which carries the reason."""
    seen = []
    trader.log = lambda msg: seen.append(str(msg))
    return seen


# --------------------------------------------------------- value tiering

def test_bag_tier_takes_only_bags_above_the_line(cfg):
    app = app_with(arm(cfg, min_usd=2.0))
    add_bag(app, BAG, qty=100.0, px=0.05, pair="POOL-RICH")     # $5.00
    add_bag(app, BAG2, qty=100.0, px=0.005, pair="POOL-DUST")   # $0.50
    assert app.bag_fast_tier() == [("POOL-RICH", BAG)]


def test_dust_bag_that_appreciates_is_promoted(cfg):
    """The AFAO case: value-weighted attention has to be re-decided as the
    value moves, or the one bag that 10x'd is the one still on the slow lane."""
    app = app_with(arm(cfg, min_usd=2.0))
    b = add_bag(app, BAG2, qty=100.0, px=0.005, pair="POOL-DUST")  # $0.50
    assert app.bag_fast_tier() == []
    b["last_px"] = 0.05                       # 10x -> $5.00
    assert app.bag_fast_tier() == [("POOL-DUST", BAG2)]
    b["last_px"] = 0.001                      # and back down -> demoted
    assert app.bag_fast_tier() == []


def test_tier_ranks_by_value_and_honours_the_slot_cap(cfg):
    app = app_with(arm(cfg, min_usd=1.0, cap=2))
    for i, qty in enumerate((100.0, 300.0, 200.0)):
        add_bag(app, f"M{i}" + BAG[2:], qty=qty, px=0.05, pair=f"POOL{i}")
    assert [p for p, _ in app.bag_fast_tier()] == ["POOL1", "POOL2"]


def test_route_dead_bags_never_subscribe(cfg):
    """A verified no-route bag has no exit to watch — it belongs on the
    honest 24h clock, not on a paid subscription."""
    app = app_with(arm(cfg))
    add_bag(app, BAG, qty=100.0, px=0.05, pair="POOL-DEAD", route="dead")
    assert app.bag_fast_tier() == []
    app._sync_pool_subs()
    assert app.poolfeed.wanted == set()


def test_bag_with_no_known_pool_is_skipped(cfg):
    app = app_with(arm(cfg))
    add_bag(app, BAG, qty=100.0, px=0.05, pair="")
    assert app.bag_fast_tier() == []


def test_pair_is_learned_from_the_scanner_and_stamped(cfg):
    from memehound.models import Token
    app = app_with(arm(cfg))
    b = add_bag(app, BAG, qty=100.0, px=0.05, pair="")
    app.scanner.tokens[BAG] = Token(mint=BAG, symbol="BAGGY",
                                    pair_address="POOL-FOUND")
    assert app.bag_fast_tier() == [("POOL-FOUND", BAG)]
    assert b["pair_address"] == "POOL-FOUND"   # written back, looked up once


# ------------------------------------------------- positions come first

def test_positions_are_never_shed_for_bags(cfg):
    """Twice as many positions as slots, plus a pile of rich bags: every
    position slot survives and the bag tier is added on top, never carved
    out of it."""
    app = app_with(arm(cfg, min_usd=1.0, cap=5))
    for i in range(POOL_POSITION_SUBS * 2):
        add_position(app, f"P{i:02d}" + BAG[4:], f"PPOOL{i:02d}", qty=10.0)
    for i in range(8):
        add_bag(app, f"B{i:02d}" + BAG[4:], qty=1000.0, px=0.05,
                pair=f"BPOOL{i:02d}")
    app._sync_pool_subs()
    feed = app.poolfeed
    window = feed.window()
    pos_pairs = {p for p in window if p.startswith("PPOOL")}
    bag_pairs = {p for p in window if p.startswith("BPOOL")}
    assert len(pos_pairs) == POOL_POSITION_SUBS   # full position tier kept
    assert len(bag_pairs) == 5                    # cap, added on top
    assert feed.max_subs == POOL_POSITION_SUBS + 5
    # and one layer down: every bag outranks nothing, every position wins
    assert all(feed.priority[p] == 0 for p in pos_pairs)
    assert all(feed.priority[p] == 50 for p in bag_pairs)


def test_position_slots_go_to_the_biggest_positions(cfg):
    """The 12 slots used to go to the alphabetically-first pair addresses
    (the feed's default sort). They go to the money now."""
    app = app_with(arm(cfg, min_usd=0.0))
    for i in range(POOL_POSITION_SUBS + 3):
        add_position(app, f"P{i:02d}" + BAG[4:], f"PPOOL{i:02d}",
                     qty=float(i + 1))         # last is biggest
    app._sync_pool_subs()
    kept = app.poolfeed.window()
    assert "PPOOL14" in kept and "PPOOL00" not in kept


def test_bags_do_not_displace_a_position_that_opens_later(cfg):
    app = app_with(arm(cfg, min_usd=1.0, cap=4))
    for i in range(4):
        add_bag(app, f"B{i:02d}" + BAG[4:], qty=1000.0, px=0.05,
                pair=f"BPOOL{i:02d}")
    app._sync_pool_subs()
    assert len([p for p in app.poolfeed.window() if p.startswith("BPOOL")]) == 4
    for i in range(POOL_POSITION_SUBS):
        add_position(app, f"P{i:02d}" + BAG[4:], f"PPOOL{i:02d}")
    app._sync_pool_subs()
    window = app.poolfeed.window()
    assert len([p for p in window if p.startswith("PPOOL")]) == POOL_POSITION_SUBS
    assert len([p for p in window if p.startswith("BPOOL")]) == 4


# ------------------------------------------------------- byte budget guard

def test_byte_governor_sheds_the_whole_bag_tier_first(cfg, tmp_path):
    """Over the ration, bags go before any position does — the pool budget
    exists for the exits that hold real size."""
    app = app_with(arm(cfg, min_usd=1.0))
    feed = app.poolfeed
    app.poolgov = PoolFeedGovernor(feed, 2400.0,
                                   str(tmp_path / "pool-wss-spent.json"),
                                   app.log)
    add_position(app, "P1" + BAG[2:], "PPOOL1")
    add_bag(app, BAG, qty=1000.0, px=0.05, pair="BPOOL1")
    app._sync_pool_subs()
    assert feed.wanted == {"PPOOL1", "BPOOL1"}
    feed.bytes_in = 2400 * 1_000_000              # blow the day's budget
    app._sync_pool_subs()                         # governor flips to shedding
    app._sync_pool_subs()                         # next pass sees it
    assert "BPOOL1" not in feed.wanted             # bag tier gone
    assert feed.max_subs == POOL_POSITION_SUBS     # no bag slots granted


def test_governor_passes_priority_through(cfg, tmp_path):
    logs = []
    feed = FakeFeed()
    gov = PoolFeedGovernor(feed, 2400.0,
                           str(tmp_path / "pool-wss-spent.json"), logs.append)
    gov.sync({"A": "m1", "B": "m2"}, critical=set(),
             priority={"A": 0, "B": 50})
    assert feed.priority == {"A": 0, "B": 50}


# ---------------------------------------------- the tick, in the same pass

def test_pool_activity_queues_a_bag_mint(cfg):
    app = app_with(arm(cfg))
    add_bag(app, BAG, pair="BPOOL1")
    app.pair_to_mint = {"BPOOL1": BAG}
    app._on_pool_activity("BPOOL1", "sig")
    assert app.poolq.get_nowait() == BAG


def test_pool_activity_ignores_a_mint_we_no_longer_hold(cfg):
    app = app_with(arm(cfg))
    app.pair_to_mint = {"BPOOL1": BAG}          # bag already closed
    app._on_pool_activity("BPOOL1", "sig")
    assert app.poolq.empty()


def test_trail_fires_on_the_tick_price_in_the_same_pass(cfg, monkeypatch):
    """The whole point: the fresh price is fetched and JUDGED in one pass —
    no waiting for the next sweep to notice the bag is 40% off its peak."""
    from memehound import sources as S
    app = app_with(arm(cfg))
    b = add_bag(app, BAG, qty=100.0, px=0.05, pair="BPOOL1")
    b["peak"] = 0.05

    async def fake_prices(mints, **_kwargs):
        return {BAG: 0.029}                      # 42% off peak

    monkeypatch.setattr(S, "jup_prices", fake_prices)
    said = bag_closes(app.trader)
    assert run(app._pool_tick(BAG)) is True
    assert BAG not in app.trader.micro_bags      # closed on THIS tick
    assert any("micro-bag-trail" in m for m in said)


def test_tick_marks_the_peak_without_selling_when_the_bag_runs(cfg,
                                                               monkeypatch):
    from memehound import sources as S
    app = app_with(arm(cfg))
    add_bag(app, BAG, qty=100.0, px=0.05, pair="BPOOL1")

    async def fake_prices(mints, **_kwargs):
        return {BAG: 0.5}                        # 10x, no trail breach

    monkeypatch.setattr(S, "jup_prices", fake_prices)
    run(app._pool_tick(BAG))
    b = app.trader.micro_bags[BAG]
    assert b["peak"] == 0.5 and b["last_px"] == 0.5
    assert time.time() - b["last_px_t"] < 5      # seconds-fresh, not minutes


def test_tick_asks_the_router_when_the_price_api_has_no_row(cfg, monkeypatch):
    """Most bag coins are not in Jupiter's batch index — silence there is
    not a price, and the pool just told us the coin traded."""
    from memehound import sources as S
    app = app_with(arm(cfg))
    b = add_bag(app, BAG, qty=100.0, px=0.05, pair="BPOOL1")
    b["peak"] = 0.05
    asked = []

    async def fake_prices(mints, **_kwargs):
        return {}

    async def fake_route(bag, sol_price):
        asked.append(bag["mint"])
        return "alive", 0.029                    # 42% off peak

    monkeypatch.setattr(S, "jup_prices", fake_prices)
    monkeypatch.setattr(app.trader, "_bag_route_price", fake_route)
    run(app._pool_tick(BAG))
    assert asked == [BAG]
    assert BAG not in app.trader.micro_bags      # trail fired on the quote


def test_route_quote_is_throttled_per_mint(cfg, monkeypatch):
    from memehound import sources as S
    app = app_with(arm(cfg))
    app.cfg._d["exits"]["bag_fast_route_min_s"] = 60
    add_bag(app, BAG, qty=100.0, px=0.05, pair="BPOOL1")
    asked = []

    async def fake_prices(mints, **_kwargs):
        return {}

    async def fake_route(bag, sol_price):
        asked.append(bag["mint"])
        return "alive", 0.06                     # up, so nothing closes

    monkeypatch.setattr(S, "jup_prices", fake_prices)
    monkeypatch.setattr(app.trader, "_bag_route_price", fake_route)
    run(app._pool_tick(BAG))
    run(app._pool_tick(BAG))                     # same second: no second quote
    assert asked == [BAG]


def test_tick_on_an_unheld_mint_does_nothing(cfg, monkeypatch):
    from memehound import sources as S
    app = app_with(arm(cfg))
    called = []

    async def fake_prices(mints, **_kwargs):
        called.append(mints)
        return {}

    monkeypatch.setattr(S, "jup_prices", fake_prices)
    assert run(app._pool_tick(BAG)) is False
    assert called == []                          # not even a price lookup


# ------------------------------------------------------------ knob off

def test_knob_off_is_legacy(cfg):
    """min_usd = 0: no bag ever subscribes, the feed window is the old one,
    and the wanted set is exactly the positions."""
    app = app_with(arm(cfg, min_usd=0.0))
    add_position(app, "P1" + BAG[2:], "PPOOL1")
    add_bag(app, BAG, qty=1000.0, px=0.05, pair="BPOOL1")
    app._sync_pool_subs()
    assert app.bag_fast_tier() == []
    assert app.poolfeed.wanted == {"PPOOL1"}
    assert app.poolfeed.max_subs == POOL_POSITION_SUBS
    assert run(app._resolve_bag_pairs()) == 0


def test_cap_of_zero_is_off(cfg):
    app = app_with(arm(cfg, min_usd=2.0, cap=0))
    add_bag(app, BAG, qty=1000.0, px=0.05, pair="BPOOL1")
    assert app.bag_fast_tier() == []


# ------------------------------------------------------- pair resolution

def test_resolve_bag_pairs_only_asks_for_value_worthy_live_bags(cfg,
                                                                monkeypatch):
    from memehound import sources as S
    app = app_with(arm(cfg, min_usd=2.0))
    add_bag(app, BAG, qty=100.0, px=0.05, pair="")            # $5.00, alive
    add_bag(app, BAG2, qty=100.0, px=0.005, pair="")          # $0.50, dust
    add_bag(app, "D" + BAG[1:], qty=1000.0, px=0.05, pair="", route="dead")
    asked = []

    async def fake_pairs(mints):
        asked.extend(mints)
        return {BAG: {"pair_address": "POOL-FETCHED"}}

    monkeypatch.setattr(S, "dex_token_pairs", fake_pairs)
    assert run(app._resolve_bag_pairs()) == 1
    assert asked == [BAG]
    assert app.trader.micro_bags[BAG]["pair_address"] == "POOL-FETCHED"
    # a mint with no indexed pair is not re-asked on the next scan
    asked.clear()
    assert run(app._resolve_bag_pairs()) == 0
    assert asked == []


def test_resolve_bag_pairs_survives_a_lookup_failure(cfg, monkeypatch):
    from memehound import sources as S
    app = app_with(arm(cfg, min_usd=2.0))
    add_bag(app, BAG, qty=100.0, px=0.05, pair="")

    async def boom(mints):
        raise RuntimeError("dexscreener down")

    monkeypatch.setattr(S, "dex_token_pairs", boom)
    assert run(app._resolve_bag_pairs()) == 0    # scan must not break


# ------------------------------------------- sweep and tick agree on the rule

def test_sweep_and_tick_share_one_verdict_body(cfg):
    """Two cadences, one rule. If these ever disagree, a bag's fate depends
    on which lane happened to see the price first."""
    from memehound.trader import Trader
    a, b = Trader(arm(cfg), cfg.data_dir), Trader(arm(cfg), cfg.data_dir)
    for t in (a, b):
        t.micro_bags[BAG] = {
            "mint": BAG, "symbol": "BAGGY", "qty": 100.0, "entry_price": 0.05,
            "keep_px": 0.05, "peak": 0.05, "last_px": 0.05,
            "last_px_t": time.time(), "t": time.time(), "from": "test",
            "kind": "micro", "decimals": 6, "route": "alive", "probe_t": 0.0}
    said_a, said_b = bag_closes(a), bag_closes(b)
    run(a._sweep_micro_bags({BAG: 0.029}, 80.0))
    run(b.bag_tick(BAG, 0.029, 80.0))
    assert BAG not in a.micro_bags and BAG not in b.micro_bags
    assert any("micro-bag-trail" in m for m in said_a)
    assert any("micro-bag-trail" in m for m in said_b)
    assert abs(a.bag_realized_total - b.bag_realized_total) < 1e-9
    assert abs(a.day_realized_usd - b.day_realized_usd) < 1e-9


def test_bag_tick_can_book_a_verified_dead_bag_at_zero(cfg):
    from memehound.trader import Trader
    t = Trader(arm(cfg), cfg.data_dir)
    now = time.time()
    t.micro_bags[BAG] = {
        "mint": BAG, "symbol": "BAGGY", "qty": 100.0, "entry_price": 0.05,
        "keep_px": 0.05, "peak": 0.05, "last_px": 0.05, "last_px_t": now,
        "t": now, "from": "test", "kind": "micro", "decimals": 6,
        "route": "dead", "probe_t": now, "no_route_since": now - 25 * 3600}
    said = bag_closes(t)
    assert run(t.bag_tick(BAG, 0.0, 80.0)) is True
    assert any("micro-bag-dead" in m for m in said)
    assert t.bag_realized_total == -0.05 * 100.0    # booked at ZERO


def test_bag_tick_ignores_a_mint_that_is_not_a_bag(cfg):
    from memehound.trader import Trader
    t = Trader(arm(cfg), cfg.data_dir)
    assert run(t.bag_tick(BAG, 1.0, 80.0)) is False


def test_manual_partial_bag_close_books_only_the_sold_fraction(cfg):
    """A page-3 25% sell leaves 75% riding and books 25% exactly once."""
    from memehound.trader import Trader
    t = Trader(arm(cfg), cfg.data_dir)
    b = add_bag(type("BagApp", (), {"trader": t})(), BAG,
                qty=100.0, px=0.05)
    b["kind"] = "third-strike"

    assert run(t.close_micro_bag_fraction(
        BAG, 0.08, "manual-bag-25", 0.25, sol_price=80.0)) is True
    assert t.micro_bags[BAG]["qty"] == pytest.approx(75.0)
    fill = 0.08 * (1 - t.cfg.copy.sim_haircut_pct / 100)
    expected = (fill - 0.05) * 25
    assert t.day_realized_usd == pytest.approx(expected)
    assert t.bag_realized_total == pytest.approx(expected)
    assert t.bag_realized_third_strike == pytest.approx(expected)

    # Restart truth: the sold quantity cannot reappear and the realized PnL
    # cannot vanish when the watch daemon reloads state.
    t = Trader(arm(cfg), cfg.data_dir)
    assert t.micro_bags[BAG]["qty"] == pytest.approx(75.0)
    assert t.day_realized_usd == pytest.approx(expected)
    assert t.bag_realized_total == pytest.approx(expected)

    assert run(t.close_micro_bag_fraction(
        BAG, 0.08, "manual-bag-all", 1.0, sol_price=80.0)) is True
    assert BAG not in t.micro_bags
    assert t.day_realized_usd == pytest.approx((fill - 0.05) * 100)
    t = Trader(arm(cfg), cfg.data_dir)
    assert BAG not in t.micro_bags
    assert t.day_realized_usd == pytest.approx((fill - 0.05) * 100)


def test_new_bags_inherit_the_position_pool(cfg):
    """A freshly kept bag must not need a lookup to reach the fast feed."""
    from memehound.models import Token
    from memehound.trader import Trader
    cfg._d["exits"]["micro_bag_liq_max"] = 25_000
    t = Trader(cfg, cfg.data_dir)
    tok = Token(mint=BAG, symbol="BAGGY", price_usd=1.0, liquidity_usd=12_000,
                vol_m5=5_000, score=80, safety=80, momentum=70, verdict="🟢",
                roundtrip_pct=98.0, decimals=6, mint_renounced=True,
                freeze_renounced=True, pair_address="POOL-INHERITED")
    run(t.open(tok, 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(BAG, 2.0, "trailing-stop", 80.0))
    assert t.micro_bags[BAG]["pair_address"] == "POOL-INHERITED"


@pytest.mark.parametrize("bad", ["", None, "x"])
def test_bad_knob_values_fall_back_to_off(cfg, bad):
    app = app_with(cfg)
    app.cfg._d["exits"]["bag_fast_feed_min_usd"] = bad
    add_bag(app, BAG, qty=1000.0, px=0.05, pair="BPOOL1")
    assert app.bag_fast_tier() == []


# ------------------------------------------- pool gap refresh (1D task 6)

def test_pool_gap_refresh_targets_only_subscribed_fast_bags(cfg):
    """The gap refresh reaches exactly the held size on the fast feed:
    positions and SUBSCRIBED fast bags. Unsubscribed paper bags keep their
    ordinary cadence — 340 legacy bags must never become a gap storm."""
    from types import SimpleNamespace

    class AuditSpy:
        def __init__(self):
            self.rows = []

        def write(self, *args, **fields):
            self.rows.append(fields)

    app = app_with(arm(cfg))
    app.audit = AuditSpy()
    add_position(app, "P1", "PAIR-1")
    add_bag(app, BAG, pair="POOL-X")
    app.pair_to_mint = {"PAIR-1": "P1"}
    app._bag_subs = {}                          # bag not subscribed
    gap = SimpleNamespace(started_at=100.0, reconnected_at=160.0)

    assert app._refresh_held_after_pool_gap(gap) == 1     # position only
    app._bag_subs = {"POOL-X": BAG}
    assert app._refresh_held_after_pool_gap(gap) == 2     # bag joins
    queued = []
    while not app.poolq.empty():
        queued.append(app.poolq.get_nowait())
    assert queued.count(BAG) == 1
    assert queued.count("P1") == 2
