"""Monotonic source clocks for discovery collection.

This module owns timing only.  Provider calls and parse-success decisions stay
with the scanner.

Category 1B architecture, ported verbatim onto validated main (2026-08-29).
The clocks arm only behind ``discovery.source_aware_enabled``; flag-off
discovery keeps polling every provider on the scan clock. Parse success is
judged by the caller from typed ``discovery_contract.SourceResult`` outcomes
— this module never inspects payloads.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(slots=True)
class SourceClock:
    name: str
    interval_s: float
    next_due: float = 0.0
    last_attempt: float = 0.0
    last_success: float = 0.0
    last_failure: float = 0.0
    failures: int = 0


class SourceSchedule:
    """A provider-neutral schedule driven by caller-supplied monotonic time."""

    def __init__(self, intervals: Mapping[str, float], *,
                 retry_base_s: float = 5.0,
                 retry_cap_s: float = 300.0) -> None:
        if not isinstance(intervals, Mapping) or not intervals:
            raise ValueError("source intervals must be a non-empty mapping")
        self.retry_base_s = self._positive(retry_base_s, "retry_base_s")
        self.retry_cap_s = self._positive(retry_cap_s, "retry_cap_s")
        if self.retry_base_s > self.retry_cap_s:
            raise ValueError("retry_base_s must not exceed retry_cap_s")
        self.clocks: dict[str, SourceClock] = {}
        for name, interval in intervals.items():
            if type(name) is not str or not name.strip():
                raise ValueError("source names must be non-empty text")
            self.clocks[name] = SourceClock(
                name=name,
                interval_s=self._positive(interval, f"interval for {name}"),
            )

    @staticmethod
    def _positive(value: object, label: str) -> float:
        if isinstance(value, bool) or type(value) not in (int, float):
            raise ValueError(f"{label} must be a positive finite number")
        number = float(value)
        if not math.isfinite(number) or number <= 0.0:
            raise ValueError(f"{label} must be a positive finite number")
        return number

    @staticmethod
    def _now(value: object) -> float:
        if isinstance(value, bool) or type(value) not in (int, float):
            raise ValueError("now must be a finite nonnegative number")
        number = float(value)
        if not math.isfinite(number) or number < 0.0:
            raise ValueError("now must be a finite nonnegative number")
        return number

    def _clock(self, name: str) -> SourceClock:
        try:
            return self.clocks[name]
        except KeyError:
            raise KeyError(f"unknown discovery source: {name}") from None

    def due(self, now: float) -> tuple[str, ...]:
        now = self._now(now)
        return tuple(name for name, clock in self.clocks.items()
                     if clock.next_due <= now)

    def next_due_at(self) -> float:
        """Return the earliest configured source deadline."""
        return min(clock.next_due for clock in self.clocks.values())

    def note_attempt(self, name: str, now: float) -> None:
        now = self._now(now)
        clock = self._clock(name)
        clock.last_attempt = now
        clock.next_due = now + clock.interval_s

    def note_success(self, name: str, now: float) -> None:
        now = self._now(now)
        clock = self._clock(name)
        clock.last_success = now
        clock.failures = 0
        clock.next_due = clock.last_attempt + clock.interval_s

    def note_failure(self, name: str, now: float) -> None:
        now = self._now(now)
        clock = self._clock(name)
        clock.last_failure = now
        clock.failures += 1
        exponent = min(clock.failures - 1, 62)
        delay = min(self.retry_base_s * (2 ** exponent), self.retry_cap_s)
        clock.next_due = now + delay


__all__ = ["SourceClock", "SourceSchedule"]
