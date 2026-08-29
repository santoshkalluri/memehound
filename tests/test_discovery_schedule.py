"""Monotonic per-source discovery clocks (category 1B port, timing only)."""
import math

import pytest

from memehound.discovery_schedule import SourceSchedule

# the owner-approved 1B cadences: these arm ONLY behind the source-aware
# flag; flag-off discovery keeps polling every provider on the scan clock
EXPECTED = {
    "event-drains": 5.0,
    "gecko-lists": 30.0,
    "dex-lists": 60.0,
    "gmgn-flow": 60.0,
    "gmgn-market": 300.0,
    "full-reexamine": 45.0,
}


def test_source_schedule_uses_exact_intervals():
    schedule = SourceSchedule(EXPECTED)

    assert schedule.due(100.0) == tuple(EXPECTED)
    for name in EXPECTED:
        schedule.note_attempt(name, 100.0)
        schedule.note_success(name, 100.0)

    assert schedule.due(104.9) == ()
    assert schedule.due(105.0) == ("event-drains",)
    assert schedule.due(130.0) == ("event-drains", "gecko-lists")
    assert schedule.due(145.0) == (
        "event-drains", "gecko-lists", "full-reexamine")
    assert schedule.due(160.0) == (
        "event-drains", "gecko-lists", "dex-lists", "gmgn-flow",
        "full-reexamine",
    )
    assert schedule.due(400.0) == tuple(EXPECTED)


def test_source_failure_advances_attempt_not_success_and_backs_off():
    schedule = SourceSchedule(EXPECTED, retry_base_s=5.0, retry_cap_s=300.0)

    schedule.note_success("gmgn-market", 100.0)
    schedule.note_attempt("gmgn-market", 400.0)
    schedule.note_failure("gmgn-market", 403.0)
    clock = schedule.clocks["gmgn-market"]

    assert clock.last_attempt == 400.0
    assert clock.last_success == 100.0
    assert clock.last_failure == 403.0
    assert clock.failures == 1
    assert clock.next_due == 408.0
    assert "gmgn-market" not in schedule.due(407.9)
    assert "gmgn-market" in schedule.due(408.0)

    now = 408.0
    for expected_delay in (10.0, 20.0, 40.0, 80.0, 160.0, 300.0, 300.0):
        schedule.note_attempt("gmgn-market", now)
        schedule.note_failure("gmgn-market", now + 2.0)
        assert schedule.clocks["gmgn-market"].last_attempt == now
        assert schedule.clocks["gmgn-market"].last_failure == now + 2.0
        assert schedule.clocks["gmgn-market"].next_due == (
            now + 2.0 + expected_delay)
        now += 2.0
        now += expected_delay


def test_attempt_reserves_source_until_result_is_reported():
    schedule = SourceSchedule(EXPECTED)

    schedule.note_attempt("dex-lists", 20.0)

    assert schedule.clocks["dex-lists"].last_attempt == 20.0
    assert "dex-lists" not in schedule.due(79.9)
    assert "dex-lists" in schedule.due(80.0)


def test_slow_peer_does_not_shift_a_successful_sources_logical_deadline():
    schedule = SourceSchedule(EXPECTED)

    schedule.note_attempt("gecko-lists", 100.0)
    schedule.note_success("gecko-lists", 140.0)

    clock = schedule.clocks["gecko-lists"]
    assert clock.last_success == 140.0
    assert clock.next_due == 130.0
    assert "gecko-lists" in schedule.due(140.0)


def test_next_due_at_exposes_the_earliest_deadline():
    schedule = SourceSchedule(EXPECTED)
    assert schedule.next_due_at() == 0.0

    for name in EXPECTED:
        schedule.note_attempt(name, 100.0)
        schedule.note_success(name, 100.0)

    assert schedule.next_due_at() == 105.0      # event-drains leads


@pytest.mark.parametrize("intervals", [
    {}, None, {"": 5.0}, {"x": 0.0}, {"x": -1.0}, {"x": True},
    {"x": float("nan")}, {"x": float("inf")}, {5: 5.0},
])
def test_invalid_intervals_are_rejected(intervals):
    with pytest.raises((ValueError, TypeError)):
        SourceSchedule(intervals)


@pytest.mark.parametrize("bounds", [
    {"retry_base_s": 0.0}, {"retry_cap_s": 0.0},
    {"retry_base_s": 400.0, "retry_cap_s": 300.0},
    {"retry_base_s": float("nan")}, {"retry_base_s": True},
])
def test_invalid_retry_bounds_are_rejected(bounds):
    with pytest.raises(ValueError):
        SourceSchedule(EXPECTED, **bounds)


@pytest.mark.parametrize("now", [
    -1.0, float("nan"), float("inf"), True, "5",
])
def test_invalid_now_is_rejected(now):
    schedule = SourceSchedule(EXPECTED)
    with pytest.raises(ValueError):
        schedule.due(now)
    with pytest.raises(ValueError):
        schedule.note_attempt("dex-lists", now)


def test_unknown_source_names_raise():
    schedule = SourceSchedule(EXPECTED)
    with pytest.raises(KeyError):
        schedule.note_attempt("unknown", 1.0)
    with pytest.raises(KeyError):
        schedule.note_success("unknown", 1.0)
    with pytest.raises(KeyError):
        schedule.note_failure("unknown", 1.0)


def test_failure_backoff_never_overflows():
    schedule = SourceSchedule({"x": 5.0}, retry_base_s=5.0,
                              retry_cap_s=300.0)
    for _ in range(200):                     # exponent is clamped
        schedule.note_failure("x", 1_000.0)
    clock = schedule.clocks["x"]
    assert clock.failures == 200
    assert math.isfinite(clock.next_due)
    assert clock.next_due == 1_300.0         # capped at retry_cap_s
