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
