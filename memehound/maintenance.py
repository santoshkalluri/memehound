"""Immutable maintenance handoff values and a coalescing worker."""
from __future__ import annotations

import asyncio
import contextvars
import copy
import copyreg
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Awaitable, Callable, Mapping

from .discovery_contract import FieldProvenance
from .models import Token

# Bounded maintenance admission (2026-08-30, live-confirmed hang:
# `phase: position-exits ... exit:E9YKkrxD` dying at the 120s axe behind
# the shared Jupiter scheduler queue, price-fill eating ~80s first).
# True only inside the maintenance epoch's task tree; every other task —
# the trade path above all — keeps unbounded admission semantics.
MAINTENANCE_CONTEXT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "maintenance_context", default=False)

# Phase round-robin (2026-09-01 queue relief, `maintenance_phase_round_
# robin`): the skippable phases that take turns under soft-deadline
# pressure, in epoch order. The position-exit sweep is deliberately NOT
# here — it is never skipped, only composed down to the time left.
RR_PHASES: tuple[str, ...] = ("mark-sweep", "bag-pairs", "pool-subs",
                              "prune")
# room the round-robin turn needs before the hard axe, on top of the
# admission bound: the exit-sweep floor plus save/radar/done-row time
RR_AXE_MARGIN_S = 5.0


async def admit_maintenance(coro, timeout_s: float, recorder=None):
    """(admitted, result) — the ONE maintenance-admission seam.

    Outside maintenance context the coroutine is awaited plainly:
    identical call sites keep unbounded semantics, and a trade-path
    request can never time out at admission. Inside the context the
    await is bounded by ``maintenance_admission_timeout_s``: a timeout
    cancels the queued item (the Jupiter scheduler's CancelledError
    path removes it cleanly), counts a skip on the phase recorder, and
    returns (False, None) — the item is SKIPPED into the remainder,
    never retried within the same epoch, and the epoch proceeds, so no
    single await can outlive the soft budget any more."""
    if not MAINTENANCE_CONTEXT.get():
        return True, await coro
    try:
        return True, await asyncio.wait_for(
            coro, timeout=max(0.1, float(timeout_s)))
    except asyncio.TimeoutError:
        if recorder is not None:
            try:
                recorder.skip()
            except Exception:
                pass
        return False, None


class MaintenancePhase:
    """Breadcrumb for the live hang hunt (2026-08-30: 5 starts, 5
    timeouts at exactly 120.0s, zero done rows, `remaining: {}` — the
    dying phase was invisible). Plain attributes, updated as each phase
    begins plus a cheap label before each awaited call, so the timeout
    row and the health surface can NAME what was running when the axe
    fell — readable even while the await itself hangs."""

    def __init__(self):
        self.phase = "idle"
        self.since_mono = time.monotonic()
        self.last_label = ""
        self.skips: dict[str, int] = {}   # phase -> admission skips

    def skip(self) -> None:
        """Count one admission-timeout skip under the CURRENT phase."""
        self.skips[self.phase] = self.skips.get(self.phase, 0) + 1

    def reset_skips(self) -> None:
        self.skips = {}

    def enter(self, phase: str, label: str = "") -> None:
        self.phase = str(phase)
        self.since_mono = time.monotonic()
        self.last_label = str(label)

    def label(self, label: str) -> None:
        self.last_label = str(label)

    def snapshot(self) -> dict:
        return {
            "phase": self.phase,
            "phase_age_s": round(
                max(0.0, time.monotonic() - self.since_mono), 1),
            "last_label": self.last_label,
        }


async def wait_for_event_or_stop(
        event: asyncio.Event, stop: asyncio.Event, timeout_s: float) -> str:
    """Consume one coalesced wake, stop request, or bounded timeout.

    Category 1B port: the serialized discovery owner sleeps on this so a
    submitted nomination can wake it immediately while repeated wakeups
    coalesce into one epoch."""
    if stop.is_set():
        return "stop"
    if event.is_set():
        event.clear()
        return "wake"

    event_wait = asyncio.create_task(event.wait())
    stop_wait = asyncio.create_task(stop.wait())
    try:
        done, _pending = await asyncio.wait(
            (event_wait, stop_wait), timeout=max(0.0, float(timeout_s)),
            return_when=asyncio.FIRST_COMPLETED)
        if stop_wait in done and stop.is_set():
            return "stop"
        if event_wait in done and event.is_set():
            event.clear()
            return "wake"
        return "timeout"
    finally:
        event_wait.cancel()
        stop_wait.cancel()
        await asyncio.gather(event_wait, stop_wait, return_exceptions=True)


@dataclass(frozen=True, slots=True)
class PriceObservation:
    value: float
    observed_at: float


_COPY_ATOMIC_TYPES = {str, int, float, bool, type(None), bytes, complex}
_COPY_HOOKS = {"__deepcopy__", "__reduce_ex__", "__reduce__",
               "__getstate__", "__setstate__", "__slots__", "__new__"}


def _copy_snapshot_value(value, memo, originals):
    """Fast path for our plain data models; unknown types keep deepcopy hooks."""
    cls = type(value)
    if cls in _COPY_ATOMIC_TYPES:
        return value
    if id(value) in memo:
        return memo[id(value)]
    if cls is dict:
        originals.append(value)
        result = {}
        memo[id(value)] = result
        for key, item in value.items():
            copied_item = (item if type(item) in _COPY_ATOMIC_TYPES
                           else _copy_snapshot_value(item, memo, originals))
            copied_key = (key if type(key) in _COPY_ATOMIC_TYPES
                          else _copy_snapshot_value(key, memo, originals))
            result[copied_key] = copied_item
        return result
    if cls in (Token, FieldProvenance):
        state = value.__dict__
        if (_COPY_HOOKS.intersection(state)
                or _COPY_HOOKS.intersection(vars(cls))
                or cls in copyreg.dispatch_table):
            return copy.deepcopy(value, memo)
        originals.append(value)
        result = object.__new__(cls)
        memo[id(value)] = result
        # Match deepcopy's separate state-dict reconstruction, including cycles.
        result.__dict__.update(_copy_snapshot_value(state, memo, originals))
        return result
    return copy.deepcopy(value, memo)


@dataclass(frozen=True, slots=True)
class MaintenanceSnapshot:
    epoch: int
    created_at: float
    sol_price: float
    prices: Mapping[str, PriceObservation]
    tokens: Mapping[str, Token]

    @classmethod
    def build(cls, *, epoch, created_at, sol_price, prices, tokens):
        return cls(
            epoch=int(epoch),
            created_at=float(created_at),
            sol_price=float(sol_price),
            prices=MappingProxyType(dict(prices)),
            tokens=MappingProxyType(_copy_snapshot_value(dict(tokens), {}, [])),
        )


class LatestMaintenanceWorker:
    """Run one snapshot at a time, retaining only the newest pending epoch."""

    def __init__(
        self,
        run_one: Callable[[MaintenanceSnapshot], Awaitable[None]],
        timeout_s: float,
        on_event: Callable[[str, MaintenanceSnapshot], None] | None = None,
    ):
        self.run_one = run_one
        self.timeout_s = float(timeout_s)
        self.on_event = on_event
        self._wake = asyncio.Event()
        self._active: MaintenanceSnapshot | None = None
        self._pending: MaintenanceSnapshot | None = None
        self.offered = 0
        self.rejected = 0
        self.coalesced = 0
        self.completed = 0
        self.timeouts = 0
        self.errors = 0
        self.max_active = 0

    @property
    def active_epoch(self) -> int | None:
        return self._active.epoch if self._active is not None else None

    @property
    def pending_epoch(self) -> int | None:
        return self._pending.epoch if self._pending is not None else None

    def offer(self, snapshot: MaintenanceSnapshot) -> bool:
        """Offer a snapshot, rejecting stale work and replacing older pending work."""
        active_epoch = self.active_epoch
        pending_epoch = self.pending_epoch
        if ((active_epoch is not None and snapshot.epoch <= active_epoch)
                or (pending_epoch is not None and snapshot.epoch <= pending_epoch)):
            self.rejected += 1
            return False
        coalesced = self._pending is not None
        self._pending = snapshot
        self.offered += 1
        self._wake.set()
        if coalesced:
            self.coalesced += 1
            self._emit("maintenance-coalesced", snapshot)
        return True

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            snapshot = self._take_pending()
            if snapshot is None:
                await self._wait_for_work_or_stop(stop)
                continue

            self._active = snapshot
            self.max_active = max(self.max_active, 1)
            self._emit("maintenance-start", snapshot)
            try:
                await asyncio.wait_for(self.run_one(snapshot), timeout=self.timeout_s)
            except asyncio.TimeoutError:
                self.timeouts += 1
                self._emit("maintenance-timeout", snapshot)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.errors += 1
                self._emit("maintenance-error", snapshot)
            else:
                self.completed += 1
                self._emit("maintenance-done", snapshot)
            finally:
                self._active = None

    def _take_pending(self) -> MaintenanceSnapshot | None:
        snapshot = self._pending
        self._pending = None
        self._wake.clear()
        return snapshot

    async def _wait_for_work_or_stop(self, stop: asyncio.Event) -> None:
        wake_wait = asyncio.create_task(self._wake.wait())
        stop_wait = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait((wake_wait, stop_wait),
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            wake_wait.cancel()
            stop_wait.cancel()
            await asyncio.gather(wake_wait, stop_wait, return_exceptions=True)

    def _emit(self, kind: str, snapshot: MaintenanceSnapshot) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, snapshot)
            except Exception:
                pass
