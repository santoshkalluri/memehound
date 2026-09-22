"""Source cadence and collection/evaluation separation (1B port, stage 2).

Adapted from the category 1B branch suite: parse success is judged from
typed ``discovery_contract.SourceResult`` outcomes (the one classifier —
the branch's parallel ``parsed_ok`` container marks are gone), all token
mutation goes through the merge authority, and drained event nominations
are OFFERED in the same scan (main's legacy service latency, kept).
"""
import asyncio
import hashlib
import time
from collections import Counter

import pytest

from memehound import scanner as scanner_module
from memehound import sources as source_module
from memehound.discovery_contract import SourceOutcome, SourceResult
from memehound.discovery_work import DiscoveryNomination
from memehound.models import Token
from memehound.scanner import Scanner

MINT_A = "Vote111111111111111111111111111111111111111"
MINT_B = "11111111111111111111111111111111"
MINT_C = "SysvarRent111111111111111111111111111111111"

EXPECTED = {
    "event-drains": 5.0,
    "gecko-lists": 30.0,
    "dex-lists": 60.0,
    "gmgn-flow": 60.0,
    "gmgn-market": 300.0,
    "full-reexamine": 45.0,
}


@pytest.fixture(autouse=True)
def _arm_source_aware(cfg):
    cfg._d["discovery"]["inbox_enabled"] = True
    cfg._d["discovery"]["source_aware_enabled"] = True
    cfg._d["enrich_top_n"] = 0


class FakeClock:
    def __init__(self, now=0.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


def run(coro):
    return asyncio.run(coro)


def _mint(label: str) -> str:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    digest = hashlib.sha256(label.encode()).digest()
    number = int.from_bytes(digest, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = alphabet[remainder] + encoded
    return "1" * (len(digest) - len(digest.lstrip(b"\0"))) + encoded


def ok(value):
    at = time.time()
    return SourceResult(SourceOutcome.SUCCESS, value, at, at)


def _install_sources(monkeypatch, calls, network_started=None):
    async def profiles():
        calls.append("dex-profile")
        if network_started is not None:
            network_started.set()
            await asyncio.Future()
        return ok([MINT_A])

    async def boosts():
        calls.append("dex-boost")
        return ok({MINT_B: 7})

    async def gecko(kind):
        calls.append(f"gecko:{kind}")
        if kind == "new_pools":
            return ok({MINT_B: {
                "price_usd": 2.0,
                "liquidity_usd": 40_000.0,
                "pair_address": _mint("gecko-pair-b"),
            }})
        return ok({MINT_C: {
            "price_usd": 3.0,
            "liquidity_usd": 50_000.0,
            "pair_address": _mint("gecko-pair-c"),
        }})

    async def gmgn_market(_cfg):
        calls.append("gmgn-market")
        return ok({MINT_A: {
            "_sources": {"gmgn-trending-5m", "gmgn-signal"},
            "gmgn_signal_types": {12},
            "gmgn_rank": 1,
        }})

    async def gmgn_flow(_cfg):
        calls.append("gmgn-flow")
        return ok({MINT_C: {
            "_sources": {"gmgn-smartmoney"},
            "gmgn_smart_buy_count": 2,
        }})

    monkeypatch.setattr(scanner_module.S, "dex_profile_result", profiles)
    monkeypatch.setattr(scanner_module.S, "dex_boosted_result", boosts)
    monkeypatch.setattr(scanner_module.S, "gecko_pools_result", gecko)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_result", gmgn_market)
    monkeypatch.setattr(scanner_module.S, "gmgn_flow_result", gmgn_flow)


def _nominate(scanner, mint, *, source="x-wave", received_at=100.0):
    scanner.discovery_work._receipt_clock = lambda: received_at
    return scanner.discovery_work.nominate(DiscoveryNomination(
        mint=mint, source=source, source_at=received_at,
        received_at=received_at, kind="social"))


def test_flag_off_preserves_legacy_source_cadence_and_broad_pair_batch(
        cfg, monkeypatch):
    """With the stage-2 flag off, every provider polls on every scan via
    the LEGACY combined entry points, the flow lane is never polled
    separately, and pair resolution stays the broad found-wide batch."""
    cfg._d["discovery"]["source_aware_enabled"] = False
    profile_mints = tuple(_mint(f"legacy-profile-{index}")
                          for index in range(25))
    calls = Counter()
    pair_batches = []

    async def profiles():
        calls["profiles"] += 1
        return list(profile_mints)

    async def boosts():
        calls["boosts"] += 1
        return {}

    async def gecko(kind):
        calls[f"gecko:{kind}"] += 1
        return {}

    async def gmgn_combined(_cfg):
        calls["gmgn-combined"] += 1
        return {}

    async def gmgn_flow(_cfg):
        raise AssertionError("legacy discovery never polls the flow lane")

    async def pairs(mints):
        pair_batches.append(tuple(sorted(mints)))
        return {mint: {
            "price_usd": 1.0,
            "liquidity_usd": 50_000.0,
            "pair_address": _mint(f"legacy-pair-{mint}"),
            "dex": "test",
        } for mint in mints}

    monkeypatch.setattr(scanner_module.S, "dex_profile_mints", profiles)
    monkeypatch.setattr(scanner_module.S, "dex_boosted_mints", boosts)
    monkeypatch.setattr(scanner_module.S, "gecko_pools", gecko)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_tokens",
                        gmgn_combined)
    monkeypatch.setattr(scanner_module.S, "gmgn_flow_result", gmgn_flow)
    monkeypatch.setattr(scanner_module.S, "dex_token_pairs", pairs)
    scanner = Scanner(cfg, rpc=object())
    scanner.v2hot.mints = lambda: {}
    scanner._radar_ok = lambda *_args: False

    run(scanner.scan())
    run(scanner.scan())

    assert calls == Counter({
        "profiles": 2,
        "boosts": 2,
        "gecko:new_pools": 2,
        "gecko:trending_pools": 2,
        "gmgn-combined": 2,
    })
    assert pair_batches == [tuple(sorted(profile_mints))] * 2
    assert set(scanner.tokens) == set(profile_mints)


def test_scanner_consumes_bounded_discovery_config(cfg):
    cfg._d["discovery"].update({
        "retry_base_s": 7,
        "retry_cap_s": 90,
        "work_limit": 123,
    })

    scanner = Scanner(cfg, rpc=object())

    assert scanner._source_schedule.retry_base_s == 7
    assert scanner._source_schedule.retry_cap_s == 90
    assert scanner.discovery_work.max_items == 123
    assert scanner.discovery_work.retry_base_s == 7
    assert scanner.discovery_work.retry_cap_s == 90


def test_event_drain_reservation_matches_production_callback_limits():
    import inspect

    from memehound.agbook import NOMINATE_MAX_PER_SCAN
    from memehound.feeds import PumpPortalCreates
    from memehound.kolbook import KolBook
    from memehound.launch import LaunchLane

    defaults = (
        inspect.signature(
            LaunchLane.recheck_due).parameters["limit"].default,
        inspect.signature(KolBook.wave_mints).parameters["limit"].default,
        inspect.signature(
            KolBook.x_first_mints).parameters["limit"].default,
        NOMINATE_MAX_PER_SCAN,
        inspect.signature(PumpPortalCreates.drain_foreign)
        .parameters["limit"].default,
    )
    assert defaults == (20, 10, 10, 30, 40)
    # plus the category 1D recovered-nominations deque (app.py maxlen=200)
    assert scanner_module.EVENT_DRAIN_RESERVATION == sum(defaults) + 200


def test_collectors_are_pure_and_preserve_old_source_tags(cfg, monkeypatch):
    calls = []
    _install_sources(monkeypatch, calls)
    scanner = Scanner(cfg, rpc=object())
    scanner.tokens[MINT_B] = Token(mint=MINT_B)
    before = dict(scanner.tokens)
    before_boosts = scanner.tokens[MINT_B].boosts

    dex = run(scanner._poll_dex_lists())
    gecko = run(scanner._poll_gecko_lists())
    gmgn = run(scanner._poll_gmgn_lists(flow=True, market=True))

    assert scanner.tokens == before
    assert scanner.tokens[MINT_B].boosts == before_boosts
    found = scanner._evaluate_discovery((*dex, *gecko, *gmgn))
    assert set(found) == {MINT_A, MINT_B, MINT_C}
    assert found[MINT_A] == {"profile", "gmgn-trending-5m", "gmgn-signal"}
    assert found[MINT_B] == {"boost", "gecko-new"}
    assert found[MINT_C] == {"gecko-trend", "gmgn-smartmoney"}
    assert scanner.tokens[MINT_B].boosts == 7
    assert scanner.tokens[MINT_B].pair_address == _mint("gecko-pair-b")
    assert scanner.tokens[MINT_C].gmgn_smart_buy_count == 2
    assert Counter(calls) == Counter([
        "dex-profile", "dex-boost", "gecko:new_pools",
        "gecko:trending_pools", "gmgn-market", "gmgn-flow",
    ])


def test_discover_polls_only_sources_due_on_monotonic_clock(
        cfg, monkeypatch):
    calls = []
    clock = FakeClock(1_000.0)
    _install_sources(monkeypatch, calls)
    scanner = Scanner(cfg, rpc=object())
    scanner._discovery_now = clock

    first = run(scanner._discover())
    assert set(first) == {MINT_A, MINT_B, MINT_C}
    assert Counter(calls) == Counter([
        "dex-profile", "dex-boost", "gecko:new_pools",
        "gecko:trending_pools", "gmgn-market", "gmgn-flow",
    ])

    calls.clear()
    clock.advance(30.0)
    second = run(scanner._discover())
    assert set(second) == {MINT_B, MINT_C}
    assert calls == ["gecko:new_pools", "gecko:trending_pools"]

    calls.clear()
    clock.advance(30.0)
    third = run(scanner._discover())
    assert set(third) == {MINT_A, MINT_B, MINT_C}
    assert Counter(calls) == Counter([
        "dex-profile", "dex-boost", "gecko:new_pools",
        "gecko:trending_pools", "gmgn-flow",
    ])


def test_one_gmgn_lane_failure_does_not_erase_other_lane_success(
        cfg, monkeypatch):
    calls = []
    _install_sources(monkeypatch, calls)

    async def failed_market(_cfg):
        calls.append("gmgn-market-failed")
        at = time.time()
        return SourceResult(SourceOutcome.INVALID, {}, at, at,
                            "error-envelope-1001")

    monkeypatch.setattr(scanner_module.S, "gmgn_market_result",
                        failed_market)
    scanner = Scanner(cfg, rpc=object())

    found = run(scanner._discover())

    assert "gmgn-smartmoney" in found[MINT_C]
    assert scanner._source_schedule.clocks["gmgn-flow"].last_success > 0
    assert scanner._source_schedule.clocks["gmgn-flow"].failures == 0
    assert scanner._source_schedule.clocks["gmgn-market"].last_success == 0
    assert scanner._source_schedule.clocks["gmgn-market"].failures == 1


def test_due_gmgn_lanes_merge_before_one_freshness_mutation(
        cfg, monkeypatch):
    calls = []
    _install_sources(monkeypatch, calls)

    async def market(_cfg):
        return ok({MINT_A: {
            "_sources": {"gmgn-trending-5m"},
            "price_usd": 1.0, "liquidity_usd": 30_000.0,
            "pair_address": _mint("gmgn-pair-a"),
        }})

    async def flow(_cfg):
        return ok({MINT_A: {
            "_sources": {"gmgn-smartmoney"},
            "price_usd": 2.0, "gmgn_smart_buy_count": 3,
        }})

    monkeypatch.setattr(scanner_module.S, "gmgn_market_result", market)
    monkeypatch.setattr(scanner_module.S, "gmgn_flow_result", flow)
    scanner = Scanner(cfg, rpc=object())

    found = run(scanner._discover())

    assert found[MINT_A] >= {"gmgn-trending-5m", "gmgn-smartmoney"}
    assert scanner.tokens[MINT_A].price_usd == 2.0
    assert len(scanner.price_hist[MINT_A]) == 1


def test_slow_lane_does_not_age_other_sources_success_clock(
        cfg, monkeypatch):
    calls = []
    clock = FakeClock(100.0)
    fast_finished = asyncio.Event()
    _install_sources(monkeypatch, calls)

    async def slow_flow(_cfg):
        calls.append("gmgn-flow")
        await fast_finished.wait()
        clock.advance(40.0)
        return ok({})

    monkeypatch.setattr(scanner_module.S, "gmgn_flow_result", slow_flow)
    scanner = Scanner(cfg, rpc=object())
    scanner._discovery_now = clock
    poll_gecko = scanner._poll_gecko_lists

    async def gecko_then_release():
        result = await poll_gecko()
        asyncio.get_running_loop().call_soon(fast_finished.set)
        return result

    scanner._poll_gecko_lists = gecko_then_release

    run(scanner._discover())

    assert scanner._source_schedule.clocks[
        "gecko-lists"].last_success == 100.0
    assert scanner._source_schedule.clocks[
        "gmgn-flow"].last_success == 140.0
    assert "gecko-lists" in scanner._source_schedule.due(140.0)


def test_wall_clock_rollback_does_not_delay_monotonic_source_schedule(
        cfg, monkeypatch):
    calls = []
    monotonic = FakeClock(500.0)
    wall = FakeClock(10_000.0)
    _install_sources(monkeypatch, calls)
    monkeypatch.setattr(scanner_module.time, "time", wall)
    scanner = Scanner(cfg, rpc=object())
    scanner._discovery_now = monotonic

    run(scanner._discover())
    calls.clear()
    wall.now = 1.0
    monotonic.advance(30.0)
    run(scanner._discover())

    assert calls == ["gecko:new_pools", "gecko:trending_pools"]


def test_event_callbacks_are_durable_before_network_cancellation(
        cfg, monkeypatch):
    import json

    calls = []
    network_started = asyncio.Event()
    _install_sources(monkeypatch, calls, network_started)
    queue = [MINT_A]
    scanner = Scanner(cfg, rpc=object())

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.x_wave = drain

    async def scenario():
        task = asyncio.create_task(scanner._discover())
        await network_started.wait()
        persisted = json.loads(open(
            scanner._claims_path, encoding="utf-8").read())
        assert persisted["items"][MINT_A]["sources"] == ["x-wave"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert scanner.discovery_work.get(MINT_A) is not None


def test_event_persistence_failure_fails_clock_but_keeps_ownership(
        cfg, monkeypatch):
    """Adaptation of the branch pin: a failed durable write no longer
    aborts the whole scan (ranking and exits must not die with the
    inbox) — the event clock fails, the obligation is retained in
    memory, and list collection continues."""
    calls = []
    _install_sources(monkeypatch, calls)
    scanner = Scanner(cfg, rpc=object())
    scanner.x_wave = lambda: [MINT_A]

    def fail_replace(*_args):
        raise OSError("disk unavailable")

    monkeypatch.setattr("memehound.discovery_work.os.replace", fail_replace)

    found = run(scanner._discover())

    clock = scanner._source_schedule.clocks["event-drains"]
    assert clock.failures == 1
    assert clock.last_success == 0.0
    assert scanner.discovery_work.get(MINT_A) is not None   # owned
    assert scanner.discovery_work.mutation_locked
    assert MINT_A in found          # offered: ownership was taken
    assert "gecko:new_pools" in calls       # collection survived


def test_transport_failure_is_not_reported_as_empty_parse_success(
        cfg, monkeypatch):
    async def unavailable(*_args, **_kwargs):
        return None

    async def gmgn_rejected(_cfg):
        at = time.time()
        return SourceResult(SourceOutcome.REJECTED, {}, at, at, "disabled")

    monkeypatch.setattr(source_module.HTTP, "get_json", unavailable)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_result",
                        gmgn_rejected)
    monkeypatch.setattr(scanner_module.S, "gmgn_flow_result", gmgn_rejected)
    scanner = Scanner(cfg, rpc=object())
    scanner.v2hot.mints = lambda: {}

    assert run(scanner._discover()) == {}

    for name in ("dex-lists", "gecko-lists"):
        clock = scanner._source_schedule.clocks[name]
        assert clock.last_success == 0.0
        assert clock.failures == 1


def test_full_reexamine_failure_backs_off_without_blocking_network_sources(
        cfg, monkeypatch):
    calls = []
    _install_sources(monkeypatch, calls)
    scanner = Scanner(cfg, rpc=object())

    def failed_reexamine():
        raise RuntimeError("bad hot-feed snapshot")

    scanner.v2hot.mints = failed_reexamine

    found = run(scanner._discover())

    assert set(found) == {MINT_A, MINT_B, MINT_C}
    clock = scanner._source_schedule.clocks["full-reexamine"]
    assert clock.last_success == 0.0
    assert clock.failures == 1
    assert Counter(calls) == Counter([
        "dex-profile", "dex-boost", "gecko:new_pools",
        "gecko:trending_pools", "gmgn-market", "gmgn-flow",
    ])


def test_partial_event_drain_is_durable_and_offered_but_not_success(
        cfg, monkeypatch):
    """One broken callback fails the clock; what the healthy callbacks
    handed over is durable AND offered this same scan (main's legacy
    service latency — a port adaptation from the branch, which withheld
    drained events from ``found``)."""
    import json

    calls = []
    _install_sources(monkeypatch, calls)
    scanner = Scanner(cfg, rpc=object())
    scanner.launch_recheck = lambda: [MINT_A]

    def failed_wave():
        raise RuntimeError("broken callback")

    scanner.x_wave = failed_wave

    found = run(scanner._discover())

    persisted = json.loads(open(
        scanner._claims_path, encoding="utf-8").read())
    assert persisted["items"][MINT_A]["sources"] == ["launch-recheck"]
    assert scanner.discovery_work.get(MINT_A) is not None
    assert "launch-recheck" in found[MINT_A]
    clock = scanner._source_schedule.clocks["event-drains"]
    assert clock.last_success == 0.0
    assert clock.failures == 1


@pytest.mark.parametrize("remaining", [0, 309])
def test_event_drain_reserves_full_batch_without_consuming_callbacks(
        cfg, monkeypatch, remaining):
    maximum = 320
    cfg._d["discovery"]["work_limit"] = maximum
    calls = []
    _install_sources(monkeypatch, calls)
    scanner = Scanner(cfg, rpc=object())
    now = time.time()
    occupied = maximum - remaining
    scanner.discovery_work.nominate_many(
        DiscoveryNomination(
            mint=_mint(f"existing-{index}"), source="x-wave",
            source_at=now, received_at=now, kind="social",
        )
        for index in range(occupied)
    )
    queue = [MINT_A]
    callback_calls = []

    def drain():
        callback_calls.append("called")
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain

    run(scanner._discover())

    assert callback_calls == []
    assert queue == [MINT_A]
    assert scanner.discovery_work.get(MINT_A) is None
    clock = scanner._source_schedule.clocks["event-drains"]
    assert clock.last_success == 0.0
    assert clock.failures == 1


def test_recovered_nominations_ride_the_event_drain(cfg, monkeypatch):
    """Category 1D recovery provenance enters the SAME durable inbox
    through the same drain, before any network await."""
    calls = []
    _install_sources(monkeypatch, calls)
    scanner = Scanner(cfg, rpc=object())
    recovered = _mint("recovered-create")
    queue = [(recovered, "pumpportal-backfill:create")]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.recovered_nominations = drain

    found = run(scanner._discover())

    work = scanner.discovery_work.get(recovered)
    assert work is not None
    assert work.candidate_sources == frozenset(
        {"pumpportal-backfill:create"})
    assert work.kinds == frozenset({"recovery"})
    assert found[recovered] == {"pumpportal-backfill:create"}


def test_merged_event_nomination_unions_kinds(cfg, monkeypatch):
    calls = []
    _install_sources(monkeypatch, calls)
    scanner = Scanner(cfg, rpc=object())
    scanner.x_wave = lambda: [MINT_A]
    scanner.ag_nominate = lambda: [MINT_A]

    run(scanner._discover())

    work = scanner.discovery_work.get(MINT_A)
    assert work is not None
    assert work.sources == frozenset({"x-wave", "ag-alert"})
    assert work.kinds == frozenset({"social", "curated"})


def test_gmgn_flow_and_market_parts_reconstruct_old_combined_feed(
        monkeypatch, cfg):
    """The split loses nothing: market_result + flow_result merged equals
    the legacy combined poll for identical fixtures."""
    fixtures = {
        ("market", "trending"): {MINT_A: {
            "_sources": {"gmgn-trending-1m"}, "gmgn_rank": 2,
            "price_usd": 1.5}},
        ("market", "signal"): {MINT_A: {
            "_sources": {"gmgn-signal"}, "gmgn_signal_types": {12},
            "gmgn_signal_count": 1}},
        ("market", "hot"): {MINT_B: {
            "_sources": {"gmgn-hot-1h"}, "gmgn_visiting_count": 9}},
        ("market", "trenches"): {},
        ("flow", "track"): {MINT_A: {
            "_sources": {"gmgn-smartmoney"}, "gmgn_smart_buy_count": 2,
            "gmgn_smart_buy_usd": 500.0}},
    }

    async def trending(_cfg, outcomes=None):
        return {m: dict(f) for m, f in
                fixtures[("market", "trending")].items()}

    async def signals(_cfg, outcomes=None):
        return {m: dict(f) for m, f in
                fixtures[("market", "signal")].items()}

    async def hot(_cfg, outcomes=None):
        return {m: dict(f) for m, f in fixtures[("market", "hot")].items()}

    async def trenches(_cfg, outcomes=None):
        return {}

    async def track(_cfg, outcomes=None):
        return {m: dict(f) for m, f in fixtures[("flow", "track")].items()}

    for name, fake in (("_gmgn_trending", trending),
                       ("_gmgn_signals", signals),
                       ("_gmgn_hot_searches", hot),
                       ("_gmgn_trenches", trenches),
                       ("_gmgn_track_tokens", track)):
        monkeypatch.setattr(source_module, name, fake)
    monkeypatch.setattr(source_module, "_gmgn_market_cache", (0.0, {}))
    cfg.gmgn._d["enabled"] = True

    combined = run(source_module.gmgn_market_tokens(cfg.gmgn))
    monkeypatch.setattr(source_module, "_gmgn_market_cache", (0.0, {}))
    market = run(source_module.gmgn_market_result(cfg.gmgn))
    flow = run(source_module.gmgn_flow_result(cfg.gmgn))
    assert market.ok and flow.ok

    # merging the two split results reconstructs the combined view
    reunited = source_module.merge_gmgn_parts([market.value, flow.value])
    assert reunited == combined


def test_armed_gmgn_market_result_does_not_touch_the_legacy_cache(
        monkeypatch, cfg):
    async def trending(_cfg, outcomes=None):
        return {MINT_A: {"_sources": {"gmgn-trending-1m"}, "gmgn_rank": 1}}

    async def empty(_cfg, outcomes=None):
        return {}

    for name in ("_gmgn_signals", "_gmgn_hot_searches", "_gmgn_trenches"):
        monkeypatch.setattr(source_module, name, empty)
    monkeypatch.setattr(source_module, "_gmgn_trending", trending)
    sentinel = (123.0, {"cached": {}})
    monkeypatch.setattr(source_module, "_gmgn_market_cache", sentinel)
    cfg.gmgn._d["enabled"] = True

    result = run(source_module.gmgn_market_result(cfg.gmgn))

    assert result.ok and MINT_A in result.value
    assert source_module._gmgn_market_cache is sentinel


@pytest.mark.parametrize("payload, expected", [
    ({"code": 1001, "msg": "no"}, SourceOutcome.INVALID),
    (None, SourceOutcome.INVALID),
    ({"rank": []}, SourceOutcome.EMPTY),
])
def test_typed_gmgn_collectors_use_the_one_classifier(
        monkeypatch, cfg, payload, expected):
    """No parallel envelope classifier: the typed collectors' outcomes
    derive from _gmgn_call/payload_outcome — exit-0 garbage and error
    envelopes fail the clock, a documented empty container succeeds."""
    async def fake_call(_args, timeout=25.0):
        at = time.time()
        from memehound.discovery_contract import payload_outcome
        outcome, code = payload_outcome(payload)
        value = payload if outcome in (SourceOutcome.SUCCESS,
                                       SourceOutcome.EMPTY) else None
        return SourceResult(outcome, value, at, at, code)

    monkeypatch.setattr(source_module, "_gmgn_call", fake_call)
    monkeypatch.setattr(source_module, "_gmgn_market_cache", (0.0, {}))
    monkeypatch.setattr(source_module, "_gmgn_track_cache", (0.0, []))
    cfg.gmgn._d["enabled"] = True

    market = run(source_module.gmgn_market_result(cfg.gmgn))
    flow = run(source_module.gmgn_flow_result(cfg.gmgn))

    assert market.outcome is expected
    assert flow.outcome is expected
    assert market.ok == (expected is SourceOutcome.EMPTY)


# ---------------------------------------------------------------- #15
# Contract attack 2026-09-21 (record T, #15 / #1): every 30 s FULL epoch
# offered every non-parked inbox row (~1,700 mints, ~85 Dex requests)
# regardless of next_attempt_at, and a row the Dex answer left empty was
# never deferred — so the bounded backoff the incremental path honours
# was bypassed every 30 s and the scanner stage ate the whole cadence.


def _fill_inbox(scanner, count, *, now):
    scanner.discovery_work._receipt_clock = lambda: now
    results = scanner.discovery_work.nominate_many([
        DiscoveryNomination(mint=_mint(f"inbox-{i}"), source="x-wave",
                            source_at=now, received_at=now, kind="social")
        for i in range(count)])
    assert all(r.name != "REJECTED" for r in results), Counter(
        r.name for r in results)


def _park_in_backoff(scanner, mints, *, now):
    store = scanner.discovery_work
    rows = [store.get(m) for m in mints]
    _acked, deferred = store.settle(
        rows, now=now, defer_errors={m: "empty-market-row" for m in mints})
    assert len(deferred) == len(mints)


def test_p15_full_epoch_offers_only_rows_whose_backoff_is_due(
        cfg, monkeypatch):
    """2,000-row inbox, 1,900 rows in backoff: the full epoch may offer
    at most the 100 due rows (it offered all 2,000)."""
    cfg._d["discovery"]["retry_base_s"] = 600
    cfg._d["discovery"]["retry_cap_s"] = 600
    scanner = Scanner(cfg, rpc=object())
    scanner._source_schedule.due = lambda now: set()     # inbox only
    now = time.time()
    _fill_inbox(scanner, 2000, now=now)
    all_mints = sorted(scanner.discovery_work.snapshot())
    _park_in_backoff(scanner, all_mints[:1900], now=now)
    due = {w.mint for w in scanner.discovery_work.due(now=now + 1,
                                                       limit=10_000)}
    assert len(due) == 100

    found = run(scanner._discover_source_aware())
    assert len(found) <= 100, len(found)
    assert set(found) == due


def test_p15_full_epoch_defers_rows_the_dex_answer_left_empty(
        cfg, monkeypatch):
    """A row offered by the full epoch and answered with no market row
    is deferred under the existing backoff (it stayed due forever); a
    row answered with a usable pair is acknowledged exactly as before;
    a row the fairness selector did not serve is left untouched."""
    cfg._d["discovery"]["retry_base_s"] = 600
    cfg._d["discovery"]["retry_cap_s"] = 600
    scanner = Scanner(cfg, rpc=object())
    scanner._source_schedule.due = lambda now: set()
    scanner.v2hot.mints = lambda: {}
    scanner._radar_ok = lambda *_args: False
    now = time.time()
    _fill_inbox(scanner, 50, now=now)
    mints = sorted(scanner.discovery_work.snapshot())
    answered, unanswered = mints[0], mints[1:]
    batches = []

    async def pairs(requested):
        batches.append(tuple(sorted(requested)))
        return {answered: {"price_usd": 1.0, "liquidity_usd": 50_000.0,
                           "pair_address": _mint("pair-answered"),
                           "dex": "test"}}
    monkeypatch.setattr(scanner_module.S, "dex_token_pairs", pairs)

    run(scanner.scan())
    assert batches == [tuple(mints)]
    store = scanner.discovery_work
    assert store.get(answered) is None                  # acked
    for m in unanswered:
        row = store.get(m)
        assert row is not None and row.attempts == 1
        assert row.next_attempt_at > now + 500         # pushed by backoff
        assert row.last_error == "empty-market-row"

    # the next full epoch offers nothing: every row is in backoff
    assert run(scanner._discover_source_aware()) == {}
    run(scanner.scan())
    assert batches[1] == ()             # asked for nothing: no HTTP request
    # and the incremental path picks them up when they are due
    assert len(store.due(now=now + 601, limit=100)) == 49


def test_p15_full_epoch_timeout_defers_the_offered_rows(cfg, monkeypatch):
    cfg._d["discovery"]["retry_base_s"] = 600
    cfg._d["discovery"]["retry_cap_s"] = 600
    monkeypatch.setattr(scanner_module, "PAIR_RESOLUTION_TIMEOUT_S", 0.01)
    scanner = Scanner(cfg, rpc=object())
    scanner._source_schedule.due = lambda now: set()
    scanner.v2hot.mints = lambda: {}
    scanner._radar_ok = lambda *_args: False
    now = time.time()
    _fill_inbox(scanner, 5, now=now)

    async def pairs(requested):
        await asyncio.sleep(1.0)
        return {}
    monkeypatch.setattr(scanner_module.S, "dex_token_pairs", pairs)
    run(scanner.scan())
    rows = list(scanner.discovery_work.snapshot().values())
    assert len(rows) == 5
    assert all(r.attempts == 1 and r.last_error == "timeout"
               and r.next_attempt_at > now + 500 for r in rows)


def test_p15_legacy_inbox_branch_honours_backoff_too(cfg, monkeypatch):
    """Flag-off `_discover` keeps the inbox merge; it must skip rows in
    backoff the same way."""
    cfg._d["discovery"]["source_aware_enabled"] = False
    cfg._d["discovery"]["retry_base_s"] = 600
    cfg._d["discovery"]["retry_cap_s"] = 600

    async def nothing(*_a, **_k):
        return {}

    async def nothing_list(*_a, **_k):
        return []
    monkeypatch.setattr(scanner_module.S, "dex_profile_mints", nothing_list)
    monkeypatch.setattr(scanner_module.S, "dex_boosted_mints", nothing)
    monkeypatch.setattr(scanner_module.S, "gecko_pools", nothing)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_tokens", nothing)
    scanner = Scanner(cfg, rpc=object())
    scanner.v2hot.mints = lambda: {}
    now = time.time()
    _fill_inbox(scanner, 30, now=now)
    mints = sorted(scanner.discovery_work.snapshot())
    _park_in_backoff(scanner, mints[:20], now=now)
    found = run(scanner._discover())
    assert set(found) == set(mints[20:])
