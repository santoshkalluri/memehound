import asyncio

import pytest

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
