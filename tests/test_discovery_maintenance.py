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
from memehound.models import Token
from memehound.app import App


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
            ("save",), ("radar",), "resolve-bags", ("sync-pools",)]

    async def _record_async(calls, label):
        calls.append(label)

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
        # A fill miss must not fall back to the stale held snapshot token.
        assert refresh_tokens["M"].price_usd == 0.0
        assert refresh_tokens["U"].price_usd == 0.0
        assert refresh_tokens["D"].price_usd == 4.0
        assert x_price == 0.0
        assert x_token_price == 0.0
        assert snapshot.tokens["M"].price_usd == 1.0
        assert snapshot.tokens["U"].price_usd == 2.0
        assert app.prices == {
            "M": 9.0, "D": 4.0, "X": 3.0, "P": 5.0}
        assert app._price_observed_at == {
            "M": 99.0, "D": 91.0, "X": 92.0, "P": 200.0}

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
        assert calls[1][2]["M"].price_usd == 0.0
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
        assert epoch_rows[0]["deadline_miss_s"] == 5.0
        assert "cadence_hit" not in epoch_rows[0]
        misses = [fields["evidence"]
                  for stage, action, fields in app.audit.rows
                  if stage == "runtime"
                  and action == "discovery-deadline-miss"]
        assert len(misses) == 1
        assert misses[0]["deadline_miss_s"] == 5.0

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
