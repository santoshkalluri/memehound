import asyncio
import math
import time
from collections import deque
from types import SimpleNamespace

import pytest

from memehound import app as app_mod
from memehound.audit import NullAudit
from memehound.maintenance import (
    LatestMaintenanceWorker,
    MaintenanceSnapshot,
    PriceObservation,
)
from memehound.jupiter_priority import PriceMark
from memehound.models import Position, Token
from memehound.app import App
from memehound.trader import Trader


@pytest.fixture
def app():
    instance = App.__new__(App)
    instance.prices = {}
    instance._price_observed_at = {}
    return instance


def test_older_price_cannot_replace_newer_price(app):
    assert app._merge_price("M", 2.0, 20.0)
    assert not app._merge_price("M", 1.0, 10.0)
    assert app.prices["M"] == 2.0
    assert app._price_observed_at["M"] == 20.0


def test_stale_maintenance_price_loses_to_newer_jupiter_mark(app):
    assert app._merge_price("M", 2.0, 20.0)
    assert not app._merge_price("M", 1.0, 10.0)
    assert app.prices["M"] == 2.0


def test_merge_price_rejects_invalid_observations_and_lazily_initializes():
    legacy_app = App.__new__(App)
    legacy_app.prices = {}

    assert legacy_app._merge_price("M", 2.0, 20.0)
    assert not legacy_app._merge_price("M", 3.0, 20.0)
    for value, observed_at in (
            (0.0, 30.0), (-1.0, 30.0), (math.nan, 30.0),
            (math.inf, 30.0), (3.0, 0.0), (3.0, -1.0),
            (3.0, math.nan), (3.0, math.inf),
            ("not-a-price", 30.0), (3.0, "not-a-timestamp")):
        assert not legacy_app._merge_price("M", value, observed_at)

    assert legacy_app.prices == {"M": 2.0}
    assert legacy_app._price_observed_at == {"M": 20.0}


def test_price_prune_removes_only_expired_inactive_keys():
    now = 200_000.0
    old = now - 86_401.0
    app = App.__new__(App)
    app.prices = {
        "EXPIRED": 1.0, "FRESH": 2.0, "HELD": 3.0, "BAG": 4.0,
        "SCANNER": 5.0, "RANKED": 6.0, "NO_STAMP": 7.0,
        "BOUNDARY": 8.0,
    }
    app._price_observed_at = {
        "EXPIRED": old, "FRESH": now - 1.0, "HELD": old, "BAG": old,
        "SCANNER": old, "RANKED": old, "STAMP_ONLY": old,
        "BOUNDARY": now - 86_400.0,
    }
    app.trader = SimpleNamespace(
        positions={"HELD": object()}, micro_bags={"BAG": {}})
    app.scanner = SimpleNamespace(tokens={"SCANNER": Token(mint="SCANNER")})
    app.ranked = [Token(mint="RANKED")]

    removed = app._prune_prices(now)

    assert removed == 3
    assert set(app.prices) == {
        "FRESH", "HELD", "BAG", "SCANNER", "RANKED", "BOUNDARY"}
    assert set(app._price_observed_at) == {
        "FRESH", "HELD", "BAG", "SCANNER", "RANKED", "BOUNDARY"}


def test_scan_cycle_keeps_newer_jupiter_mark_over_stale_ranked_price(
        cfg, monkeypatch):
    async def scenario():
        now = time.time()
        ranked = Token(mint="R", price_usd=1.0, seen_at=now)
        ranked._pair_market_seen_at = now - 20.0
        fill_completed_at = 0.0

        class Scanner:
            scans = 1
            last_scan_s = 0.1
            tokens = {"R": ranked, "F": Token(mint="F")}
            price_hist = {}

            async def scan(self):
                return [ranked]

        class Shadow:
            marks = []

            def pending_mints(self):
                return set()

        class Trader:
            persist = False
            positions = {"F": object()}
            micro_bags = {}
            shadow = Shadow()

            async def run_second_look(self, _solp):
                pass

            async def refresh(self, prices, _tokens, _solp):
                self.refreshed_prices = dict(prices)

            def save(self):
                pass

        app = App.__new__(App)
        app.cfg = cfg
        app.headless = False
        app.loglines = deque(maxlen=30)
        app.audit = NullAudit()
        app.scanner = Scanner()
        app.trader = Trader()
        app.ws = None
        app.poolfeed = None
        app._alerted = set()
        app._inflow_alerted = set()
        app.ranked = []
        app.prices = {}
        app._price_observed_at = {}
        app.price_candles = None
        app.sol = 0.0

        async def fetch_fill_prices(_mints):
            nonlocal fill_completed_at
            await asyncio.sleep(0)
            assert app._merge_price("R", 2.0, now - 10.0)
            fill_completed_at = time.time()
            return {"F": 3.0}

        async def sol_price():
            return 100.0

        monkeypatch.setattr(app, "_fetch_existing_fill_prices",
                            fetch_fill_prices)
        monkeypatch.setattr(app_mod.S, "sol_price", sol_price)

        await app.scan_cycle()

        assert app.prices["R"] == 2.0
        assert app._price_observed_at["R"] == pytest.approx(now - 10.0)
        assert app.prices["F"] == 3.0
        assert app._price_observed_at["F"] >= fill_completed_at
        assert app.trader.refreshed_prices == {"R": 1.0, "F": 3.0}

    asyncio.run(scenario())


def test_scan_cycle_hands_off_after_all_entry_work_without_awaiting_refresh(
        cfg, monkeypatch):
    async def scenario():
        calls = []
        refresh_entered = asyncio.Event()
        release_refresh = asyncio.Event()
        maintenance_tasks = []
        refresh_tasks = []
        scan_task = None
        now = time.time()
        ranked = Token(
            mint="M", symbol="BOUNDARY", price_usd=1.0, seen_at=now,
            liquidity_usd=20_000, vol_m5=5_000, score=80, verdict="🟢",
            phase="quiet-accum", whale_net_sol=2.0, large_buyers=2,
            inflow_proven={"W1": 1.0, "W2": 1.0},
        )
        ranked._pair_market_seen_at = now - 1.0

        class Scanner:
            scans = 1
            last_scan_s = 0.1
            tokens = {"M": ranked}
            price_hist = {}
            v2hot = SimpleNamespace(mints=lambda: set())

            async def scan(self):
                calls.append("scan")
                return [ranked]

        class Shadow:
            marks = []

            def mark(self, kind, _tok):
                calls.append(f"mark:{kind}")

            def pending_mints(self):
                return set()

        class Trader:
            persist = False
            positions = {}
            micro_bags = {}
            shadow = Shadow()

            async def maybe_accum(self, *_):
                calls.append("accum")

            async def maybe_fresh_green(self, *_):
                calls.append("fresh-green")

            async def maybe_re_look(self, *_):
                calls.append("re-look")

            async def maybe_smart_inflow(self, *_):
                calls.append("smart-inflow")

            async def maybe_whale_fomo(self, *_):
                calls.append("whale-fomo")

            async def run_second_look(self, _solp):
                calls.append("second-look")

            async def refresh(self, *_):
                calls.append("refresh")
                refresh_tasks.append(asyncio.current_task())
                refresh_entered.set()
                await release_refresh.wait()

            def save(self):
                calls.append("save")

        app = App.__new__(App)
        app.cfg = cfg
        app.cfg._d["async_maintenance_enabled"] = True
        app.headless = False
        app.loglines = deque(maxlen=30)
        app.audit = NullAudit()
        app.scanner = Scanner()
        app.trader = Trader()
        app.kolbook = SimpleNamespace(poll=lambda *_: None)
        app.moonerflag = SimpleNamespace(
            note_scan=lambda _tok: calls.append("mooner"))
        app.ws = None
        app.poolfeed = None
        app._alerted = set()
        app._inflow_alerted = set()
        app.ranked = []
        app.prices = {}
        app._price_observed_at = {}
        app.price_candles = None
        app.sol = 0.0
        app.alert = lambda *_: None
        app._resolve_bag_pairs = lambda: _record_async(calls, "resolve-bags")
        app._sync_pool_subs = lambda: calls.append("sync-pools")
        app._publish_radar = lambda: calls.append("radar")

        class Worker:
            def offer(self, item):
                calls.append("offer")
                maintenance_tasks.append(
                    asyncio.create_task(app._maintenance_cycle(item)))
                return True

        app._maintenance_worker = Worker()
        monkeypatch.setattr(app_mod.confluence, "annotate", lambda *_: 0)

        async def sol_price():
            return 100.0

        monkeypatch.setattr(app_mod.S, "sol_price", sol_price)

        scan_task = asyncio.create_task(app.scan_cycle())
        try:
            await refresh_entered.wait()
            await asyncio.sleep(0)
            assert scan_task.done()
            assert refresh_tasks == maintenance_tasks
            assert calls.count("accum") == 1
            assert calls.count("fresh-green") == 1
            assert calls.count("re-look") == 1
            assert calls.count("smart-inflow") == 1
            assert calls.count("whale-fomo") == 1
            assert calls.count("second-look") == 1
            assert calls.index("second-look") < calls.index("offer")
            offer_idx = calls.index("offer")
            assert calls[offer_idx + 1] == "radar"
            assert "save" not in calls
            assert "resolve-bags" not in calls
            assert "sync-pools" not in calls
        finally:
            release_refresh.set()
            await asyncio.gather(scan_task, *maintenance_tasks)

        assert calls[-4:] == ["save", "radar", "resolve-bags", "sync-pools"]

    async def _record_async(calls, label):
        calls.append(label)

    asyncio.run(scenario())


def test_build_maintenance_snapshot_copies_fresh_observations_after_entry_work(
        monkeypatch):
    now = 500.0
    fresh = Token(mint="F", symbol="BEFORE", price_usd=1.5,
                  seen_at=now - 10.0)
    fresh._pair_market_seen_at = 490.0
    stale = Token(mint="S", price_usd=2.0, seen_at=now - 121.0)
    stale._pair_market_seen_at = 489.0
    no_market_time = Token(mint="N", price_usd=3.0, seen_at=now - 1.0)

    app = App.__new__(App)
    app.ranked = [fresh, stale, no_market_time]
    app.scanner = SimpleNamespace(tokens={"F": fresh, "S": stale})
    monkeypatch.setattr(app_mod.time, "time", lambda: now)

    first = app._build_maintenance_snapshot(100.0)
    fresh.symbol = "AFTER"
    app.scanner.tokens["NEW"] = Token(mint="NEW")
    second = app._build_maintenance_snapshot(101.0)

    assert first.epoch == 1
    assert second.epoch == 2
    assert first.prices == {"F": PriceObservation(1.5, 490.0)}
    assert first.tokens["F"].symbol == "BEFORE"
    assert "NEW" not in first.tokens
    with pytest.raises(TypeError):
        first.tokens["X"] = Token(mint="X")


def test_maintenance_cycle_rebuilds_current_held_and_bag_demand(monkeypatch):
    async def scenario():
        calls = []
        token = Token(mint="R", price_usd=5.0, seen_at=90.0)
        token._pair_market_seen_at = 90.0
        snapshot = MaintenanceSnapshot.build(
            epoch=1, created_at=100.0, sol_price=100.0,
            prices={"R": PriceObservation(5.0, 90.0)},
            tokens={"R": token},
        )

        class Trader:
            persist = False
            positions = {"P": object()}
            micro_bags = {"B": {}}
            shadow = SimpleNamespace(marks=[])

            async def refresh(self, prices, tokens, solp):
                calls.append(("refresh", dict(prices), dict(tokens), solp))

            def save(self):
                calls.append(("save",))

        app = App.__new__(App)
        app.trader = Trader()
        app.scanner = SimpleNamespace(tokens={}, scans=1)
        app.audit = NullAudit()
        app.prices = {"LOCAL": 7.0}
        app._price_observed_at = {"LOCAL": 95.0}
        app._resolve_bag_pairs = lambda: _record_async(calls, "resolve-bags")
        app._sync_pool_subs = lambda: calls.append(("sync-pools",))
        app._publish_radar = lambda: calls.append(("radar",))
        app._prune_prices = lambda: calls.append(("prune",))

        async def fetch(mints):
            calls.append(("fetch", list(mints)))
            return {"P": 2.0, "B": 3.0}

        monkeypatch.setattr(app, "_fetch_existing_fill_prices", fetch)
        monkeypatch.setattr(app_mod.time, "time", lambda: 200.0)

        await app._maintenance_cycle(snapshot)

        assert calls[0] == ("fetch", ["P", "B"])
        assert calls[1][0] == "refresh"
        assert calls[1][1] == {"R": 5.0, "P": 2.0, "B": 3.0}
        assert calls[1][2] == {"R": snapshot.tokens["R"]}
        assert calls[1][3] == 100.0
        assert app.prices == {"LOCAL": 7.0, "R": 5.0, "P": 2.0, "B": 3.0}
        assert app._price_observed_at == {
            "LOCAL": 95.0, "R": 90.0, "P": 200.0, "B": 200.0}
        assert calls[2:] == [
            ("save",), ("radar",), "resolve-bags", ("sync-pools",),
            ("prune",)]

    async def _record_async(calls, label):
        calls.append(label)

    asyncio.run(scenario())


def test_maintenance_with_route_probed_bag_full_saves_trader_once(
        cfg, monkeypatch):
    async def scenario():
        mint = "BAG-SAVE-ONCE"
        trader = Trader(cfg, cfg.data_dir)
        trader.micro_bags = {
            mint: {
                "mint": mint, "symbol": "BAG", "qty": 1.0,
                "qty_raw": 1_000_000, "decimals": 6,
                "entry_price": 1.0, "keep_px": 1.0, "peak": 1.0,
                "last_px": 1.0, "last_px_t": 1.0, "probe_t": 0.0,
                "route": "alive", "t": 1.0, "kind": "micro",
            }
        }

        async def route_price(_bag, _sol_price):
            return "alive", 2.0

        monkeypatch.setattr(trader, "_bag_route_price", route_price)
        saves = 0
        real_save_state = trader._save_state

        def counted_save_state():
            nonlocal saves
            saves += 1
            real_save_state()

        monkeypatch.setattr(trader, "_save_state", counted_save_state)

        app = App.__new__(App)
        app.cfg = cfg
        app.audit = NullAudit()
        app.trader = trader
        app.scanner = SimpleNamespace(tokens={}, scans=1)
        app.ranked = []
        app.prices = {}
        app._price_observed_at = {}
        app._publish_radar = lambda: None
        app._sync_pool_subs = lambda: None
        app._prune_prices = lambda: None

        async def no_fill(_mints):
            return {}

        async def no_pairs():
            return None

        monkeypatch.setattr(app, "_fetch_existing_fill_prices", no_fill)
        monkeypatch.setattr(app, "_resolve_bag_pairs", no_pairs)

        snapshot = MaintenanceSnapshot.build(
            epoch=1, created_at=time.time(), sol_price=80.0,
            prices={}, tokens={})
        await app._maintenance_cycle(snapshot)

        assert trader.micro_bags[mint]["route"] == "alive"
        assert saves == 1

    asyncio.run(scenario())


def test_wallet_open_after_snapshot_uses_newer_shared_price_or_current_fill(
        monkeypatch):
    async def scenario():
        calls = []
        tokens = {
            "M": Token(mint="M", price_usd=1.0, seen_at=90.0),
            "U": Token(mint="U", price_usd=2.0, seen_at=90.0),
            "D": Token(mint="D", price_usd=4.0, seen_at=91.0),
            "X": Token(mint="X", price_usd=3.0, seen_at=92.0),
        }
        snapshot = MaintenanceSnapshot.build(
            epoch=1, created_at=100.0, sol_price=100.0,
            prices={
                "M": PriceObservation(1.0, 90.0),
                "U": PriceObservation(2.0, 90.0),
                "D": PriceObservation(4.0, 91.0),
                "X": PriceObservation(3.0, 92.0),
            },
            tokens={**tokens, "P": Token(mint="P")},
        )

        class Trader:
            persist = False
            positions = {"P": object()}
            micro_bags = {}
            shadow = SimpleNamespace(marks=[])

            async def refresh(self, prices, refresh_tokens, _solp):
                await asyncio.sleep(0)
                # A third wallet opens inside refresh's own provider-await
                # window, after App's last static membership snapshot.
                self.positions["X"] = object()
                calls.append((
                    "refresh", dict(prices), refresh_tokens,
                    prices.get("X") or 0.0,
                    refresh_tokens.get("X").price_usd,
                ))

            def save(self):
                pass

        app = App.__new__(App)
        app.trader = Trader()
        app.scanner = SimpleNamespace(tokens={}, scans=1)
        app.audit = NullAudit()
        # M has a shared observation newer than its snapshot observation. U
        # has no shared replacement, so it must enter current fill demand.
        app.prices = {"M": 9.0}
        app._price_observed_at = {"M": 99.0}
        app._resolve_bag_pairs = lambda: _noop_async()
        app._sync_pool_subs = lambda: None
        app._publish_radar = lambda: None

        async def fetch(mints):
            calls.append(("fetch", list(mints)))
            if len(calls) == 1:
                # Both wallets open while the first held-price request is
                # suspended, after maintenance captured its initial demand.
                app.trader.positions["M"] = object()
                app.trader.positions["U"] = object()
                return {"P": 5.0}
            return {}

        async def _noop_async():
            pass

        monkeypatch.setattr(app, "_fetch_existing_fill_prices", fetch)
        monkeypatch.setattr(app_mod.time, "time", lambda: 200.0)

        await app._maintenance_cycle(snapshot)

        assert calls[:2] == [("fetch", ["P"]), ("fetch", ["U"])]
        _, refresh_prices, refresh_tokens, x_price, x_token_price = calls[2]
        assert refresh_prices == {
            "D": 4.0, "X": 3.0, "P": 5.0, "M": 9.0}
        # Held mints prefer current Jupiter/pool marks in refresh_prices, but a
        # fresh DEX token remains available to Trader's guarded fallback when
        # the preferred source has no row.
        assert refresh_tokens["M"].price_usd == 1.0
        assert refresh_tokens["U"].price_usd == 2.0
        assert refresh_tokens["D"].price_usd == 4.0
        assert x_price == 0.0
        assert x_token_price == 3.0
        assert snapshot.tokens["M"].price_usd == 1.0
        assert snapshot.tokens["U"].price_usd == 2.0
        assert app.prices == {
            "M": 9.0, "D": 4.0, "X": 3.0, "P": 5.0}
        assert app._price_observed_at == {
            "M": 99.0, "D": 91.0, "X": 92.0, "P": 200.0}

    asyncio.run(scenario())


def test_trader_prefers_current_mark_then_uses_only_guarded_feed_fallback(
        cfg, monkeypatch):
    async def scenario():
        mint = "FALLBACK111111111111111111111111111111111"
        now = time.time()
        trader = Trader(cfg, cfg.data_dir, persist=False)
        trader.positions[mint] = Position(
            mint=mint, symbol="FALLBACK", entry_price=1.0, qty=1.0,
            sol_in=0.1, usd_in=8.0, opened=now, reason="copy:W")
        seen = []

        async def exit_ladder(_mint, _pos, _tok, price, *_args, **_kwargs):
            seen.append(price)
            return False

        monkeypatch.setattr(trader, "_exit_ladder", exit_ladder)
        fresh = Token(mint=mint, price_usd=1.25, seen_at=now)

        await trader.refresh({mint: 2.0}, {mint: fresh}, 80.0)
        await trader.refresh({}, {mint: fresh}, 80.0)
        await trader.refresh(
            {}, {mint: Token(mint=mint, price_usd=1.25,
                             seen_at=now - 120.0)}, 80.0)
        await trader.refresh(
            {}, {mint: Token(mint=mint, price_usd=100.0, seen_at=now)},
            80.0)
        await trader.refresh(
            {}, {mint: Token(mint=mint, price_usd=-1.0, seen_at=now)},
            80.0)
        await trader.refresh(
            {}, {mint: Token(mint=mint, price_usd=math.nan, seen_at=now)},
            80.0)

        assert seen == [2.0, 1.25]

    asyncio.run(scenario())


def test_position_close_to_bag_after_snapshot_keeps_current_membership(
        monkeypatch):
    async def scenario():
        calls = []
        snapshot = MaintenanceSnapshot.build(
            epoch=1, created_at=100.0, sol_price=100.0,
            prices={"D": PriceObservation(4.0, 91.0)},
            tokens={
                "M": Token(mint="M", price_usd=1.0, seen_at=95.0),
                "C": Token(mint="C", price_usd=1.5, seen_at=95.0),
                "D": Token(mint="D", price_usd=4.0, seen_at=91.0),
            },
        )

        class Trader:
            persist = False
            positions = {"M": object(), "C": object()}
            micro_bags = {}
            shadow = SimpleNamespace(marks=[])

            async def refresh(self, prices, refresh_tokens, _solp):
                calls.append(("refresh", dict(prices), refresh_tokens))

            def save(self):
                pass

        app = App.__new__(App)
        app.trader = Trader()
        app.scanner = SimpleNamespace(tokens={}, scans=1)
        app.audit = NullAudit()
        app.prices = {"M": 1.25, "C": 1.75}
        app._price_observed_at = {"M": 95.0, "C": 95.0}
        app._resolve_bag_pairs = lambda: _noop_async()
        app._sync_pool_subs = lambda: None
        app._publish_radar = lambda: None

        async def fetch(mints):
            calls.append(("fetch", list(mints)))
            app.trader.positions.pop("M")
            app.trader.micro_bags["M"] = {"last_px": 1.0}
            app.trader.positions.pop("C")
            return {"M": 2.0, "C": 3.0}

        async def _noop_async():
            pass

        monkeypatch.setattr(app, "_fetch_existing_fill_prices", fetch)
        monkeypatch.setattr(app_mod.time, "time", lambda: 200.0)

        await app._maintenance_cycle(snapshot)

        assert calls[0] == ("fetch", ["M", "C"])
        assert calls[1][1] == {"D": 4.0, "M": 2.0, "C": 3.0}
        assert calls[1][2]["M"].price_usd == 1.0
        assert calls[1][2]["C"].price_usd == 1.5
        assert "M" not in app.trader.positions
        assert "M" in app.trader.micro_bags
        assert "C" not in app.trader.positions
        assert "C" not in app.trader.micro_bags

    asyncio.run(scenario())


def test_pool_price_received_after_suspended_lookup_wins_and_ticks(monkeypatch):
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        ticks = []
        app = App.__new__(App)
        app.prices = {}
        app._price_observed_at = {}
        app.scanner = SimpleNamespace(tokens={})

        async def tick(*args):
            ticks.append(args)

        app.trader = SimpleNamespace(
            positions={"M": object()}, micro_bags={}, tick=tick)
        assert app._merge_price("M", 2.0, 150.0)

        async def jup_prices(_mints, **_kwargs):
            entered.set()
            await release.wait()
            return {"M": 1.0}

        async def sol_price():
            return 100.0

        monkeypatch.setattr(app_mod.S, "jup_prices", jup_prices)
        monkeypatch.setattr(app_mod.S, "sol_price", sol_price)
        monkeypatch.setattr(app_mod.time, "time",
                            lambda: 200.0 if release.is_set() else 100.0)

        task = asyncio.create_task(app._pool_tick("M"))
        await entered.wait()
        assert app._merge_price("M", 2.0, 150.0) is False
        release.set()

        assert await task is True
        assert app.prices["M"] == 1.0
        assert app._price_observed_at["M"] == 200.0
        assert ticks[0][1] == 1.0

    asyncio.run(scenario())


def test_pool_route_price_uses_route_receipt_time(monkeypatch):
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        ticks = []
        app = App.__new__(App)
        app.cfg = SimpleNamespace(
            exits=SimpleNamespace(bag_fast_route_min_s=60.0))
        app.prices = {}
        app._price_observed_at = {}
        app.sol = 100.0

        async def bag_tick(*args):
            ticks.append(args)

        async def route_price(*_args):
            entered.set()
            await release.wait()
            return 1.0

        app.trader = SimpleNamespace(
            positions={}, micro_bags={"M": {}}, bag_tick=bag_tick,
            bag_route_price=route_price)
        assert app._merge_price("M", 2.0, 150.0)

        async def jup_prices(_mints, **_kwargs):
            return {}

        monkeypatch.setattr(app_mod.S, "jup_prices", jup_prices)
        monkeypatch.setattr(app_mod.time, "time",
                            lambda: 200.0 if release.is_set() else 100.0)

        task = asyncio.create_task(app._pool_tick("M"))
        await entered.wait()
        assert app._merge_price("M", 2.0, 150.0) is False
        release.set()

        assert await task is True
        assert app.prices["M"] == 1.0
        assert app._price_observed_at["M"] == 200.0
        assert ticks[0][1] == 1.0

    asyncio.run(scenario())


def test_pool_tick_runs_when_a_newer_shared_price_wins(monkeypatch):
    async def scenario():
        ticks = []
        app = App.__new__(App)
        app.prices = {}
        app._price_observed_at = {}
        app.scanner = SimpleNamespace(tokens={})

        async def tick(*args):
            ticks.append(args)

        app.trader = SimpleNamespace(
            positions={"M": object()}, micro_bags={}, tick=tick)
        assert app._merge_price("M", 2.0, 300.0)

        async def jup_prices(_mints, **_kwargs):
            return {"M": 1.0}

        async def sol_price():
            return 100.0

        monkeypatch.setattr(app_mod.S, "jup_prices", jup_prices)
        monkeypatch.setattr(app_mod.S, "sol_price", sol_price)
        monkeypatch.setattr(app_mod.time, "time", lambda: 200.0)

        assert await app._pool_tick("M") is True
        assert app.prices["M"] == 2.0
        assert app._price_observed_at["M"] == 300.0
        assert ticks[0][1] == 1.0

    asyncio.run(scenario())


def test_snapshot_copies_tokens_and_freezes_mappings():
    token = Token(mint="M", symbol="OLD", price_usd=1.0)
    snapshot = MaintenanceSnapshot.build(
        epoch=1,
        created_at=10.0,
        sol_price=100.0,
        prices={"M": PriceObservation(1.0, 9.0)},
        tokens={"M": token},
    )

    token.symbol = "NEW"

    assert snapshot.tokens["M"].symbol == "OLD"
    with pytest.raises(TypeError):
        snapshot.prices["M"] = PriceObservation(2.0, 11.0)
    with pytest.raises(TypeError):
        snapshot.tokens["M"] = token


def test_snapshot_detaches_dynamic_provenance_and_preserves_graph():
    from memehound.discovery_contract import (
        FieldProvenance, FieldState, MarketAuthority,
    )

    one, two = Token(mint="ONE"), Token(mint="TWO")
    shared = {"nested": [1]}
    one.rug_risks = shared
    two.kol_in = shared
    one.peer, two.peer = two, one
    one.attrdict = one.__dict__
    one._field_partial_lineage = {"rug_risks"}
    one._field_generation = 7
    one._field_provenance = {"rug_risks": FieldProvenance(
        value=shared, provider="rpc", provider_ts=1.0, receipt_ts=2.0,
        state=FieldState.FRESH, authority=next(iter(MarketAuthority)),
        generation=7)}
    captured = MaintenanceSnapshot.build(
        epoch=1, created_at=10.0, sol_price=100.0, prices={},
        tokens={"ONE": one, "AGAIN": one, "TWO": two}).tokens

    a, b = captured["ONE"], captured["TWO"]
    assert a is captured["AGAIN"] and a is not one
    assert a.peer is b and b.peer is a
    assert a.rug_risks is b.kol_in
    assert a._field_provenance["rug_risks"].value is a.rug_risks
    assert a._field_provenance["rug_risks"] is not one._field_provenance["rug_risks"]
    # deepcopy reconstructs into a separate instance dict from its copied state.
    assert a.attrdict is not a.__dict__
    assert a.attrdict["attrdict"] is a.attrdict
    shared["nested"].append(2)
    one._field_partial_lineage.add("price_usd")
    assert a.rug_risks == {"nested": [1]}
    assert a._field_partial_lineage == {"rug_risks"}
    assert a._field_generation == 7


def test_snapshot_respects_custom_copy_hooks():
    class Custom:
        def __deepcopy__(self, memo):
            return "custom-copy"

    class SpecialToken(Token):
        def __deepcopy__(self, memo):
            return "subclass-copy"

    token = Token(mint="M")
    token.dynamic = Custom()
    token.callback = lambda: None
    hooked = Token(mint="HOOK")
    hooked.__deepcopy__ = lambda memo: "instance-copy"
    captured = MaintenanceSnapshot.build(
        epoch=1, created_at=10.0, sol_price=100.0, prices={},
        tokens={"M": token, "HOOK": hooked,
                "SUB": SpecialToken(mint="SUB")}).tokens

    assert captured["M"].dynamic == "custom-copy"
    assert captured["M"].callback is token.callback
    assert captured["HOOK"] == "instance-copy"
    assert captured["SUB"] == "subclass-copy"


def snapshot(epoch: int) -> MaintenanceSnapshot:
    return MaintenanceSnapshot.build(
        epoch=epoch,
        created_at=float(epoch),
        sol_price=100.0,
        prices={},
        tokens={},
    )


async def wait_until(predicate, timeout_s: float = 1.0) -> None:
    async def ready():
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(ready(), timeout=timeout_s)


def test_worker_coalesces_pending_epochs_to_latest():
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        seen = []

        async def run_one(item):
            seen.append(item.epoch)
            if item.epoch == 1:
                entered.set()
                await release.wait()

        worker = LatestMaintenanceWorker(run_one, timeout_s=10)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        assert worker.offer(snapshot(1))
        await entered.wait()
        assert worker.offer(snapshot(2))
        assert worker.offer(snapshot(3))
        release.set()
        await wait_until(lambda: seen == [1, 3])
        stop.set()
        await task

        assert worker.max_active == 1
        assert worker.coalesced == 1
        assert worker.completed == 2

    asyncio.run(scenario())


def test_worker_rejects_epochs_not_newer_than_active_or_pending():
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def run_one(item):
            entered.set()
            await release.wait()

        worker = LatestMaintenanceWorker(run_one, timeout_s=10)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        assert worker.offer(snapshot(2))
        await entered.wait()
        assert worker.active_epoch == 2
        assert not worker.offer(snapshot(1))
        assert worker.offer(snapshot(3))
        assert worker.pending_epoch == 3
        assert not worker.offer(snapshot(2))
        assert not worker.offer(snapshot(3))
        assert worker.rejected == 3

        stop.set()
        release.set()
        await task

    asyncio.run(scenario())


def test_worker_recovers_after_timeout_and_runs_newer_epoch():
    async def scenario():
        entered = asyncio.Event()
        seen = []

        async def run_one(item):
            seen.append(item.epoch)
            if item.epoch == 1:
                entered.set()
                await asyncio.Event().wait()

        worker = LatestMaintenanceWorker(run_one, timeout_s=0.01)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        assert worker.offer(snapshot(1))
        await entered.wait()
        await wait_until(lambda: worker.timeouts == 1)
        assert worker.active_epoch is None
        assert worker.offer(snapshot(2))
        await wait_until(lambda: seen == [1, 2])
        stop.set()
        await task

        assert worker.completed == 1
        assert worker.errors == 0

    asyncio.run(scenario())


def test_worker_recovers_after_error_and_reports_lifecycle_events():
    async def scenario():
        seen = []
        events = []

        async def run_one(item):
            seen.append(item.epoch)
            if item.epoch == 1:
                raise RuntimeError("expected")

        worker = LatestMaintenanceWorker(
            run_one,
            timeout_s=10,
            on_event=lambda kind, item: events.append((kind, item.epoch)),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        assert worker.offer(snapshot(1))
        await wait_until(lambda: worker.errors == 1)
        assert worker.offer(snapshot(2))
        await wait_until(lambda: seen == [1, 2])
        stop.set()
        await task

        assert events == [
            ("maintenance-start", 1),
            ("maintenance-error", 1),
            ("maintenance-start", 2),
            ("maintenance-done", 2),
        ]

    asyncio.run(scenario())


def test_worker_recovers_when_lifecycle_callback_raises():
    async def scenario():
        seen = []

        async def run_one(item):
            seen.append(item.epoch)

        worker = LatestMaintenanceWorker(
            run_one,
            timeout_s=10,
            on_event=lambda _kind, _item: (_ for _ in ()).throw(
                RuntimeError("audit sink failed")),
        )
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        try:
            assert worker.offer(snapshot(1))
            await wait_until(lambda: seen == [1])
            assert worker.active_epoch is None
            assert not task.done()
            assert worker.offer(snapshot(2))
            await wait_until(lambda: seen == [1, 2])
        finally:
            stop.set()
            if task.done():
                try:
                    await task
                except RuntimeError:
                    pass
            else:
                await task

        assert worker.completed == 2

    asyncio.run(scenario())


def test_worker_keeps_reentrant_coalesced_offer_as_latest_epoch():
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        seen = []

        async def run_one(item):
            seen.append(item.epoch)
            if item.epoch == 1:
                entered.set()
                await release.wait()

        def on_event(kind, item):
            if kind == "maintenance-coalesced" and item.epoch == 3:
                assert worker.offer(snapshot(4))

        worker = LatestMaintenanceWorker(run_one, timeout_s=10,
                                         on_event=on_event)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        assert worker.offer(snapshot(1))
        await entered.wait()
        assert worker.offer(snapshot(2))
        assert worker.offer(snapshot(3))
        release.set()
        await wait_until(lambda: len(seen) == 2)
        stop.set()
        await task

        assert seen == [1, 4]
        assert worker.coalesced == 2

    asyncio.run(scenario())


def test_worker_stops_without_starting_pending_epoch():
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        seen = []

        async def run_one(item):
            seen.append(item.epoch)
            entered.set()
            await release.wait()

        worker = LatestMaintenanceWorker(run_one, timeout_s=10)
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        assert worker.offer(snapshot(1))
        await entered.wait()
        assert worker.offer(snapshot(2))
        stop.set()
        release.set()
        await task

        assert seen == [1]
        assert worker.pending_epoch == 2
        assert worker.active_epoch is None

    asyncio.run(scenario())


class FakeDiscoveryClock:
    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


class RecordingAudit:
    db_path = ""

    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append((stage, action, fields))


def test_discovery_cadence_is_independent_of_blocked_maintenance(cfg):
    async def scenario():
        clock = FakeDiscoveryClock()
        starts = []
        entered = asyncio.Event()
        release = asyncio.Event()
        stop = asyncio.Event()
        durations = iter((2.0, 3.0, 1.0))

        app = App.__new__(App)
        app.cfg = cfg
        app.cfg._d["scan_interval_s"] = 30
        app.cfg._d["scan_timeout_s"] = 120
        app.cfg._d["async_maintenance_enabled"] = True
        app.audit = RecordingAudit()
        app.headless = False
        app.ranked = []
        app.scanner = SimpleNamespace(scans=0, last_scan_s=0.0)
        app._discovery_now = clock.time

        async def wait_for_next(_stop, delay):
            if not _stop.is_set():
                clock.advance(delay)
                await asyncio.sleep(0)

        app._wait_for_next_discovery = wait_for_next

        async def maintenance(item):
            if item.epoch == 1:
                entered.set()
                await release.wait()

        app._maintenance_worker = LatestMaintenanceWorker(
            maintenance, timeout_s=120)

        async def scan_cycle():
            app.scanner.scans += 1
            starts.append(clock.time())
            clock.advance(next(durations))
            app._discovery_epoch = app.scanner.scans
            await app._offer_maintenance(snapshot(app.scanner.scans))
            if app.scanner.scans == 3:
                stop.set()

        app.scan_cycle = scan_cycle
        worker_task = asyncio.create_task(app._maintenance_worker.run(stop))
        try:
            await app._discovery_loop(stop)
            assert entered.is_set()
            assert starts == [0.0, 30.0, 60.0]
            assert app._maintenance_worker.active_epoch == 1
            assert app._maintenance_worker.pending_epoch == 3
            assert app._maintenance_worker.coalesced == 1
        finally:
            stop.set()
            release.set()
            await worker_task

        epochs = [fields["evidence"] for stage, action, fields in app.audit.rows
                  if stage == "runtime" and action == "discovery-epoch"]
        assert [row["target_interval_s"] for row in epochs] == [30.0] * 3
        assert [row["start_gap_s"] for row in epochs] == [None, 30.0, 30.0]
        assert [row["duration_s"] for row in epochs] == [2.0, 3.0, 1.0]
        assert epochs[-1]["worker_active_epoch"] == 1
        assert epochs[-1]["worker_pending_epoch"] == 3
        assert epochs[-1]["coalesced_count"] == 1
        assert epochs[-1]["timeout_count"] == 0

    asyncio.run(scenario())


def test_discovery_deadline_miss_reports_actual_overrun(cfg):
    async def scenario():
        clock = FakeDiscoveryClock()
        starts = []
        stop = asyncio.Event()

        app = App.__new__(App)
        app.cfg = cfg
        app.cfg._d["scan_interval_s"] = 30
        app.cfg._d["scan_timeout_s"] = 120
        app.audit = RecordingAudit()
        app.headless = False
        app.ranked = []
        app.scanner = SimpleNamespace(scans=0, last_scan_s=0.0)
        app._discovery_now = clock.time

        async def wait_for_next(_stop, delay):
            if not _stop.is_set():
                clock.advance(delay)

        app._wait_for_next_discovery = wait_for_next

        async def scan_cycle():
            app.scanner.scans += 1
            starts.append(clock.time())
            clock.advance(35.0 if app.scanner.scans == 1 else 1.0)
            if app.scanner.scans == 2:
                stop.set()

        app.scan_cycle = scan_cycle
        await app._discovery_loop(stop)

        assert starts == [0.0, 40.0]
        epoch_rows = [fields["evidence"]
                      for stage, action, fields in app.audit.rows
                      if stage == "runtime" and action == "discovery-epoch"]
        assert epoch_rows[0]["target_interval_s"] == 30.0
        assert epoch_rows[0]["duration_s"] == 35.0
        assert epoch_rows[0]["deadline_miss_s"] == 0.0
        assert epoch_rows[0]["processing_overrun_s"] == 5.0
        assert epoch_rows[1]["start_gap_s"] == 40.0
        assert epoch_rows[1]["deadline_miss_s"] == 10.0
        assert epoch_rows[1]["processing_overrun_s"] == 0.0
        assert "cadence_hit" not in epoch_rows[0]
        misses = [fields["evidence"]
                  for stage, action, fields in app.audit.rows
                  if stage == "runtime"
                  and action == "discovery-deadline-miss"]
        assert len(misses) == 1
        assert misses[0]["deadline_miss_s"] == 10.0

    asyncio.run(scenario())


def test_maintenance_lifecycle_audit_is_deferred_nonraising_and_bounded(cfg):
    async def scenario():
        app = App.__new__(App)
        app.cfg = cfg
        app.audit = RecordingAudit()
        app._maintenance_worker = SimpleNamespace(
            active_epoch=7, pending_epoch=8, coalesced=3, timeouts=2)
        item = MaintenanceSnapshot.build(
            epoch=7, created_at=10.0, sol_price=100.0,
            prices={"SECRET_MINT": PriceObservation(1.0, 9.0)},
            tokens={"SECRET_MINT": Token(mint="SECRET_MINT")},
        )

        kinds = (
            "maintenance-start", "maintenance-done", "maintenance-timeout",
            "maintenance-error", "maintenance-coalesced",
        )
        for kind in kinds:
            assert app._maintenance_lifecycle_event(kind, item) is None

        assert app.audit.rows == []
        await asyncio.sleep(0)
        assert [action for _stage, action, _fields in app.audit.rows] == list(kinds)
        for stage, _action, fields in app.audit.rows:
            assert stage == "runtime"
            assert fields["evidence"] == {
                "epoch": 7,
                "worker_active_epoch": 7,
                "worker_pending_epoch": 8,
                "coalesced_count": 3,
                "timeout_count": 2,
                "remaining": {},      # 1A graceful epochs: done rows
                                      # carry the soft-budget carryover
                "soft_deadline_hit": False,   # epoch soft-deadline
                "phases_skipped": [],         # governor verdict
                "admission_skips": {},  # bounded admission: per-phase
                                        # skip counters for the epoch
                "phase": None,        # hang-hunt breadcrumb defaults on
                "phase_age_s": None,  # fakes without the recorder
                "last_label": "",
            }
            assert "SECRET_MINT" not in repr(fields)

        class RaisingAudit:
            def write(self, *_args, **_kwargs):
                raise RuntimeError("sink down")

        app.audit = RaisingAudit()
        assert app._maintenance_lifecycle_event(
            "maintenance-done", item) is None
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_watch_shutdown_gathers_active_maintenance_before_persist(
        cfg, monkeypatch):
    async def scenario():
        real_event = asyncio.Event
        real_sleep = asyncio.sleep
        created_events = []
        entered = real_event()
        release = real_event()
        starts = []
        order = []

        class RecordingEvent(real_event):
            def __init__(self):
                super().__init__()
                created_events.append(self)

        async def fast_sleep(_delay):
            await real_sleep(0)

        monkeypatch.setattr(app_mod.asyncio, "Event", RecordingEvent)
        monkeypatch.setattr(app_mod.asyncio, "sleep", fast_sleep)
        monkeypatch.setattr(
            app_mod.S, "jupiter_lane_configured", lambda *_: False)

        app = App.__new__(App)
        app.cfg = cfg
        app.cfg._d["async_maintenance_enabled"] = True
        app.cfg._d["maintenance_timeout_s"] = 120
        app.cfg.scout._d["auto_every_min"] = 0
        app.cfg.tracker._d["websocket"] = False
        app.cfg.launch._d["enabled"] = False
        app.headless = True
        app.audit = RecordingAudit()
        app.ws = None
        app.poolfeed = None
        app.poolgov = None
        app.price_candles = None
        app.ranked = []
        app.poolq = asyncio.Queue()
        app._tick_errs = {}
        app._jupiter_tasks = set()
        app.log = lambda *_: None
        app._prime_ui_command_offset = lambda: None
        app.poll_ui_commands = lambda: []
        app._start_price_candles = lambda: None

        async def tracker_run(stop):
            await stop.wait()

        app.tracker = SimpleNamespace(run=tracker_run)
        seed = SimpleNamespace(seed=lambda *_: None)
        app.trader = SimpleNamespace(
            executor=None, ag=seed, devintel=seed, xheat=seed,
            positions={}, price_observer=None)
        app.scanner = SimpleNamespace(scans=0, last_scan_s=0.0)

        async def maintenance(item):
            starts.append(item.epoch)
            try:
                entered.set()
                await release.wait()
            finally:
                order.append("maintenance-finished")

        app._maintenance_cycle = maintenance

        async def scan_cycle():
            app.scanner.scans += 1
            app._discovery_epoch = app.scanner.scans
            await app._offer_maintenance(snapshot(app.scanner.scans))

        app.scan_cycle = scan_cycle

        def persist():
            order.append("persist")
            assert app._maintenance_worker.active_epoch is None

        app._persist_shutdown_state = persist

        watch_task = asyncio.create_task(app.watch())
        await entered.wait()
        assert app._maintenance_worker.offer(snapshot(2))
        created_events[0].set()
        release.set()
        await watch_task

        assert starts == [1]
        assert app._maintenance_worker.pending_epoch == 2
        assert order == ["maintenance-finished", "persist"]

    asyncio.run(scenario())


def test_340_due_bags_cannot_stretch_discovery_or_starve_position_quotes(
        cfg, monkeypatch):
    async def scenario():
        clock = FakeDiscoveryClock()
        stop = asyncio.Event()
        first_bag_quote_entered = asyncio.Event()
        next_bag_quote_entered = asyncio.Event()
        position_quote_done = asyncio.Event()
        release_first_bag_quote = asyncio.Event()
        provider_attempts = []
        starts = []
        bag_quote_calls = 0
        bag_quote_mints = []

        async def provider_get_json(url, *, schedule_attempt=None,
                                    outcome=None, **_kwargs):
            async def attempt():
                nonlocal bag_quote_calls
                if "/price/v3" in url:
                    provider_attempts.append("position-mark")
                    return {}
                in_mint = url.split("inputMint=", 1)[1].split("&", 1)[0]
                if in_mint == position_mint:
                    provider_attempts.append("position-quote")
                    position_quote_done.set()
                    return {"outAmount": "1000000"}
                if in_mint == app_mod.S.SOL_MINT:
                    provider_attempts.append("control")
                    return {"outAmount": "1"}
                bag_quote_calls += 1
                bag_quote_mints.append(in_mint)
                provider_attempts.append(f"bag-quote-{bag_quote_calls}")
                if bag_quote_calls == 1:
                    first_bag_quote_entered.set()
                    await release_first_bag_quote.wait()
                    if outcome is not None:
                        outcome["kind"] = "ok"
                    return {"outAmount": "1000000"}
                else:
                    next_bag_quote_entered.set()
                    await asyncio.Event().wait()

            return (await schedule_attempt(attempt)
                    if schedule_attempt is not None else await attempt())

        trader = Trader(cfg, cfg.data_dir)
        position_mint = "POSITION11111111111111111111111111111111111"
        position = Position(
            mint=position_mint, symbol="POS", entry_price=1.0, qty=10.0,
            sol_in=0.1, usd_in=8.0, opened=time.time(), reason="copy:W",
            peak_price=1.0, took_profit=False, decimals=6,
            pair_address="", entry_liq=10_000.0,
        )
        trader.positions = {position_mint: position}
        trader.micro_bags = {
            f"B{i:03d}": {
                "mint": f"B{i:03d}", "symbol": f"B{i:03d}",
                "qty": 1.0, "qty_raw": 1_000_000, "decimals": 6,
                "entry_price": 1.0, "keep_px": 1.0, "peak": 1.0,
                "last_px": 1.0, "last_px_t": 1.0, "probe_t": 0.0,
                "route": "alive", "t": 1.0, "kind": "micro",
            }
            for i in range(340)
        }
        cfg._d["scan_interval_s"] = 30
        cfg._d["scan_timeout_s"] = 120
        cfg._d["async_maintenance_enabled"] = True
        cfg._d["exits"]["bag_probe_interval_min"] = 0
        cfg._d["exits"]["bag_probe_max_per_scan"] = 340
        cfg._d["jupiter"]["quotes_per_second"] = 1

        class Scanner:
            scans = 0
            last_scan_s = 0.0
            tokens = {}
            price_hist = {}
            v2hot = SimpleNamespace(mints=lambda: set())

            async def scan(self):
                self.scans += 1
                starts.append(clock.time())
                clock.advance(2.0)
                await asyncio.sleep(0)
                return []

        app = App.__new__(App)
        app.cfg = cfg
        app.audit = RecordingAudit()
        app.headless = False
        app.scanner = Scanner()
        app.trader = trader
        app.kolbook = SimpleNamespace(poll=lambda *_: None)
        app.ranked = []
        app.prices = {position_mint: 1.0}
        app._price_observed_at = {position_mint: time.time()}
        app.sol = 80.0
        app.price_candles = None
        app._alerted = set()
        app._inflow_alerted = set()
        app._jupiter_quote_at = {}
        app._jupiter_quote_attempt_at = {}
        app._jupiter_quote_in_flight = set()
        app._jupiter_tick_in_flight = set()
        app._jupiter_dust_at = {}
        app._jupiter_status_at = 0.0
        app._jupiter_tasks = set()
        app._jupiter_background_tasks = {}
        app._jupiter_hot_task = None
        app._pool_last = {}
        app.jupiter_liquidity = {}
        app._discovery_now = clock.time
        app._publish_radar = lambda: None

        async def _noop_async():
            pass

        async def _empty_async():
            return {}

        app._resolve_bag_pairs = _noop_async
        app._sync_pool_subs = lambda: None
        app._fetch_existing_fill_prices = lambda _mints: _empty_async()

        async def wait_for_next(_stop, delay):
            if not _stop.is_set():
                if app.scanner.scans == 1:
                    await asyncio.wait_for(
                        first_bag_quote_entered.wait(), timeout=2)
                clock.advance(delay)
                await asyncio.sleep(0)

        async def sol_price():
            return 80.0

        app._wait_for_next_discovery = wait_for_next
        real_scan_cycle = app.scan_cycle

        async def three_scan_cycle():
            await real_scan_cycle()
            if app.scanner.scans == 3:
                stop.set()

        app.scan_cycle = three_scan_cycle
        app_mod.S.configure_jupiter(
            {app_mod.DEVELOPER: "test-developer"},
            developer_rps=1000, max_in_flight=4)
        monkeypatch.setattr(app_mod.S, "sol_price", sol_price)
        monkeypatch.setattr(
            app_mod.S.HTTP, "get_json", provider_get_json)
        monkeypatch.setattr(
            app_mod.S, "jupiter_lane_configured", lambda _lane: False)

        worker = LatestMaintenanceWorker(
            app._maintenance_cycle, timeout_s=120)
        app._maintenance_worker = worker
        worker_task = asyncio.create_task(worker.run(stop))
        discovery_task = asyncio.create_task(app._discovery_loop(stop))
        try:
            await asyncio.wait_for(
                first_bag_quote_entered.wait(), timeout=2)
            await discovery_task
            await app._jupiter_priority_cycle()
            await asyncio.wait_for(position_quote_done.wait(), timeout=2)
            release_first_bag_quote.set()
            await asyncio.wait_for(next_bag_quote_entered.wait(), timeout=2)

            assert starts == [0.0, 30.0, 60.0]
            assert worker.active_epoch == 1
            assert worker.pending_epoch == 3
            assert worker.max_active == 1
            assert worker.coalesced == 1
            assert worker.errors == 0
            assert worker.timeouts == 0
            assert len(trader.micro_bags) == 340
            assert provider_attempts[:4] == [
                "bag-quote-1", "position-mark", "position-quote",
                "bag-quote-2"]
            assert bag_quote_calls == 2
            assert bag_quote_mints[0] != bag_quote_mints[1]
            status = app_mod.S.jupiter_status()[app_mod.DEVELOPER]
            assert status["priorities"]["position_mark"] == 1
            assert status["priorities"]["urgent_position"] == 1
        finally:
            release_first_bag_quote.set()
            stop.set()
            await asyncio.gather(discovery_task, return_exceptions=True)
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
            if app._jupiter_tasks:
                await asyncio.gather(*app._jupiter_tasks,
                                     return_exceptions=True)

    asyncio.run(scenario())


def test_removed_bag_is_not_resurrected_by_suspended_pair_lookup(
        cfg, monkeypatch):
    async def scenario():
        mint = "REMOVED111111111111111111111111111111111111"
        entered = asyncio.Event()
        release = asyncio.Event()

        app = App.__new__(App)
        app.cfg = cfg
        app.cfg._d["exits"]["bag_fast_feed_min_usd"] = 1.0
        app.trader = SimpleNamespace(
            positions={}, executor=None,
            micro_bags={mint: {
                "mint": mint, "qty": 10.0, "last_px": 2.0,
                "route": "alive", "pair_address": "",
            }})
        app.scanner = SimpleNamespace(tokens={})
        app.prices = {mint: 2.0}
        app._bag_pair_try = {}
        app._bag_subs = {"OLDPAIR": mint}
        app._pool_last = {}
        app.pair_to_mint = {"OLDPAIR": mint}
        app.poolgov = None
        app.log = lambda *_: None

        class PoolFeed:
            max_subs = 0

            def __init__(self):
                self.wanted = {"OLDPAIR"}

            def want(self, pair, priority=0):
                self.wanted.add(pair)

            def unwant(self, pair):
                self.wanted.discard(pair)

        app.poolfeed = PoolFeed()

        async def lookup(mints):
            assert mints == [mint]
            entered.set()
            await release.wait()
            return {mint: {"pair_address": "NEWPAIR"}}

        monkeypatch.setattr(app_mod.S, "dex_token_pairs", lookup)
        task = asyncio.create_task(app._resolve_bag_pairs())
        await entered.wait()
        app.trader.micro_bags.pop(mint)
        release.set()

        assert await task == 0
        app._sync_pool_subs()
        assert app.trader.micro_bags == {}
        assert "NEWPAIR" not in app.pair_to_mint
        assert app.poolfeed.wanted == set()

    asyncio.run(scenario())


def test_pool_tick_and_maintenance_exit_book_one_close(cfg, monkeypatch):
    async def scenario():
        mint = "RACEPOS11111111111111111111111111111111111"
        trader = Trader(cfg, cfg.data_dir)
        token = Token(
            mint=mint, symbol="RACE", price_usd=1.0,
            liquidity_usd=20_000, decimals=6, verdict="🟢")
        assert await trader.open(token, 0.1, "copy:LEAD", "LEAD", 80.0)
        trader.cfg._d["exits"]["route_stop"] = False
        trader.cfg._d["exits"]["conviction"] = False
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        original_quote = trader._paper_exit_quote

        async def blocked_quote(*args, **kwargs):
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return await original_quote(*args, **kwargs)

        monkeypatch.setattr(trader, "_paper_exit_quote", blocked_quote)
        refresh = asyncio.create_task(
            trader.refresh({mint: 0.5}, {mint: token}, 80.0))
        await entered.wait()
        tick = asyncio.create_task(trader.tick(mint, 0.5, token, 80.0))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(refresh, tick)

        rows = [row for row in trader.recent_close_rows()
                if row.get("mint") == mint]
        assert mint not in trader.positions
        assert calls == 1
        assert len(rows) == 1
        assert rows[0]["reason"] == "stop-loss"

    asyncio.run(scenario())


def test_jupiter_mark_arriving_during_maintenance_fill_keeps_newest_price(
        cfg, monkeypatch):
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        mint = "PRICE1111111111111111111111111111111111111"
        held = "HELD11111111111111111111111111111111111111"
        snapshot = MaintenanceSnapshot.build(
            epoch=1, created_at=100.0, sol_price=80.0,
            prices={mint: PriceObservation(1.0, 90.0)},
            tokens={mint: Token(mint=mint, price_usd=1.0, seen_at=90.0)},
        )

        held_position = Position(
            mint=held, symbol="HELD", entry_price=1.0, qty=1.0,
            sol_in=0.1, usd_in=8.0, opened=1.0, reason="copy:W")
        marked_position = Position(
            mint=mint, symbol="PRICE", entry_price=1.0, qty=1.0,
            sol_in=0.1, usd_in=8.0, opened=1.0, reason="copy:W")

        class TraderStub:
            persist = False
            positions = {held: held_position}
            micro_bags = {}
            shadow = SimpleNamespace(marks=[])

            async def refresh(self, *_args):
                pass

            def save(self):
                pass

            def prime_route_quote(self, *_args):
                pass

            async def tick(self, *_args, **_kwargs):
                pass

        app = App.__new__(App)
        app.cfg = cfg
        app.cfg._d["jupiter"]["quotes_per_second"] = 0
        app.trader = TraderStub()
        app.scanner = SimpleNamespace(tokens={}, scans=1)
        app.audit = NullAudit()
        app.prices = {}
        app._price_observed_at = {}
        app._publish_radar = lambda: None
        app._resolve_bag_pairs = lambda: _noop_async()
        app._sync_pool_subs = lambda: None
        app.ranked = []
        app.sol = 80.0
        app._jupiter_quote_at = {}
        app._jupiter_quote_attempt_at = {}
        app._jupiter_quote_in_flight = set()
        app._jupiter_tick_in_flight = set()
        app._jupiter_dust_at = {}
        app._jupiter_status_at = time.time()
        app._jupiter_tasks = set()
        app._jupiter_background_tasks = {}
        app._jupiter_hot_task = None
        app._pool_last = {}

        async def _noop_async():
            pass

        async def held_fill(_mints):
            entered.set()
            await release.wait()
            return {}

        async def position_marks(mints):
            assert mint in mints
            return {mint: PriceMark(
                2.0, "jupiter-price-v3", 110.0, True)}

        monkeypatch.setattr(app, "_fetch_existing_fill_prices", held_fill)
        monkeypatch.setattr(app_mod.S, "jup_position_marks", position_marks)
        monkeypatch.setattr(
            app_mod.S, "jupiter_lane_configured", lambda _lane: False)
        task = asyncio.create_task(app._maintenance_cycle(snapshot))
        await entered.wait()
        app.trader.positions[mint] = marked_position
        await app._jupiter_priority_cycle()
        if app._jupiter_tasks:
            await asyncio.gather(*app._jupiter_tasks)
        release.set()
        await task

        assert app.prices[mint] == 2.0
        assert app._price_observed_at[mint] == 110.0

    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", ["held-price-fetch", "bag-pair-lookup"])
def test_worker_timeout_at_app_maintenance_boundaries_runs_newest_epoch(
        cfg, monkeypatch, boundary):
    async def scenario():
        entered = asyncio.Event()
        latest_finished = asyncio.Event()
        fetch_calls = 0
        pair_calls = 0

        class TraderStub:
            persist = False
            positions = ({"HELD": object()}
                         if boundary == "held-price-fetch" else {})
            micro_bags = ({"BAG": {
                "mint": "BAG", "route": "alive", "last_px": 2.0,
                "qty": 10.0, "pair_address": ""}}
                if boundary == "bag-pair-lookup" else {})
            shadow = SimpleNamespace(marks=[])

            async def refresh(self, prices, *_args):
                assert all(value > 0 for value in prices.values())

            def save(self):
                pass

        app = App.__new__(App)
        app.cfg = cfg
        app.cfg._d["exits"]["bag_fast_feed_min_usd"] = 1.0
        app.trader = TraderStub()
        app.scanner = SimpleNamespace(tokens={}, scans=1)
        app.audit = NullAudit()
        app.prices = ({"BAG": 2.0}
                      if boundary == "bag-pair-lookup" else {})
        app._price_observed_at = ({"BAG": 10.0}
                                  if boundary == "bag-pair-lookup" else {})
        app._publish_radar = lambda: None
        app._sync_pool_subs = lambda: None
        app._bag_pair_try = {}
        app.log = lambda *_: None

        async def fetch(_mints):
            nonlocal fetch_calls
            fetch_calls += 1
            if boundary == "held-price-fetch" and fetch_calls == 1:
                entered.set()
                await asyncio.Event().wait()
            return {}

        async def dex_pairs(mints):
            nonlocal pair_calls
            pair_calls += 1
            assert mints == ["BAG"]
            if boundary == "bag-pair-lookup" and pair_calls == 1:
                entered.set()
                await asyncio.Event().wait()
            return {}

        app._fetch_existing_fill_prices = fetch
        monkeypatch.setattr(app_mod.S, "dex_token_pairs", dex_pairs)

        async def run_one(item):
            await app._maintenance_cycle(item)
            if item.epoch == 2:
                latest_finished.set()

        worker = LatestMaintenanceWorker(run_one, timeout_s=0.03)
        stop = asyncio.Event()
        worker_task = asyncio.create_task(worker.run(stop))
        worker.offer(snapshot(1))
        await asyncio.wait_for(entered.wait(), timeout=1)
        worker.offer(snapshot(2))
        await asyncio.wait_for(latest_finished.wait(), timeout=1)
        await wait_until(lambda: worker.active_epoch is None)

        assert worker.timeouts == 1
        assert worker.active_epoch is None
        assert worker.pending_epoch is None
        assert worker.max_active == 1
        assert all(value > 0 for value in app.prices.values())
        if boundary == "bag-pair-lookup":
            assert app.trader.micro_bags["BAG"] == {
                "mint": "BAG", "route": "alive", "last_px": 2.0,
                "qty": 10.0, "pair_address": ""}
            assert pair_calls == 2
            assert app._bag_pair_try["BAG"] > 0

        stop.set()
        await worker_task

    asyncio.run(scenario())


# ---- 1A live-breach remediation (2026-08-30): load matrix, RED-first.
# 6 starts / 5 timeouts / 0 completions live — 340 bags, 163 missing
# decimals AND qty_raw, 308 probe-due; the per-bag paced mint_info calls
# could never fit an epoch.


class _AuditSpy:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


def _mint_account_b64(decimals: int) -> dict:
    import base64
    raw = bytes(44) + bytes([decimals]) + bytes(37)   # SPL mint layout
    return {"data": [base64.b64encode(raw).decode(), "base64"]}


class _BatchAccounts:
    """Counts protocol-level calls the way the real helper spends them:
    getMultipleAccounts is chunked at 100 (rpc.get_accounts_b64)."""

    def __init__(self, decimals: int = 9, fail: bool = False):
        self.decimals = decimals
        self.fail = fail
        self.calls: list[int] = []

    async def __call__(self, pubkeys):
        for i in range(0, len(pubkeys), 100):
            self.calls.append(len(pubkeys[i:i + 100]))
        if self.fail:
            raise OSError("rpc down")
        return [_mint_account_b64(self.decimals) for _ in pubkeys]


def _legacy_bag(mint: str, *, decimals=None, probe_t: float = 0.0) -> dict:
    now = time.time()
    bag = {"mint": mint, "symbol": mint[:4], "qty": 1234.0,
           "entry_price": 1.0, "keep_px": 1.0, "peak": 1.0,
           "last_px": 1.0, "last_px_t": now, "t": now,
           "from": "test", "kind": "micro", "pair_address": "",
           "probe_t": probe_t}
    if decimals is not None:
        bag["decimals"] = decimals
    return bag


def _bag_trader(cfg, n_bags: int, n_missing: int, *, batch,
                probe_sleep: float = 0.0):
    trader = Trader(cfg, cfg.data_dir)
    for i in range(n_bags):
        mint = f"BAG{i:05d}"
        trader.micro_bags[mint] = _legacy_bag(
            mint, decimals=(None if i < n_missing else 6))
    trader.batch_accounts = batch
    trader.mint_info_calls = []

    async def serial_mint_info(mint):
        trader.mint_info_calls.append(mint)
        return {"decimals": 9}

    trader.mint_info = serial_mint_info

    async def fast_probe(_mint, _qty, _decimals, _solp):
        if probe_sleep:
            await asyncio.sleep(probe_sleep)
        return "alive", 1.0               # at peak: the trail never fires

    trader._probe_exit_route = fast_probe
    return trader


def test_load_cold_start_resolves_decimals_via_batched_reads(cfg):
    """The live workload, cold: 340 bags / 163 missing decimals+qty_raw
    / all probe-due. The whole decimals backlog resolves through the
    batched account read in at most 3 protocol calls (163 -> 2), lands
    durably, and the maintenance path never pays a per-bag serial
    mint_info call. The probe journal keeps oscillating and the probe
    remainder drains to zero within a bounded number of epochs."""
    import os

    batch = _BatchAccounts(decimals=9)
    trader = _bag_trader(cfg, 340, 163, batch=batch)

    asyncio.run(trader.refresh({}, {}, 100.0))

    assert len(batch.calls) <= 3                    # 163 -> 2 chunk calls
    assert sum(batch.calls) == 163
    for i in range(163):
        bag = trader.micro_bags[f"BAG{i:05d}"]
        assert bag.get("decimals") == 9
        raw = bag.get("qty_raw")
        assert isinstance(raw, int) and raw > 0     # normalized durably
    assert trader.mint_info_calls == []             # no serial path, ever

    restarted = Trader(cfg, cfg.data_dir)           # durably persisted
    assert restarted.micro_bags["BAG00000"]["decimals"] == 9
    assert restarted.micro_bags["BAG00000"]["qty_raw"] > 0

    # steady state after the cold drain: near-zero batch spend
    before = len(batch.calls)
    asyncio.run(trader.refresh({}, {}, 100.0))
    assert len(batch.calls) == before

    # the probe remainder shrinks to zero within a few epochs, and the
    # probe journal keeps oscillating the whole way
    journal = os.path.join(cfg.data_dir, "bag-probe-checkpoints.jsonl")
    epochs = 0
    last_remaining = None
    while epochs < 20:
        remaining = int((trader.last_maintenance_remainder or {}).get(
            "probe_due") or 0)
        if last_remaining is not None:
            assert remaining < last_remaining       # monotonic drain
        last_remaining = remaining
        if remaining == 0:
            break
        size_before = os.path.getsize(journal)
        asyncio.run(trader.refresh({}, {}, 100.0))
        epochs += 1
        assert os.path.getsize(journal) > size_before
    assert last_remaining == 0
    assert epochs <= 15


def test_load_batch_failure_degrades_without_serial_calls(cfg):
    """A batch RPC failure is skipped, counted, and retried next epoch —
    it must NOT reintroduce 163 per-bag serial calls, and the epoch body
    still completes."""
    batch = _BatchAccounts(decimals=9, fail=True)
    trader = _bag_trader(cfg, 40, 20, batch=batch)
    audit = _AuditSpy()
    trader.audit = audit

    asyncio.run(trader.refresh({}, {}, 100.0))      # completes despite it

    assert trader.mint_info_calls == []             # never serial
    assert "decimals" not in trader.micro_bags["BAG00000"]
    deferred = [row for row in audit.rows
                if row.get("action") == "bag-decimals"
                and row.get("decision") == "defer"]
    assert deferred and deferred[0]["reason"] == "batch-failed"
    assert int((trader.last_maintenance_remainder or {}).get(
        "decimals_missing") or 0) == 20

    batch.fail = False                              # next epoch heals
    asyncio.run(trader.refresh({}, {}, 100.0))
    assert trader.micro_bags["BAG00000"]["decimals"] == 9
    assert int((trader.last_maintenance_remainder or {}).get(
        "decimals_missing") or 0) == 0
    assert trader.mint_info_calls == []


def test_load_epoch_completes_inside_soft_budget_with_remainder(cfg):
    """Budgeted graceful epochs: a workload that cannot fit finishes as
    a COMPLETED epoch with a remainder — never a timeout-cancel. The
    hard timeout stays as the pathological backstop only."""
    batch = _BatchAccounts(decimals=9)
    trader = _bag_trader(cfg, 60, 0, batch=batch, probe_sleep=0.05)
    cfg.exits._d["bag_probe_max_per_scan"] = 60     # unthrottled probes

    async def scenario():
        events = []
        worker = LatestMaintenanceWorker(
            run_one=run_epoch, timeout_s=5.0,
            on_event=lambda kind, _s: events.append(kind))
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        worker.offer(MaintenanceSnapshot.build(
            epoch=1, created_at=time.time(), sol_price=100.0,
            prices={}, tokens={}))
        for _ in range(200):
            if worker.completed or worker.timeouts:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await task
        return events, worker

    async def run_epoch(_snapshot):
        trader.maintenance_deadline_s = time.time() + 0.4  # soft budget
        await trader.refresh({}, {}, 100.0)

    started = time.time()
    events, worker = asyncio.run(scenario())
    assert worker.completed == 1
    assert worker.timeouts == 0                     # zero timeout rows
    assert "maintenance-done" in events
    assert time.time() - started < 5.0              # ended, not cancelled
    remaining = int((trader.last_maintenance_remainder or {}).get(
        "probe_due") or 0)
    assert remaining > 0                            # honest remainder
    probed = sum(1 for b in trader.micro_bags.values()
                 if float(b.get("probe_t") or 0.0) > 0)
    assert 0 < probed < 60                          # finished mid-list


def test_load_10x_bags_drain_monotonically_with_zero_timeouts(cfg):
    """10x the live workload: 3,400 bags, 1,630 missing decimals. The
    decimals backlog is 17 protocol calls once; every epoch completes
    gracefully; the probe remainder drains monotonically."""
    batch = _BatchAccounts(decimals=9)
    trader = _bag_trader(cfg, 3400, 1630, batch=batch)

    asyncio.run(trader.refresh({}, {}, 100.0))
    assert len(batch.calls) == 17                   # 1,630 / 100, once
    assert sum(batch.calls) == 1630
    assert trader.mint_info_calls == []

    remainders = [int((trader.last_maintenance_remainder or {}).get(
        "probe_due") or 0)]
    for _ in range(4):
        asyncio.run(trader.refresh({}, {}, 100.0))
        remainders.append(int((trader.last_maintenance_remainder or {})
                              .get("probe_due") or 0))
        assert len(batch.calls) == 17               # steady state: no spend
    assert all(b < a for a, b in zip(remainders, remainders[1:]))


def test_maintenance_evidence_carries_the_remainder(cfg):
    """The maintenance-done row now reports remaining=N so telemetry can
    watch it shrink to zero."""
    app = App.__new__(App)
    app.cfg = cfg
    app._maintenance_remainder = {"probe_due": 7, "decimals_missing": 0}
    evidence = app._maintenance_evidence(3)
    assert evidence["remaining"] == {"probe_due": 7, "decimals_missing": 0}


# ---- live hang hunt (2026-08-30): phase breadcrumb, RED-first.
# 5 starts / 5 timeouts at exactly 120.0s with remaining {} — the
# timeout row must NAME the phase that was running when the axe fell.


def test_timeout_row_names_the_hanging_phase(cfg):
    """A hang in a stubbed phase: the worker's timeout row carries
    {phase, phase_age_s, last_label} from the breadcrumb."""
    from memehound.maintenance import MaintenancePhase

    async def scenario():
        app = App.__new__(App)
        app.cfg = cfg
        audit = _AuditSpy()
        app.audit = audit
        app._maintenance_phase = MaintenancePhase()

        async def hangs(_snapshot):
            app._maintenance_phase.enter("price-fill", "jup-price-batch")
            await asyncio.sleep(30)

        worker = LatestMaintenanceWorker(
            run_one=hangs, timeout_s=0.2,
            on_event=app._maintenance_lifecycle_event)
        app._maintenance_worker = worker
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        worker.offer(MaintenanceSnapshot.build(
            epoch=1, created_at=time.time(), sol_price=100.0,
            prices={}, tokens={}))
        for _ in range(100):
            if worker.timeouts:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.05)          # call_soon audit flush
        stop.set()
        await task
        return audit

    audit = asyncio.run(scenario())
    rows = [r for r in audit.rows if r.get("action") == "maintenance-timeout"]
    assert rows, [r.get("action") for r in audit.rows]
    evidence = rows[0]["evidence"]
    assert evidence["phase"] == "price-fill"
    assert evidence["phase_age_s"] >= 0.2
    assert evidence["last_label"] == "jup-price-batch"


def test_refresh_marks_its_phases_in_order(cfg):
    """The trader half of the breadcrumb: refresh walks
    decimals-batch -> bag-probes -> mark-sweep -> position-exits, and
    the probe loop stamps a cheap per-await label."""
    from memehound.maintenance import MaintenancePhase

    batch = _BatchAccounts(decimals=9)
    trader = _bag_trader(cfg, 3, 1, batch=batch)
    recorder = MaintenancePhase()
    seen = []
    labels = []
    real_enter = recorder.enter
    real_label = recorder.label

    def spy_enter(phase, label=""):
        seen.append(phase)
        real_enter(phase, label)

    def spy_label(label):
        labels.append(label)
        real_label(label)

    recorder.enter = spy_enter
    recorder.label = spy_label
    trader.maintenance_phase = recorder

    asyncio.run(trader.refresh({}, {}, 100.0))

    assert seen == ["decimals-batch", "bag-probes", "mark-sweep",
                    "position-exits"]
    # each probe await stamped a cheap label while it ran (a later
    # enter() rightly clears it so a stale label can't smear a new phase)
    assert labels and all(lb.startswith("jup-quote:") for lb in labels)


def test_phase_snapshot_defaults_when_absent(cfg):
    """Fakes without the breadcrumb still produce lifecycle evidence."""
    app = App.__new__(App)
    app._maintenance_remainder = {}
    evidence = app._maintenance_evidence(1)
    assert evidence["phase"] is None
    assert evidence["phase_age_s"] is None
    assert evidence["last_label"] == ""


# ---- bounded maintenance admission (2026-08-30): the live daemon named
# the death (`phase: position-exits ... exit:E9YKkrxD` at the 120s axe,
# price-fill eating ~80s first). Every maintenance-context network item
# gets a wait_for at queue admission; a timed-out item is SKIPPED into
# the remainder and the epoch proceeds. Live-shaped matrix, RED-first.


def _in_maintenance():
    from memehound.maintenance import MAINTENANCE_CONTEXT
    return MAINTENANCE_CONTEXT


async def _hang(*_a, **_k):
    await asyncio.Event().wait()


def test_admission_is_unbounded_outside_maintenance_context():
    """The trade-path law: the SAME call outside maintenance context
    keeps unbounded semantics — admission never times out there."""
    from memehound.maintenance import admit_maintenance

    async def slow():
        await asyncio.sleep(0.3)
        return "answer"

    async def scenario():
        # outside: completes despite exceeding the admission timeout
        admitted, result = await admit_maintenance(slow(), 0.05)
        assert admitted is True and result == "answer"
        # inside: the identical call is bounded and skipped
        token = _in_maintenance().set(True)
        try:
            admitted, result = await admit_maintenance(slow(), 0.05)
        finally:
            _in_maintenance().reset(token)
        assert admitted is False and result is None

    asyncio.run(scenario())


def _saturation_trader(cfg, *, bags: int, positions: int,
                       quote_grants: int):
    """Real trader, real probe ladder, jup layer granting only the first
    `quote_grants` admissions then hanging forever — the live pacer
    saturation, shaped."""
    from memehound.models import Position

    cfg._d["maintenance_admission_timeout_s"] = 0.1
    batch = _BatchAccounts(decimals=9)
    trader = Trader(cfg, cfg.data_dir)
    for i in range(bags):
        mint = f"BAG{i:05d}"
        trader.micro_bags[mint] = _legacy_bag(mint, decimals=9)
        trader.micro_bags[mint]["qty_raw"] = 1_000_000_000
    trader.batch_accounts = batch
    state = {"granted": 0}

    async def jup_quote(*_a, **_k):
        if state["granted"] < quote_grants:
            state["granted"] += 1
            return {"outAmount": str(10 ** 9)}
        await asyncio.Event().wait()

    import memehound.trader as trader_mod
    for i in range(positions):
        mint = f"POS{i:02d}"
        trader.positions[mint] = Position(
            mint=mint, symbol=f"P{i}", qty=10.0, entry_price=1.0,
            opened=time.time(), pair_address=f"PAIR{i}", sol_in=0.1,
            usd_in=10.0, reason="test")
    return trader, trader_mod, jup_quote, state


def _run_refresh_in_context(trader, prices):
    async def scenario():
        token = _in_maintenance().set(True)
        try:
            await trader.refresh(prices, {}, 100.0)
        finally:
            _in_maintenance().reset(token)

    asyncio.run(scenario())


def test_saturated_admission_epoch_still_completes(cfg, monkeypatch):
    """NEVER-granting scheduler: the epoch completes within the soft
    budget with every network item skipped and counted — no single
    await can exceed the budget any more."""
    from memehound.maintenance import MaintenancePhase

    trader, trader_mod, jup_quote, _state = _saturation_trader(
        cfg, bags=8, positions=2, quote_grants=0)
    monkeypatch.setattr(trader_mod.S, "jup_quote", jup_quote)
    monkeypatch.setattr(trader, "_exit_ladder", _hang)  # the live hang
    recorder = MaintenancePhase()
    trader.maintenance_phase = recorder
    prices = {m: 1.0 for m in trader.positions}     # ladder is reachable

    started = time.time()
    _run_refresh_in_context(trader, prices)

    assert time.time() - started < 5.0              # ended, never hung
    skips = recorder.skips
    assert skips.get("bag-probes", 0) == 8          # every probe skipped
    assert skips.get("position-exits", 0) == 2      # both passes skipped
    assert trader.last_maintenance_remainder["admission_skips"] == dict(
        skips)
    assert set(trader.positions) == {"POS00", "POS01"}   # untouched
    for i in range(8):                              # unknown, never dead
        bag = trader.micro_bags[f"BAG{i:05d}"]
        assert bag.get("route") == "unknown"
        assert "no_route_since" not in bag


def test_half_saturated_admission_makes_partial_progress(
        cfg, monkeypatch):
    trader, trader_mod, jup_quote, state = _saturation_trader(
        cfg, bags=6, positions=0, quote_grants=3)
    monkeypatch.setattr(trader_mod.S, "jup_quote", jup_quote)
    from memehound.maintenance import MaintenancePhase
    recorder = MaintenancePhase()
    trader.maintenance_phase = recorder

    _run_refresh_in_context(trader, {})

    alive = sum(1 for b in trader.micro_bags.values()
                if b.get("route") == "alive")
    assert alive == 3                               # partial progress
    assert recorder.skips.get("bag-probes", 0) == 3
    assert state["granted"] == 3


def test_unsaturated_admission_changes_nothing(cfg, monkeypatch):
    trader, trader_mod, jup_quote, _state = _saturation_trader(
        cfg, bags=5, positions=0, quote_grants=10 ** 6)
    monkeypatch.setattr(trader_mod.S, "jup_quote", jup_quote)
    from memehound.maintenance import MaintenancePhase
    recorder = MaintenancePhase()
    trader.maintenance_phase = recorder

    _run_refresh_in_context(trader, {})

    assert recorder.skips == {}                     # zero skips
    assert all(b.get("route") == "alive"
               for b in trader.micro_bags.values())


def test_maintenance_skip_leaves_position_fast_path_eligible(
        cfg, monkeypatch):
    """Safety pin: exit-ladder skips are acceptable ONLY because the
    primary exit engines are untouched — a skipped maintenance pass
    leaves the position immediately eligible outside the context."""
    trader, trader_mod, jup_quote, _state = _saturation_trader(
        cfg, bags=0, positions=1, quote_grants=0)
    ladder_runs = []

    async def hanging_ladder(*_a, **_k):
        await asyncio.Event().wait()

    monkeypatch.setattr(trader, "_exit_ladder", hanging_ladder)
    prices = {"POS00": 1.0}
    _run_refresh_in_context(trader, prices)         # maintenance skips it
    assert "POS00" in trader.positions

    async def recording_ladder(mint, *_a, **_k):
        ladder_runs.append(mint)

    monkeypatch.setattr(trader, "_exit_ladder", recording_ladder)

    async def fast_path():
        # the tick/fast lane runs OUTSIDE maintenance context: unbounded
        pos = trader.positions["POS00"]
        await trader._refresh_position_pass(
            "POS00", pos, {}, prices, 100.0, time.time())

    asyncio.run(fast_path())
    assert ladder_runs == ["POS00"]                 # exits ran instantly


def test_saturated_cycle_emits_done_with_phase_progression(
        cfg, monkeypatch):
    """Worker-level, saturated: the epoch lands as maintenance-done (not
    timeout) and the breadcrumb walked every trader phase."""
    from memehound.maintenance import MaintenancePhase

    trader, trader_mod, jup_quote, _state = _saturation_trader(
        cfg, bags=4, positions=1, quote_grants=0)
    monkeypatch.setattr(trader_mod.S, "jup_quote", jup_quote)
    monkeypatch.setattr(trader, "_exit_ladder", _hang)
    recorder = MaintenancePhase()
    phases = []
    real_enter = recorder.enter
    recorder.enter = lambda p, label="": (phases.append(p),
                                          real_enter(p, label))
    trader.maintenance_phase = recorder

    async def run_epoch(_snapshot):
        token = _in_maintenance().set(True)
        try:
            await trader.refresh({m: 1.0 for m in trader.positions},
                                 {}, 100.0)
        finally:
            _in_maintenance().reset(token)

    async def scenario():
        events = []
        worker = LatestMaintenanceWorker(
            run_one=run_epoch, timeout_s=5.0,
            on_event=lambda kind, _s: events.append(kind))
        stop = asyncio.Event()
        task = asyncio.create_task(worker.run(stop))
        worker.offer(MaintenanceSnapshot.build(
            epoch=1, created_at=time.time(), sol_price=100.0,
            prices={}, tokens={}))
        for _ in range(200):
            if worker.completed or worker.timeouts:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await task
        return events, worker

    events, worker = asyncio.run(scenario())
    assert worker.completed == 1 and worker.timeouts == 0
    assert "maintenance-done" in events
    assert phases == ["decimals-batch", "bag-probes", "mark-sweep",
                      "position-exits"]


def test_cycle_price_fill_skip_completes_and_counts(cfg, monkeypatch):
    """App half: a never-granting price-fill is skipped into the
    remainder and the cycle proceeds to refresh and completion."""
    from types import SimpleNamespace

    from memehound import app as app_mod
    from memehound.audit import NullAudit
    from memehound.maintenance import MaintenancePhase

    async def scenario():
        calls = []

        class FakeTrader:
            persist = False
            positions = {"P": object()}
            micro_bags = {}
            shadow = SimpleNamespace(marks=[])
            last_maintenance_remainder = {}

            async def refresh(self, prices, tokens, solp):
                calls.append("refresh")

            def save(self):
                calls.append("save")

        app = App.__new__(App)
        app.cfg = cfg
        cfg._d["maintenance_admission_timeout_s"] = 0.1
        app.trader = FakeTrader()
        app.scanner = SimpleNamespace(tokens={}, scans=1)
        app.audit = NullAudit()
        app.prices = {}
        app._price_observed_at = {}
        app._maintenance_phase = MaintenancePhase()

        async def resolve_bags():
            calls.append("resolve-bags")

        app._resolve_bag_pairs = resolve_bags
        app._sync_pool_subs = lambda: None
        app._publish_radar = lambda: None
        app._prune_prices = lambda: None
        monkeypatch.setattr(app, "_fetch_existing_fill_prices", _hang)

        snapshot = MaintenanceSnapshot.build(
            epoch=1, created_at=time.time(), sol_price=100.0,
            prices={}, tokens={})
        started = time.time()
        await app._maintenance_cycle(snapshot)
        assert time.time() - started < 3.0
        assert "refresh" in calls and "save" in calls
        assert app._maintenance_phase.skips.get("price-fill", 0) >= 1
        evidence = app._maintenance_evidence(1)
        assert evidence["admission_skips"].get("price-fill", 0) >= 1

    asyncio.run(scenario())
