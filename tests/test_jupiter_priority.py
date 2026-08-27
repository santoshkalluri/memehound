"""Contract tests for the four-organization Jupiter pricing scheduler."""
import asyncio
import math
import time
from types import SimpleNamespace

import httpx
import pytest

from memehound import config
from memehound import sources as S
from memehound.http import Http
from memehound.jupiter_priority import (
    DEVELOPER,
    FREE_CANDIDATES,
    FREE_DUST_A,
    FREE_DUST_B,
    JupiterPriorityScheduler,
    PriceMark,
    developer_background_batches,
    prioritize_dust,
    prioritize_positions,
    record_quote_observation,
    select_position_quotes,
)

_REAL_JUP_PRICES = S.jup_prices


def run(coro):
    return asyncio.run(coro)


async def scheduled_fake(kw, operation):
    """Let HTTP fakes preserve the production per-attempt scheduler edge."""
    return await kw["schedule_attempt"](operation)


def test_four_organizations_have_independent_pacing():
    scheduler = JupiterPriorityScheduler(
        {DEVELOPER: "dev", FREE_CANDIDATES: "f1",
         FREE_DUST_A: "f2", FREE_DUST_B: "f3"},
        developer_rps=9.0, free_rps=1.0,
    )

    assert scheduler.lane(DEVELOPER).interval_s == 1 / 9
    assert scheduler.lane(FREE_CANDIDATES).interval_s == 1.0
    assert scheduler.lane(FREE_DUST_A).next_at == 0.0
    scheduler.lane(FREE_DUST_A).next_at = 11.0
    assert scheduler.lane(FREE_DUST_B).next_at == 0.0


def test_developer_queue_is_strict_priority_and_fifo_within_priority():
    scheduler = JupiterPriorityScheduler({DEVELOPER: "dev"})
    scheduler.enqueue_for_test(DEVELOPER, "background", "bg-old")
    scheduler.enqueue_for_test(DEVELOPER, "normal_position", "normal")
    scheduler.enqueue_for_test(DEVELOPER, "actual_trade", "sell")
    scheduler.enqueue_for_test(DEVELOPER, "urgent_position", "urgent")
    scheduler.enqueue_for_test(DEVELOPER, "background", "bg-new")

    assert [scheduler.pop_for_test(DEVELOPER) for _ in range(5)] == [
        "sell", "urgent", "normal", "bg-old", "bg-new"]


def test_slow_http_does_not_reduce_developer_start_rate_and_inflight_is_bounded():
    async def exercise():
        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev"}, developer_rps=9.0, max_in_flight=6)
        starts = []
        active = peak = 0

        async def operation():
            nonlocal active, peak
            starts.append(time.monotonic())
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.40)
            active -= 1
            return True

        await asyncio.gather(*(scheduler.request(
            DEVELOPER, "normal_position", operation) for _ in range(9)))
        return starts, peak, scheduler.snapshot()

    starts, peak, snapshot = run(exercise())
    assert starts[-1] - starts[0] < 1.05
    assert 2 <= peak <= 6
    assert snapshot["_total"]["peak_in_flight"] <= 6


def test_actual_trade_jumps_queued_background_and_keeps_reserved_capacity():
    async def exercise():
        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev"}, developer_rps=9.0, max_in_flight=2,
            background_max_wait_s=0.1)
        first_started = asyncio.Event()
        release = asyncio.Event()
        order = []

        async def op(name, block=False):
            order.append(name)
            if block:
                first_started.set()
                await release.wait()
            return name

        first = asyncio.create_task(scheduler.request(
            DEVELOPER, "background", lambda: op("bg-active", True)))
        await first_started.wait()
        queued = asyncio.create_task(scheduler.request(
            DEVELOPER, "background", lambda: op("bg-queued")))
        trade = asyncio.create_task(scheduler.request(
            DEVELOPER, "actual_trade", lambda: op("trade")))
        await asyncio.sleep(0.2)
        release.set()
        await asyncio.gather(first, queued, trade)
        return order

    assert run(exercise()) == ["bg-active", "trade", "bg-queued"]


def test_position_mark_has_a_separate_slot_from_slow_background():
    async def exercise():
        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev", FREE_CANDIDATES: "free-candidates",
             FREE_DUST_A: "free-a"}, developer_rps=1000.0,
            free_rps=1000.0, max_in_flight=4,
            background_max_wait_s=0.1)
        release = asyncio.Event()
        active = 0
        backgrounds_started = asyncio.Event()
        mark_started = asyncio.Event()
        trade_started = asyncio.Event()

        async def background():
            nonlocal active
            active += 1
            if active >= 2:
                backgrounds_started.set()
            await release.wait()
            active -= 1

        async def mark():
            mark_started.set()
            await release.wait()

        async def trade():
            trade_started.set()
            await release.wait()

        backgrounds = [asyncio.create_task(scheduler.request(
            lane, "background", background)) for lane in (
                DEVELOPER, FREE_CANDIDATES, FREE_DUST_A)]
        await backgrounds_started.wait()
        await asyncio.sleep(0.02)
        position_mark = asyncio.create_task(scheduler.request(
            DEVELOPER, "position_mark", mark))
        await asyncio.sleep(0.20)
        mark_started_before_release = mark_started.is_set()
        actual_trade = asyncio.create_task(scheduler.request(
            DEVELOPER, "actual_trade", trade))
        await asyncio.wait_for(trade_started.wait(), 0.5)
        release.set()
        await asyncio.gather(*backgrounds, position_mark, actual_trade)
        return mark_started_before_release, scheduler.snapshot()

    mark_started, status = run(exercise())
    assert mark_started is True
    assert status[DEVELOPER]["priorities"]["position_mark"] == 1
    assert status["_total"]["peak_in_flight"] <= 4


def test_saturated_backlog_reports_oldest_work_and_cadence_degradation():
    async def exercise():
        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev"}, developer_rps=9.0, max_in_flight=2)
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocking():
            started.set()
            await release.wait()

        first = asyncio.create_task(scheduler.request(
            DEVELOPER, "background", blocking))
        await started.wait()
        second = asyncio.create_task(scheduler.request(
            DEVELOPER, "background", lambda: asyncio.sleep(0)))
        await asyncio.sleep(0.25)
        status = scheduler.snapshot()[DEVELOPER]
        release.set()
        await asyncio.gather(first, second)
        return status

    status = run(exercise())
    assert status["backlog"] == 1
    assert status["oldest_backlog_age_s"] >= 0.20
    assert status["degraded_cadence_s"] > 0.05


def test_aged_background_gets_bounded_service_under_permanent_normal_load():
    async def exercise():
        now = 0.0
        order = []

        def clock():
            return now

        async def sleeper(delay):
            nonlocal now
            now += delay
            await asyncio.sleep(0)

        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev"}, clock=clock, sleeper=sleeper)

        async def operation(name):
            order.append(name)

        tasks = [asyncio.create_task(scheduler.request(
            DEVELOPER, "background", lambda: operation("background")))]
        tasks += [asyncio.create_task(scheduler.request(
            DEVELOPER, "normal_position",
            lambda index=index: operation(f"normal-{index}")))
            for index in range(100)]
        await asyncio.gather(*tasks)
        return order

    order = run(exercise())
    background_at = order.index("background")
    assert 0 < background_at <= 50
    assert any(name.startswith("normal-") for name in order[background_at + 1:])


def test_cancelled_queued_request_is_removed_and_never_executed():
    async def exercise():
        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev"}, developer_rps=9.0, max_in_flight=2)
        release = asyncio.Event()
        started = asyncio.Event()
        zombie_ran = False

        async def blocking():
            started.set()
            await release.wait()

        async def zombie():
            nonlocal zombie_ran
            zombie_ran = True

        first = asyncio.create_task(scheduler.request(
            DEVELOPER, "background", blocking))
        await started.wait()
        queued = asyncio.create_task(scheduler.request(
            DEVELOPER, "background", zombie))
        while scheduler.snapshot()[DEVELOPER]["backlog"] < 1:
            await asyncio.sleep(0)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        backlog_after_cancel = scheduler.snapshot()[DEVELOPER]["backlog"]
        release.set()
        await first
        await asyncio.sleep(0.15)
        return backlog_after_cancel, zombie_ran, scheduler.snapshot()

    backlog, zombie_ran, status = run(exercise())
    assert backlog == 0
    assert zombie_ran is False
    assert status[DEVELOPER]["calls"] == 1


def test_cancelled_inflight_request_stops_work_and_releases_capacity():
    async def exercise():
        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev"}, developer_rps=1000.0, max_in_flight=2)
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def blocking():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        request = asyncio.create_task(scheduler.request(
            DEVELOPER, "background", blocking))
        await started.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await asyncio.wait_for(stopped.wait(), 1.0)
        while scheduler.snapshot()["_total"]["in_flight"]:
            await asyncio.sleep(0)
        follow_up = await scheduler.request(
            DEVELOPER, "normal_position", lambda: asyncio.sleep(0, result="ok"))
        return follow_up, scheduler.snapshot()

    follow_up, status = run(exercise())
    assert follow_up == "ok"
    assert status["_total"]["in_flight"] == 0
    assert status[DEVELOPER]["calls"] == 2


def test_cancelled_pacing_request_does_not_leave_or_strand_a_worker():
    async def exercise():
        sleeping = asyncio.Event()
        release_sleep = asyncio.Event()

        async def sleeper(_delay):
            sleeping.set()
            await release_sleep.wait()

        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev"}, developer_rps=9.0, sleeper=sleeper)
        assert await scheduler.request(
            DEVELOPER, "normal_position",
            lambda: asyncio.sleep(0, result="first")) == "first"
        queued = asyncio.create_task(scheduler.request(
            DEVELOPER, "background",
            lambda: asyncio.sleep(0, result="cancelled")))
        await sleeping.wait()
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        replacement = asyncio.create_task(scheduler.request(
            DEVELOPER, "normal_position",
            lambda: asyncio.sleep(0, result="replacement")))
        release_sleep.set()
        result = await asyncio.wait_for(replacement, 1.0)
        await asyncio.sleep(0)
        return result, scheduler.lane(DEVELOPER).worker, scheduler.snapshot()

    result, worker, status = run(exercise())
    assert result == "replacement"
    assert worker is None or worker.done()
    assert status[DEVELOPER]["backlog"] == 0
    assert status[DEVELOPER]["calls"] == 2


def test_waiting_free_lane_gets_next_nontrade_capacity_from_developer():
    async def exercise():
        scheduler = JupiterPriorityScheduler(
            {DEVELOPER: "dev", FREE_CANDIDATES: "free"},
            developer_rps=9.0, free_rps=1.0, max_in_flight=5)
        releases = [asyncio.Event() for _ in range(4)]
        active = asyncio.Event()
        active_count = 0

        async def developer_operation(index):
            nonlocal active_count
            active_count += 1
            if active_count == 3:
                active.set()
            await releases[index].wait()

        dev_tasks = [asyncio.create_task(scheduler.request(
            DEVELOPER, "normal_position",
            lambda index=index: developer_operation(index)))
            for index in range(4)]
        try:
            await asyncio.wait_for(active.wait(), timeout=0.50)
        except asyncio.TimeoutError:
            for release in releases:
                release.set()
            await asyncio.gather(*dev_tasks)
            raise AssertionError("three ordinary requests never became active")
        free_started = asyncio.Event()

        async def free_operation():
            free_started.set()

        free_task = asyncio.create_task(scheduler.request(
            FREE_CANDIDATES, "candidate_enrichment", free_operation))
        await asyncio.sleep(0.02)
        releases[0].set()
        try:
            await asyncio.wait_for(free_started.wait(), timeout=0.30)
            got_next_slot = True
        except asyncio.TimeoutError:
            got_next_slot = False
        finally:
            for release in releases:
                release.set()
            await asyncio.gather(*dev_tasks, free_task)
        return got_next_slot

    assert run(exercise()) is True


def test_duplicate_role_credentials_are_rejected_without_echoing_secret():
    with pytest.raises(ValueError) as exc:
        JupiterPriorityScheduler(
            {DEVELOPER: "same-secret", FREE_CANDIDATES: "same-secret"})
    assert "same-secret" not in str(exc.value)


def test_scheduler_paces_and_accounts_every_jupiter_http_retry(monkeypatch):
    starts = []

    def handler(_request):
        starts.append(time.monotonic())
        if len(starts) < 3:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json={"outAmount": "7"})

    http = Http()
    http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler))
    monkeypatch.setattr(S, "HTTP", http)
    monkeypatch.setattr("memehound.http.random.random", lambda: 0.0)
    S.configure_jupiter({DEVELOPER: "dev"}, developer_rps=9.0)

    quote = run(S.jup_quote(
        "IN", "OUT", 1, priority="actual_trade"))

    assert quote == {"outAmount": "7"}
    assert len(starts) == 3
    assert min(b - a for a, b in zip(starts, starts[1:])) >= 0.09
    status = S.jupiter_status()[DEVELOPER]
    assert status["calls"] == 3
    assert status["priorities"] == {"actual_trade": 3}
    run(http.close())


def test_swap_retries_keep_actual_trade_priority_and_attempt_accounting(
        monkeypatch):
    calls = 0

    def handler(_request):
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json={"swapTransaction": "signed"})

    http = Http()
    http._client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler))
    monkeypatch.setattr(S, "HTTP", http)
    monkeypatch.setattr("memehound.http.random.random", lambda: 0.0)
    S.configure_jupiter({DEVELOPER: "dev"}, developer_rps=9.0)

    assert run(S.jup_swap({"quoteResponse": {}})) == {
        "swapTransaction": "signed"}
    status = S.jupiter_status()[DEVELOPER]
    assert calls == 3
    assert status["calls"] == 3
    assert status["priorities"] == {"actual_trade": 3}
    run(http.close())


def test_position_prices_are_fresh_batched_to_50_and_bypass_cache(monkeypatch):
    calls = []

    async def fake(url, **_kw):
        ids = url.split("ids=", 1)[1].split(",")
        calls.append(ids)
        return {mint: {"usdPrice": "1.25"} for mint in ids}

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    monkeypatch.setattr(S, "jup_prices", _REAL_JUP_PRICES)
    S.configure_jupiter({DEVELOPER: "dev"}, developer_rps=1000)
    S._jup_price_cache["P0"] = (99.0, 10**12)

    got = run(S.jup_position_marks([f"P{i}" for i in range(40)]))
    assert len(calls) == 1
    assert len(calls[0]) == 40
    assert got["P0"].value == 1.25
    assert got["P0"].fresh is True


def test_position_marks_preserve_jupiter_liquidity_and_token_metadata(
        monkeypatch):
    async def fake(_url, **_kw):
        return {"P": {"usdPrice": "1.25", "liquidity": "4321.5",
                      "decimals": 6, "blockId": 987,
                      "createdAt": "2026-08-11T00:00:00Z"}}

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter({DEVELOPER: "dev"}, developer_rps=1000)

    mark = run(S.jup_position_marks(["P"], now=200.0))["P"]

    assert mark.value == 1.25
    assert mark.liquidity_usd == 4321.5
    assert mark.decimals == 6
    assert mark.block_id == 987
    assert mark.created_at == "2026-08-11T00:00:00Z"


def test_40_position_mark_batch_keeps_sol_and_primes_sol_cache(monkeypatch):
    calls = []

    async def fake(url, **_kw):
        ids = url.split("ids=", 1)[1].split(",")
        calls.append(ids)
        return {mint: {"usdPrice": (150.0 if mint == S.SOL_MINT else 1.0)}
                for mint in ids}

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter({DEVELOPER: "dev"}, developer_rps=9.0)
    S._sol_price_cache = (0.0, 0.0)
    requested = [f"P{i}" for i in range(40)] + [S.SOL_MINT]

    marks = run(S.jup_position_marks(requested))
    cached_sol = run(S.sol_price())

    assert len(calls) == 1
    assert len(calls[0]) == 41
    assert calls[0][-1] == S.SOL_MINT
    assert marks[S.SOL_MINT].value == 150.0
    assert cached_sol == 150.0


def test_cold_sol_price_uses_candidate_free_not_developer(monkeypatch):
    seen = []

    async def fake(url, **kw):
        seen.append((url, kw["headers"]))
        async def operation():
            return {S.SOL_MINT: {"usdPrice": 150.0}}
        return await scheduled_fake(kw, operation)

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    monkeypatch.setattr(S, "jup_prices", _REAL_JUP_PRICES)
    S.configure_jupiter(
        {DEVELOPER: "dev", FREE_CANDIDATES: "free",
         FREE_DUST_A: "dust-a", FREE_DUST_B: "dust-b"})
    S._sol_price_cache = (0.0, 0.0)
    S._sol_price_retry_at = 0.0
    S._jup_price_cache.pop(S.SOL_MINT, None)
    S._jup_price_miss_cache.pop(S.SOL_MINT, None)

    assert run(S.sol_price()) == 150.0
    assert len(seen) == 1
    assert seen[0][1] == {"x-api-key": "free"}
    status = S.jupiter_status()
    assert status[DEVELOPER]["calls"] == 0
    assert status[FREE_CANDIDATES]["calls"] == 1


def test_background_price_batch_uses_its_named_free_organization(monkeypatch):
    seen = {}

    async def fake(url, **kw):
        seen["url"] = url
        seen["headers"] = kw["headers"]
        seen["pace"] = kw.get("pace")
        return {"HOT": {"usdPrice": 3}}

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter(
        {DEVELOPER: "dev", FREE_CANDIDATES: "candidate-key"},
        developer_rps=1000, free_rps=1000)
    got = run(S.jup_fresh_prices(["HOT"], lane=FREE_CANDIDATES))

    assert got == {"HOT": 3.0}
    assert seen["headers"] == {"x-api-key": "candidate-key"}
    assert seen["pace"] is False


def test_candidate_roundtrip_uses_only_candidate_free_organization(monkeypatch):
    seen = []

    async def fake(url, **kw):
        seen.append((url, kw["headers"]))
        async def operation():
            return {"outAmount": "100000000"}
        return await scheduled_fake(kw, operation)

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter(
        {DEVELOPER: "dev", FREE_CANDIDATES: "candidate-key",
         FREE_DUST_A: "dust-a", FREE_DUST_B: "dust-b"},
        developer_rps=9.0, free_rps=1.0)

    got = run(S.roundtrip_pct(
        "MINT", 0.1, lane=FREE_CANDIDATES,
        priority="candidate_enrichment"))

    assert got == 100.0
    assert len(seen) == 2
    assert all(headers == {"x-api-key": "candidate-key"}
               for _url, headers in seen)
    status = S.jupiter_status()
    assert status[DEVELOPER]["calls"] == 0
    assert status[FREE_CANDIDATES]["calls"] == 2
    assert status[FREE_CANDIDATES]["priorities"] == {
        "candidate_enrichment": 2}


def test_429_is_counted_only_on_the_organization_that_received_it(monkeypatch):
    async def fake(_url, **kw):
        kw["on_rate_limit"]()
        return None

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter(
        {DEVELOPER: "dev", FREE_CANDIDATES: "candidate-key",
         FREE_DUST_A: "dust-a", FREE_DUST_B: "dust-b"},
        developer_rps=1000, free_rps=1000)
    run(S.jup_fresh_prices(["HOT"], lane=FREE_CANDIDATES))

    status = S.jupiter_status()
    assert status[FREE_CANDIDATES]["rate_limits"] == 1
    assert status[DEVELOPER]["rate_limits"] == 0
    assert status[FREE_DUST_A]["rate_limits"] == 0
    assert status[FREE_DUST_B]["rate_limits"] == 0


def test_missing_free_lane_never_falls_back_to_developer(monkeypatch):
    calls = []

    async def fake(*_args, **_kw):
        calls.append(True)

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter({DEVELOPER: "dev"})
    with pytest.raises(RuntimeError, match="free-candidates"):
        run(S.jup_fresh_prices(["HOT"], lane=FREE_CANDIDATES))
    assert calls == []


def test_any_named_role_disables_legacy_fallback(monkeypatch):
    seen = []

    async def fake(url, **kw):
        seen.append((url, kw))
        return {"HOT": {"usdPrice": 2.0}}

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    monkeypatch.setattr(S, "JUPITER_KEY", "legacy-key")
    monkeypatch.setattr(S, "JUPITER_KEY_2", "")
    S.configure_jupiter({FREE_CANDIDATES: "named-free"}, free_rps=1000)

    assert run(S.jup_fresh_prices(
        ["HOT"], lane=FREE_CANDIDATES)) == {"HOT": 2.0}
    assert seen[0][0].startswith("https://api.jup.ag/")
    assert seen[0][1]["headers"] == {"x-api-key": "named-free"}
    with pytest.raises(RuntimeError, match="developer"):
        run(S.jup_quote("A", "B", 1))
    assert len(seen) == 1


def test_price_v3_never_emits_nonfinite_or_false_zero(monkeypatch):
    S._jup_price_cache.clear()
    S._jup_price_cache["OLD"] = (2.5, 100.0)

    async def fake(_url, **_kw):
        return {"ZERO": {"usdPrice": 0},
                "NAN": {"usdPrice": float("nan")},
                "INF": {"usdPrice": float("inf")}}

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter({DEVELOPER: "dev"}, developer_rps=1000)
    marks = run(S.jup_position_marks(["OLD", "ZERO", "NAN", "INF"],
                                      now=200.0))

    assert marks["OLD"] == PriceMark(2.5, "jupiter-price-v3", 100.0, False)
    assert set(marks) == {"OLD"}
    assert all(mark.value > 0 and math.isfinite(mark.value)
               for mark in marks.values())


def test_dust_round_robin_has_no_starvation():
    scheduler = JupiterPriorityScheduler(
        {FREE_DUST_A: "f2", FREE_DUST_B: "f3"})
    mints = [f"D{i:03d}" for i in range(500)]
    batches = scheduler.dust_batches(mints, batch_size=50, rounds=5)

    assert len(batches) == 10
    assert {lane for lane, _ in batches} == {FREE_DUST_A, FREE_DUST_B}
    assert [mint for _lane, batch in batches for mint in batch] == mints


def test_research_priority_promotes_value_activity_and_eventually_old_items():
    rows = [
        {"mint": "SHADOW", "kind": "shadow", "last_checked": 0},
        {"mint": "PAPER", "kind": "paper", "last_checked": 95},
        {"mint": "ACTIVE", "kind": "research", "activity_at": 99,
         "last_checked": 98},
        {"mint": "VALUE", "kind": "research", "value_usd": 12,
         "last_checked": 97},
    ]
    assert prioritize_dust(rows, now=100, starvation_s=1000) == [
        "VALUE", "ACTIVE", "PAPER", "SHADOW"]
    assert prioritize_dust(rows, now=200, starvation_s=150)[0] == "SHADOW"


def test_risky_positions_precede_healthy_then_healthy_rotate_fairly():
    rows = [
        {"mint": "HEALTHY_NEWER_QUOTE", "opened": 0,
         "last_quote": 90, "pnl_pct": 20},
        {"mint": "NEAR_STOP", "opened": 0, "last_quote": 99,
         "pnl_pct": -18, "stop_pct": -20},
        {"mint": "POOL_MOVED", "opened": 0, "last_quote": 98,
         "pool_activity_at": 99, "pnl_pct": 10},
        {"mint": "HEALTHY_OLDER_QUOTE", "opened": 0,
         "last_quote": 10, "pnl_pct": 30},
    ]
    ordered = prioritize_positions(rows, now=100)
    assert set(ordered[:2]) == {"NEAR_STOP", "POOL_MOVED"}
    assert ordered[2:] == ["HEALTHY_OLDER_QUOTE", "HEALTHY_NEWER_QUOTE"]


def test_persistent_risky_positions_cannot_starve_healthy_full_book():
    rows = [
        {"mint": f"R{i}", "risky": True, "last_quote": 0.0}
        for i in range(8)
    ] + [
        {"mint": f"H{i}", "risky": False, "last_quote": 0.0}
        for i in range(32)
    ]
    healthy_seen = {}
    for second in range(1, 33):
        selected = select_position_quotes(rows, limit=8)
        for row in rows:
            if row["mint"] in selected:
                row["last_quote"] = float(second)
                if row["mint"].startswith("H"):
                    healthy_seen.setdefault(row["mint"], second)
    assert len(healthy_seen) == 32
    assert max(healthy_seen.values()) <= 32


def test_all_healthy_positions_rotate_in_five_cycles():
    rows = [{"mint": f"H{i}", "risky": False, "last_quote": 0.0}
            for i in range(40)]
    seen = set()
    for second in range(1, 6):
        selected = select_position_quotes(rows, limit=8)
        seen.update(selected)
        for row in rows:
            if row["mint"] in selected:
                row["last_quote"] = float(second)
    assert len(seen) == 40


def test_idle_developer_capacity_is_borrowed_by_background():
    background = [f"B{i}" for i in range(500)]
    assert developer_background_batches(
        position_batch=True, quote_calls=8, mints=background) == []
    borrowed = developer_background_batches(
        position_batch=True, quote_calls=2, mints=background)
    assert len(borrowed) == 6
    assert all(len(batch) == 50 for batch in borrowed)
    assert developer_background_batches(
        position_batch=False, quote_calls=0, mints=background
    ) == [background[i:i + 50] for i in range(0, 450, 50)]


def test_pending_position_quotes_are_not_idle_developer_capacity():
    assert developer_background_batches(
        position_batch=True, quote_calls=0, pending_quote_calls=36,
        mints=[f"B{i}" for i in range(500)]) == []


def test_default_concurrent_position_ceiling_is_40(tmp_path):
    cfg = config.load(str(tmp_path / "missing.yaml"))
    assert cfg.copy.max_open_positions == 40
    assert cfg.copy.paper_max_open_positions == 40


def test_live_quote_is_developer_authenticated_and_key_is_not_observable(monkeypatch):
    seen = {}

    async def fake(url, **kw):
        seen["url"] = url
        seen["headers"] = kw["headers"]
        return {"outAmount": "7"}

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter({DEVELOPER: "secret-dev"}, developer_rps=1000)
    got = run(S.jup_quote("A", "B", 123, priority="actual_trade"))

    assert got == {"outAmount": "7"}
    assert seen["url"].startswith("https://api.jup.ag/")
    assert seen["headers"] == {"x-api-key": "secret-dev"}
    assert "secret-dev" not in repr(S.jupiter_status())


def test_failed_quote_does_not_advance_quote_age():
    observed = {"M": 10.0}
    assert not record_quote_observation(observed, "M", None, 20.0)
    assert observed == {"M": 10.0}
    assert record_quote_observation(observed, "M", {"outAmount": "0"}, 30.0)
    assert observed == {"M": 30.0}


def test_micro_bag_metadata_never_claims_authoritative_wallet_inventory():
    from memehound.app import App

    app = App.__new__(App)
    app.trader = SimpleNamespace(
        micro_bags={"BAG": {"qty": 10, "last_px": 2,
                             "real_wallet": True}},
        ghost=None,
        shadow=SimpleNamespace(pending_mints=lambda: set()),
    )
    app.prices = {}
    app._pool_last = {}
    app._jupiter_dust_at = {}
    rows = app._jupiter_dust_rows(now=100.0)
    assert rows == [{"mint": "BAG", "kind": "paper", "value_usd": 20.0,
                     "activity_at": 0.0, "last_checked": 0.0}]


def test_background_dust_prices_are_delivered_to_shadow(tmp_path, monkeypatch):
    from memehound.app import App

    observed = []
    calls = []
    app = App.__new__(App)
    app.trader = SimpleNamespace(
        shadow=SimpleNamespace(
            pending_mints=lambda: {"SHADOW"},
            fill=lambda prices, **kw: observed.append((prices, kw)) or 1,
        ),
        save=lambda: observed.append(("saved", {})),
    )

    async def fresh(mints, *, lane, priority="background"):
        calls.append((list(mints), lane, priority))
        return {"SHADOW": 2.0, "BAG": 3.0}

    monkeypatch.setattr(S, "jup_fresh_prices", fresh)
    run(app._refresh_shadow_batch(["SHADOW", "BAG"], FREE_DUST_A))

    assert calls == [(["SHADOW", "BAG"], FREE_DUST_A, "background")]
    assert len(observed) == 2
    prices, kwargs = observed[0]
    assert prices == {"SHADOW": 2.0, "BAG": 3.0}
    assert kwargs["attempted_mints"] == {"SHADOW"}
    assert kwargs["source"] == "jupiter:free-dust-a"
    assert kwargs["observed_at"] > 0
    assert observed[1] == ("saved", {})


def test_background_shadow_noop_is_not_persisted(monkeypatch):
    from memehound.app import App

    saves = []
    app = App.__new__(App)
    app.trader = SimpleNamespace(
        shadow=SimpleNamespace(
            pending_mints=lambda: {"SHADOW"},
            fill=lambda _prices, **_kw: 0,
        ),
        save=lambda: saves.append(True),
    )

    async def fresh(_mints, *, lane, priority="background"):
        return {}

    monkeypatch.setattr(S, "jup_fresh_prices", fresh)
    run(app._refresh_shadow_batch(["SHADOW"], FREE_DUST_A))

    assert saves == []


@pytest.mark.parametrize("http_latency", [0.12, 0.25, 0.50])
def test_real_scheduler_app_load_with_latency_fairness_and_unknowns(
        tmp_path, monkeypatch, http_latency):
    """Exercise App -> sources -> scheduler with slow HTTP, not counters."""
    from memehound.app import App

    class Position:
        def __init__(self, mint):
            self.mint = mint
            self.qty = 1.0
            self.decimals = 6
            self.opened = 0.0
            self.entry_liq = 10_000.0
            self.risk_flags = []
            self.path = []
            self.took_profit = False
            self.peak_price = 1.0

        def pnl_pct(self, _price):
            return 10.0

    class Trader:
        def __init__(self):
            self.positions = {f"P{i:02d}": Position(f"P{i:02d}")
                              for i in range(40)}
            self.micro_bags = {}
            self.ghost = None
            self.shadow_attempts = []
            self.shadow_prices = []
            self.saves = 0
            self.shadow_claimed = False
            self.shadow = SimpleNamespace(
                pending_mints=lambda: {f"D{i:03d}" for i in range(500)},
                fill=self.fill_shadow,
                claim_due=self.claim_shadow,
                fill_claim=self.fill_shadow_claim,
                expire_unattempted=lambda **_kw: 0,
            )
            self.ticks = []

        def fill_shadow(self, prices, **kwargs):
            self.shadow_attempts.append(set(kwargs["attempted_mints"]))
            self.shadow_prices.append(set(prices))
            assert kwargs["source"].startswith("jupiter:")
            assert kwargs["observed_at"] > 0
            return 1

        def claim_shadow(self, **_kwargs):
            if self.shadow_claimed:
                return None
            self.shadow_claimed = True
            return SimpleNamespace(
                claim_id="claim-1",
                mints=tuple(f"D{i:03d}" for i in range(50)))

        def fill_shadow_claim(self, claim_id, prices, **kwargs):
            assert claim_id == "claim-1"
            self.shadow_attempts.append(set(kwargs["attempted_mints"]))
            self.shadow_prices.append(set(prices))
            assert kwargs["source"].startswith("jupiter:")
            assert kwargs["observed_at"] > 0
            return 1

        def save(self):
            self.saves += 1

        async def tick(self, mint, price, _tok, _sol, *,
                       allow_route_fetch=True):
            assert allow_route_fetch is False
            self.ticks.append((mint, price))

        def prime_route_quote(self, *_args):
            pass

    cfg = config.load(str(tmp_path / "missing.yaml"))
    app = App.__new__(App)
    app.cfg = cfg
    app.trader = Trader()
    app.scanner = SimpleNamespace(
        tokens={}, ranked=[],
    )
    app.ranked = [SimpleNamespace(mint=f"H{i:02d}") for i in range(50)]
    app.prices = {f"P{i:02d}": 9.0 for i in range(40)}
    app.sol = 100.0
    app._pool_last = {}
    app._jupiter_quote_at = {}
    app._jupiter_quote_attempt_at = {}
    app._jupiter_quote_in_flight = set()
    app._jupiter_dust_at = {}
    app._jupiter_status_at = 0.0
    app._jupiter_tasks = set()
    audit_rows = []
    app.audit = SimpleNamespace(
        write=lambda *_args, **kw: audit_rows.append(kw["evidence"]))

    keys = {DEVELOPER: "dev-load", FREE_CANDIDATES: "free-hot",
            FREE_DUST_A: "free-a", FREE_DUST_B: "free-b"}
    S.configure_jupiter(keys, developer_rps=9.0, free_rps=1.0)
    S._jup_price_cache.clear()
    S._jup_price_miss_cache.clear()
    calls = []
    active_quotes = set()
    overlapping_quotes = []

    async def fake(url, **kw):
        started = time.monotonic()
        key = kw["headers"]["x-api-key"]
        calls.append((started, key, url))
        quote_mint = None
        if "/swap/v1/quote" in url:
            quote_mint = url.split("inputMint=", 1)[1].split("&", 1)[0]
            if quote_mint in active_quotes:
                overlapping_quotes.append(quote_mint)
            active_quotes.add(quote_mint)
        await asyncio.sleep(http_latency)
        if quote_mint is not None:
            active_quotes.discard(quote_mint)
        if "/price/v3" in url:
            ids = url.split("ids=", 1)[1].split(",")
            return {mint: {"usdPrice": (0 if mint == "P38" else 1.0)}
                    for mint in ids if mint != "P39"}
        return {"outAmount": "1000000"}

    monkeypatch.setattr(S.HTTP, "get_json", fake)

    async def exercise():
        began = time.monotonic()
        for _ in range(5):
            cycle = time.monotonic()
            await app._jupiter_priority_cycle()
            await asyncio.sleep(max(0.0, 1.0 - (time.monotonic() - cycle)))
        rotation_elapsed = time.monotonic() - began
        while app._jupiter_tasks:
            await asyncio.sleep(0.02)
        return rotation_elapsed, time.monotonic() - began

    rotation_elapsed, drained_elapsed = run(exercise())
    by_key = {key: [row for row in calls if row[1] == key]
              for key in keys.values()}
    assert len(by_key["dev-load"]) == 45
    assert len(by_key["free-hot"]) == 5
    assert len(by_key["free-a"]) == 1
    assert len(by_key["free-b"]) == 0
    dust_ids = {
        key: {
            mint
            for _at, _key, url in rows
            for mint in url.split("ids=", 1)[1].split(",")
        }
        for key, rows in by_key.items()
        if key in {"free-a", "free-b"}
    }
    assert dust_ids["free-a"] == {f"D{i:03d}" for i in range(50)}
    assert dust_ids["free-b"] == set()
    assert len(app.trader.shadow_attempts) == 1
    assert set().union(*app.trader.shadow_attempts) == {
        f"D{i:03d}" for i in range(50)}
    assert set().union(*app.trader.shadow_prices) == {
        f"D{i:03d}" for i in range(50)}
    assert app.trader.saves == 0
    assert rotation_elapsed < 5.5
    assert drained_elapsed < 6.5
    assert len(app._jupiter_quote_at) == 40
    assert len(app._jupiter_quote_attempt_at) == 40
    assert overlapping_quotes == []
    assert audit_rows
    assert audit_rows[0]["unknown_marks"] == 2
    assert audit_rows[0]["max_quote_attempt_age_s"] >= 0.0
    assert audit_rows[0]["healthy_quote_target_s"] == 5.0
    assert audit_rows[0]["positions_over_quote_target"] >= 0
    assert app.prices["P38"] == app.prices["P39"] == 9.0
    assert all(value > 0 and math.isfinite(value)
               for value in app.prices.values())
    status = S.jupiter_status()
    assert status[DEVELOPER]["rate_limits"] == 0
    assert status["_total"]["peak_in_flight"] <= 16
    position_batches = [at for at, key, url in calls
                        if key == "dev-load" and "/price/v3" in url]
    assert max(b - a for a, b in zip(position_batches, position_batches[1:])) < 1.2


def test_slow_exit_ladders_do_not_block_the_one_second_mark_cycle(
        tmp_path, monkeypatch):
    from memehound.app import App
    from memehound.models import Position
    from memehound.trader import Trader

    cfg = config.load(str(tmp_path / "missing.yaml"))
    cfg.exits._d.update({
        "route_stop": True,
        "route_check_interval_s": 0,
        "route_min_pos_usd": 0,
    })
    cfg.jupiter._d["quotes_per_second"] = 0
    trader = Trader(cfg, str(tmp_path))
    trader.positions = {
        f"P{i:02d}": Position(
            f"P{i:02d}", "P", 1.0, 1.0, 0.1, 100.0,
            time.time() - 300, "test", peak_price=1.0,
            entry_liq=10_000.0)
        for i in range(40)
    }
    app = App.__new__(App)
    app.cfg = cfg
    app.trader = trader
    app.scanner = SimpleNamespace(tokens={})
    app.ranked = []
    app.prices = {}
    app.sol = 1.0
    app._pool_last = {}
    app._jupiter_quote_at = {}
    app._jupiter_quote_attempt_at = {}
    app._jupiter_quote_in_flight = set()
    app._jupiter_tick_in_flight = set()
    app._jupiter_dust_at = {}
    app._jupiter_status_at = time.time()
    app._jupiter_tasks = set()
    app._jupiter_hot_task = None
    app.audit = SimpleNamespace(write=lambda *_args, **_kw: None)

    async def marks(mints):
        observed = time.time()
        return {mint: PriceMark(1.0, "test", observed, True)
                for mint in mints}

    quote_calls = 0

    async def quote(*_args, **_kwargs):
        nonlocal quote_calls
        quote_calls += 1
        await asyncio.sleep(0.05)
        return {"outAmount": "1000000000"}

    monkeypatch.setattr(S, "jup_position_marks", marks)
    monkeypatch.setattr(S, "jup_quote", quote)
    monkeypatch.setattr(S, "jupiter_lane_configured", lambda _lane: False)

    async def exercise():
        started = time.monotonic()
        await app._jupiter_priority_cycle()
        cycle_s = time.monotonic() - started
        while app._jupiter_tasks:
            await asyncio.sleep(0)
        return cycle_s

    cycle_s = run(exercise())
    assert cycle_s < 0.5
    assert trader.last_route_check == {}
    assert quote_calls == 0
    assert all(pos.path for pos in trader.positions.values())
    assert app._jupiter_tick_in_flight == set()


def test_detached_mark_ladders_coalesce_per_mint(tmp_path, monkeypatch):
    from memehound.app import App
    from memehound.models import Position

    cfg = config.load(str(tmp_path / "missing.yaml"))
    cfg.jupiter._d["quotes_per_second"] = 0
    position = Position(
        "P", "P", 1.0, 1.0, 0.1, 100.0, time.time() - 300, "test",
        peak_price=1.0, entry_liq=10_000.0)
    release = asyncio.Event()
    started = asyncio.Event()
    calls = []

    async def tick(mint, price, _tok, sol_price, *,
                   allow_route_fetch=True):
        assert allow_route_fetch is False
        calls.append((mint, price, sol_price))
        if len(calls) == 1:
            started.set()
            await release.wait()

    trader = SimpleNamespace(
        positions={"P": position}, tick=tick, micro_bags={}, ghost=None,
        shadow=SimpleNamespace(pending_mints=lambda: set()),
        prime_route_quote=lambda *_args: None)
    app = App.__new__(App)
    app.cfg = cfg
    app.trader = trader
    app.scanner = SimpleNamespace(tokens={})
    app.ranked = []
    app.prices = {}
    app.sol = 1.0
    app._pool_last = {}
    app._jupiter_quote_at = {}
    app._jupiter_quote_attempt_at = {}
    app._jupiter_quote_in_flight = set()
    app._jupiter_tick_in_flight = set()
    app._jupiter_dust_at = {}
    app._jupiter_status_at = time.time()
    app._jupiter_tasks = set()
    app._jupiter_hot_task = None
    app.audit = SimpleNamespace(write=lambda *_args, **_kw: None)
    cycle = 0

    async def marks(mints):
        nonlocal cycle
        cycle += 1
        return {mint: PriceMark(float(cycle), "test", time.time(), True)
                for mint in mints}

    monkeypatch.setattr(S, "jup_position_marks", marks)
    monkeypatch.setattr(S, "jupiter_lane_configured", lambda _lane: False)

    async def exercise():
        await app._jupiter_priority_cycle()
        await started.wait()
        await app._jupiter_priority_cycle()
        assert app.prices["P"] == 2.0
        assert calls == [("P", 1.0, 1.0)]
        release.set()
        while app._jupiter_tasks:
            await asyncio.sleep(0)
        await app._jupiter_priority_cycle()
        while app._jupiter_tasks:
            await asyncio.sleep(0)

    run(exercise())
    assert calls == [("P", 1.0, 1.0), ("P", 3.0, 3.0)]
    assert app._jupiter_tick_in_flight == set()


def test_failed_quotes_rotate_by_attempt_without_claiming_freshness(
        tmp_path, monkeypatch):
    from memehound.app import App

    class Position:
        qty = 1.0
        decimals = 6
        opened = 0.0
        entry_liq = 10_000.0
        risk_flags = []
        path = []
        took_profit = False
        peak_price = 1.0

        def __init__(self, mint):
            self.mint = mint

        def pnl_pct(self, _price):
            return 10.0

    positions = {f"P{i:02d}": Position(f"P{i:02d}") for i in range(40)}
    app = App.__new__(App)
    app.cfg = config.load(str(tmp_path / "missing.yaml"))
    app.trader = SimpleNamespace(
        positions=positions, micro_bags={}, ghost=None,
        shadow=SimpleNamespace(pending_mints=lambda: set()),
        tick=lambda *_args: None,
        prime_route_quote=lambda *_args: None,
    )
    app.scanner = SimpleNamespace(tokens={})
    app.ranked = []
    app.prices = {mint: 1.0 for mint in positions}
    app.sol = 100.0
    app._pool_last = {}
    app._jupiter_quote_at = {}
    app._jupiter_quote_attempt_at = {}
    app._jupiter_quote_in_flight = set()
    app._jupiter_dust_at = {}
    app._jupiter_status_at = time.time()
    app._jupiter_tasks = set()
    app.audit = SimpleNamespace(write=lambda *_args, **_kw: None)
    attempts = []

    async def marks(_mints):
        return {}

    async def quote(mint, *_args, **_kw):
        attempts.append(mint)
        return None if mint < "P08" else {"outAmount": "1"}

    monkeypatch.setattr(S, "jup_position_marks", marks)
    monkeypatch.setattr(S, "jup_quote", quote)

    async def exercise():
        for _ in range(5):
            await app._jupiter_priority_cycle()
            while app._jupiter_tasks:
                await asyncio.sleep(0)
        assert len(set(attempts)) == 40
        await app._jupiter_priority_cycle()
        while app._jupiter_tasks:
            await asyncio.sleep(0)

    run(exercise())
    assert attempts[:40] == [f"P{i:02d}" for i in range(40)]
    assert attempts[40:] == [f"P{i:02d}" for i in range(8)]
    assert set(app._jupiter_quote_at) == {f"P{i:02d}" for i in range(8, 40)}


def test_slow_candidate_refresh_is_coalesced_instead_of_backlogged(
        tmp_path, monkeypatch):
    from memehound.app import App

    release = asyncio.Event()
    started = asyncio.Event()

    async def fake(_url, **kw):
        async def operation():
            if kw["headers"] == {"x-api-key": "dev"}:
                return {S.SOL_MINT: {"usdPrice": 150.0}}
            started.set()
            await release.wait()
            return {"HOT": {"usdPrice": 1.0}}
        return await scheduled_fake(kw, operation)

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter(
        {DEVELOPER: "dev", FREE_CANDIDATES: "free"}, free_rps=1.0)
    app = App.__new__(App)
    app.cfg = config.load(str(tmp_path / "missing.yaml"))
    app.trader = SimpleNamespace(
        positions={}, micro_bags={}, ghost=None,
        shadow=SimpleNamespace(pending_mints=lambda: set()))
    app.scanner = SimpleNamespace(tokens={})
    app.ranked = [SimpleNamespace(mint="HOT")]
    app.prices = {}
    app.sol = 100.0
    app._pool_last = {}
    app._jupiter_quote_at = {}
    app._jupiter_quote_attempt_at = {}
    app._jupiter_quote_in_flight = set()
    app._jupiter_dust_at = {}
    app._jupiter_status_at = time.time()
    app._jupiter_tasks = set()
    app._jupiter_hot_task = None
    app.audit = SimpleNamespace(write=lambda *_args, **_kw: None)

    async def exercise():
        await app._jupiter_priority_cycle()
        await started.wait()
        await app._jupiter_priority_cycle()
        await app._jupiter_priority_cycle()
        status = S.jupiter_status()[FREE_CANDIDATES]
        tracked = len(app._jupiter_tasks)
        release.set()
        while app._jupiter_tasks:
            await asyncio.sleep(0)
        return status, tracked

    status, tracked = run(exercise())
    assert status["calls"] == 1
    assert status["backlog"] == 0
    assert tracked == 1


def test_slow_dust_refreshes_coalesce_per_organization(
        tmp_path, monkeypatch):
    from memehound.app import App

    release = asyncio.Event()
    started = set()

    async def fake(_url, **kw):
        key = kw["headers"]["x-api-key"]
        started.add(key)
        if {"free-a", "free-b"}.issubset(started):
            both_started.set()
        await release.wait()
        return {}

    both_started = asyncio.Event()
    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter(
        {DEVELOPER: "dev", FREE_CANDIDATES: "free-candidates",
         FREE_DUST_A: "free-a", FREE_DUST_B: "free-b"},
        developer_rps=9.0, free_rps=1.0)
    app = App.__new__(App)
    app.cfg = config.load(str(tmp_path / "missing.yaml"))
    app.trader = SimpleNamespace(
        positions={},
        micro_bags={f"D{i:03d}": {"qty": 1.0, "last_px": 1.0}
                    for i in range(100)},
        ghost=None,
        shadow=SimpleNamespace(
            pending_mints=lambda: {"FUTURE-SHADOW"}))
    app.scanner = SimpleNamespace(tokens={})
    app.ranked = []
    app.prices = {}
    app.sol = 100.0
    app._pool_last = {}
    app._jupiter_quote_at = {}
    app._jupiter_quote_attempt_at = {}
    app._jupiter_quote_in_flight = set()
    app._jupiter_tick_in_flight = set()
    app._jupiter_dust_at = {}
    app._jupiter_status_at = time.time()
    app._jupiter_tasks = set()
    app._jupiter_hot_task = None
    app._jupiter_background_tasks = {}
    app.audit = SimpleNamespace(write=lambda *_args, **_kw: None)

    async def marks(_mints):
        return {S.SOL_MINT: PriceMark(100.0, "test", time.time(), True)}

    monkeypatch.setattr(S, "jup_position_marks", marks)
    assert "FUTURE-SHADOW" not in {
        row["mint"] for row in app._jupiter_dust_rows(time.time())}

    async def exercise():
        await app._jupiter_priority_cycle()
        await both_started.wait()
        await app._jupiter_priority_cycle()
        await app._jupiter_priority_cycle()
        status = S.jupiter_status()
        tracked = len(app._jupiter_tasks)
        release.set()
        while app._jupiter_tasks:
            await asyncio.sleep(0)
        return status, tracked

    status, tracked = run(exercise())
    assert tracked == 2
    assert status[FREE_DUST_A]["backlog"] == 0
    assert status[FREE_DUST_B]["backlog"] == 0


def test_candidate_cursor_covers_200_ranked_mints_in_four_batches(
        tmp_path, monkeypatch):
    from memehound.app import App

    batches = []

    async def fake(url, **kw):
        ids = url.split("ids=", 1)[1].split(",")
        if kw["headers"] == {"x-api-key": "dev"}:
            return {S.SOL_MINT: {"usdPrice": 150.0}}
        batches.append(ids)
        return {mint: {"usdPrice": 1.0} for mint in ids}

    monkeypatch.setattr(S.HTTP, "get_json", fake)
    S.configure_jupiter(
        {DEVELOPER: "dev", FREE_CANDIDATES: "free"}, free_rps=1.0)
    app = App.__new__(App)
    app.cfg = config.load(str(tmp_path / "missing.yaml"))
    app.trader = SimpleNamespace(
        positions={}, micro_bags={}, ghost=None,
        shadow=SimpleNamespace(pending_mints=lambda: set()))
    app.scanner = SimpleNamespace(tokens={})
    app.ranked = [SimpleNamespace(mint=f"H{i:03d}") for i in range(200)]
    app.prices = {}
    app.sol = 100.0
    app._pool_last = {}
    app._jupiter_quote_at = {}
    app._jupiter_quote_attempt_at = {}
    app._jupiter_quote_in_flight = set()
    app._jupiter_dust_at = {}
    app._jupiter_status_at = time.time()
    app._jupiter_tasks = set()
    app._jupiter_hot_task = None
    app._jupiter_hot_cursor = 0
    app.audit = SimpleNamespace(write=lambda *_args, **_kw: None)

    async def exercise():
        for _ in range(5):
            await app._jupiter_priority_cycle()
            while app._jupiter_tasks:
                await asyncio.sleep(0)

    run(exercise())
    assert len(batches) == 5
    assert all(len(batch) == 50 for batch in batches)
    assert [mint for batch in batches[:4] for mint in batch] == [
        f"H{i:03d}" for i in range(200)]
    assert batches[4] == batches[0]


def test_new_config_slots_default_empty_and_legacy_keys_remain(tmp_path):
    cfg = config.load(str(tmp_path / "missing.yaml"))
    assert cfg.jupiter.developer_key == ""
    assert cfg.jupiter.free_keys == ["", "", ""]
    assert cfg.jupiter.developer_rps == 9.0
    assert cfg.jupiter.free_rps == 1.0
    assert cfg.jupiter.max_in_flight == 16
    assert cfg.jupiter_key == ""
    assert cfg.jupiter_key_2 == ""


def test_partial_free_key_env_override_preserves_other_configured_roles(
        tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(
        "jupiter:\n"
        "  developer_key: dev\n"
        "  free_keys: [free-one, free-two, free-three]\n")
    monkeypatch.setenv("MEMEHOUND_JUPITER_FREE_KEY_2", "replacement-two")
    cfg = config.load(str(path))
    assert cfg.jupiter.free_keys == [
        "free-one", "replacement-two", "free-three"]


def test_partial_or_duplicate_explicit_role_config_fails_closed(tmp_path):
    partial = tmp_path / "partial.yaml"
    partial.write_text("jupiter:\n  developer_key: dev\n")
    with pytest.raises(ValueError, match="all four"):
        config.load(str(partial))

    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text(
        "jupiter:\n"
        "  developer_key: same\n"
        "  free_keys: [same, free-two, free-three]\n")
    with pytest.raises(ValueError) as exc:
        config.load(str(duplicate))
    assert "same" not in str(exc.value)

    underprovisioned = tmp_path / "underprovisioned.yaml"
    underprovisioned.write_text(
        "jupiter:\n"
        "  developer_key: dev\n"
        "  free_keys: [free-one, free-two, free-three]\n"
        "  max_in_flight: 2\n")
    with pytest.raises(ValueError, match="at least 3"):
        config.load(str(underprovisioned))
