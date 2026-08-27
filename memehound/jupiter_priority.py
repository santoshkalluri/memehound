"""Priority and organization isolation for Jupiter API work.

Keys are accepted by the scheduler but are never returned from snapshots,
exceptions, or representations.  Each organization owns its own pacer; the
Developer queue is work-conserving and orders queued work by money-path
priority before submission time.
"""
from __future__ import annotations

import asyncio
import heapq
import inspect
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, TypeVar

DEVELOPER = "developer"
FREE_CANDIDATES = "free-candidates"
FREE_DUST_A = "free-dust-a"
FREE_DUST_B = "free-dust-b"

PRIORITY = {
    "actual_trade": 0,
    "position_mark": 1,
    "urgent_position": 2,
    "normal_position": 3,
    "candidate_enrichment": 4,
    "background": 5,
}

T = TypeVar("T")


@dataclass(frozen=True)
class PriceMark:
    value: float
    source: str
    observed_at: float
    fresh: bool
    liquidity_usd: float | None = None
    decimals: int | None = None
    block_id: int | None = None
    created_at: str | None = None

    def age_s(self, now: float | None = None) -> float:
        return max(0.0, (time.time() if now is None else now)
                   - self.observed_at)


@dataclass(order=True)
class _Queued:
    priority: int
    sequence: int
    payload: object = field(compare=False)
    operation: object = field(default=None, compare=False)
    future: object = field(default=None, compare=False)
    purpose: str = field(default="other", compare=False)
    enqueued_at: float = field(default=0.0, compare=False)
    task: asyncio.Task | None = field(default=None, compare=False)


@dataclass
class OrganizationLane:
    name: str
    key: str = field(repr=False)
    rps: float
    next_at: float = 0.0
    queue: list[_Queued] = field(default_factory=list, repr=False)
    worker: asyncio.Task | None = field(default=None, repr=False)
    in_flight: set[asyncio.Task] = field(default_factory=set, repr=False)
    sequence: int = 0
    calls: int = 0
    failures: int = 0
    rate_limits: int = 0
    latency_total_ms: float = 0.0
    max_backlog: int = 0
    priorities: dict[str, int] = field(default_factory=dict)
    last_aged_background_at: float = float("-inf")

    @property
    def interval_s(self) -> float:
        return 1.0 / max(0.001, self.rps)


class JupiterPriorityScheduler:
    """Four independent API lanes with a priority queue per organization."""

    def __init__(self, keys: dict[str, str] | None = None,
                 developer_rps: float = 9.0, free_rps: float = 1.0,
                 max_in_flight: int = 16,
                 background_max_wait_s: float = 5.0,
                 background_service_interval_s: float = 5.0,
                 clock: Callable[[], float] = time.monotonic,
                 sleeper: Callable[[float], Awaitable] = asyncio.sleep):
        keys = keys or {}
        supplied = [str(value) for value in keys.values() if value]
        if len(supplied) != len(set(supplied)):
            raise ValueError("Jupiter role credentials must be unique")
        self._clock = clock
        self._sleep = sleeper
        self._max_in_flight = max(2, int(max_in_flight))
        self._in_flight = 0
        self._background_in_flight = 0
        self._peak_in_flight = 0
        self._background_max_wait_s = max(0.1, float(background_max_wait_s))
        self._background_service_interval_s = max(
            0.1, float(background_service_interval_s))
        self._capacity_changed = asyncio.Event()
        self._lanes = {
            DEVELOPER: OrganizationLane(DEVELOPER,
                                        str(keys.get(DEVELOPER) or ""),
                                        min(9.0, max(0.1, developer_rps))),
            FREE_CANDIDATES: OrganizationLane(
                FREE_CANDIDATES, str(keys.get(FREE_CANDIDATES) or ""),
                min(1.0, max(0.1, free_rps))),
            FREE_DUST_A: OrganizationLane(
                FREE_DUST_A, str(keys.get(FREE_DUST_A) or ""),
                min(1.0, max(0.1, free_rps))),
            FREE_DUST_B: OrganizationLane(
                FREE_DUST_B, str(keys.get(FREE_DUST_B) or ""),
                min(1.0, max(0.1, free_rps))),
        }
        self._dust_cursor = 0

    def lane(self, name: str) -> OrganizationLane:
        return self._lanes[name]

    def has_key(self, name: str) -> bool:
        return bool(self._lanes[name].key)

    def note_rate_limits(self, name: str, count: int = 1) -> None:
        self._lanes[name].rate_limits += max(0, int(count))

    def configured(self) -> bool:
        """Whether any explicit organization role activates role mode."""
        return any(state.key for state in self._lanes.values())

    def auth(self, name: str) -> dict:
        key = self._lanes[name].key
        return {"headers": {"x-api-key": key}} if key else {}

    async def request(self, lane: str, priority: str,
                      operation: Callable[[], Awaitable[T]],
                      purpose: str = "other") -> T:
        state = self._lanes[lane]
        if not state.key:
            raise RuntimeError(f"Jupiter organization lane is not configured: {lane}")
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        state.sequence += 1
        item = _Queued(
            priority=PRIORITY.get(priority, PRIORITY["background"]),
            sequence=state.sequence,
            payload=None,
            operation=operation,
            future=future,
            purpose=purpose,
            enqueued_at=self._clock())
        heapq.heappush(state.queue, item)
        self._capacity_changed.set()
        state.max_backlog = max(state.max_backlog, len(state.queue))
        if state.worker is None or state.worker.done():
            self._start_worker(state)
        try:
            return await future
        except asyncio.CancelledError:
            future.cancel()
            if item.task is not None:
                item.task.cancel()
            else:
                removed = self._remove_queued(state, item)
                if (removed and not state.queue and state.worker is not None
                        and state.worker is not asyncio.current_task()):
                    state.worker.cancel()
            self._capacity_changed.set()
            raise

    async def _work(self, state: OrganizationLane) -> None:
        # Let calls submitted in the same event-loop turn meet in the heap.
        await asyncio.sleep(0)
        try:
            while True:
                self._purge_done(state)
                if not state.queue:
                    break
                delay = state.next_at - self._clock()
                if delay > 0:
                    await self._sleep(delay)
                self._purge_done(state)
                if not state.queue:
                    continue
                while True:
                    index, _aged = self._next_item(state)
                    priority = state.queue[index].priority
                    if self._capacity_available(priority):
                        break
                    self._capacity_changed.clear()
                    self._purge_done(state)
                    if not state.queue:
                        break
                    index, _aged = self._next_item(state)
                    if self._capacity_available(state.queue[index].priority):
                        continue
                    await self._capacity_changed.wait()
                if not state.queue:
                    continue
                # Select only after pacing/capacity waits. A new trade still
                # preempts, while one old background item gets bounded service.
                index, aged = self._next_item(state)
                item = self._pop_index(state, index)
                if item.future.done():
                    continue
                if aged:
                    state.last_aged_background_at = self._clock()
                state.next_at = max(
                    state.next_at, self._clock()) + state.interval_s
                priority_name = next(
                    (name for name, number in PRIORITY.items()
                     if number == item.priority), "background")
                state.priorities[priority_name] = (
                    state.priorities.get(priority_name, 0) + 1)
                self._in_flight += 1
                if item.priority != PRIORITY["actual_trade"]:
                    self._background_in_flight += 1
                self._peak_in_flight = max(
                    self._peak_in_flight, self._in_flight)
                state.calls += 1
                task = asyncio.create_task(self._execute(state, item))
                item.task = task
                state.in_flight.add(task)
                task.add_done_callback(state.in_flight.discard)
        finally:
            state.worker = None

    def _start_worker(self, state: OrganizationLane) -> None:
        worker = asyncio.create_task(self._work(state))
        state.worker = worker

        def done(finished: asyncio.Task) -> None:
            try:
                finished.exception()
            except asyncio.CancelledError:
                pass
            if state.worker is finished:
                state.worker = None
            if state.queue and state.worker is None:
                self._start_worker(state)

        worker.add_done_callback(done)

    @staticmethod
    def _pop_index(state: OrganizationLane, index: int) -> _Queued:
        if index == 0:
            return heapq.heappop(state.queue)
        item = state.queue.pop(index)
        heapq.heapify(state.queue)
        return item

    @staticmethod
    def _remove_queued(state: OrganizationLane, item: _Queued) -> bool:
        try:
            state.queue.remove(item)
        except ValueError:
            return False
        heapq.heapify(state.queue)
        return True

    @staticmethod
    def _purge_done(state: OrganizationLane) -> None:
        kept = [item for item in state.queue
                if item.future is None or not item.future.done()]
        if len(kept) != len(state.queue):
            state.queue[:] = kept
            heapq.heapify(state.queue)

    def _next_item(self, state: OrganizationLane) -> tuple[int, bool]:
        now = self._clock()
        actual = [(item.sequence, index) for index, item in enumerate(state.queue)
                  if item.priority == PRIORITY["actual_trade"]]
        if actual:
            return min(actual)[1], False
        position_marks = [
            (item.sequence, index) for index, item in enumerate(state.queue)
            if item.priority == PRIORITY["position_mark"]]
        if position_marks:
            return min(position_marks)[1], False
        can_age = (now - state.last_aged_background_at
                   >= self._background_service_interval_s)
        if can_age:
            aged = [(item.enqueued_at, item.sequence, index)
                    for index, item in enumerate(state.queue)
                    if (item.priority == PRIORITY["background"]
                        and now - item.enqueued_at
                        >= self._background_max_wait_s)]
            if aged:
                return min(aged)[2], True
        return 0, False

    def _capacity_available(self, priority: int) -> bool:
        if priority == PRIORITY["actual_trade"]:
            return self._in_flight < self._max_in_flight
        if priority == PRIORITY["position_mark"]:
            # The mark may use the second reserved slot, but not the execution
            # slot. This keeps full-book monitoring alive during slow Free and
            # background HTTP without weakening transaction priority.
            return (self._in_flight < self._max_in_flight
                    and self._background_in_flight < self._max_in_flight - 1)
        # Preserve one slot for execution and one for the next full-book mark.
        # Tiny test configurations still make progress with one ordinary slot.
        ordinary_limit = max(1, self._max_in_flight - 2)
        return (self._in_flight < self._max_in_flight - 1
                and self._background_in_flight < ordinary_limit)

    async def _execute(self, state: OrganizationLane, item: _Queued) -> None:
        started = self._clock()
        try:
            result = item.operation()
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            state.failures += 1
            if not item.future.done():
                item.future.set_exception(exc)
        else:
            if result is None:
                state.failures += 1
            if not item.future.done():
                item.future.set_result(result)
        finally:
            state.latency_total_ms += max(
                0.0, (self._clock() - started) * 1000.0)
            self._in_flight -= 1
            if item.priority != PRIORITY["actual_trade"]:
                self._background_in_flight -= 1
            self._capacity_changed.set()

    def enqueue_for_test(self, lane: str, priority: str, payload: object) -> None:
        state = self._lanes[lane]
        state.sequence += 1
        heapq.heappush(state.queue, _Queued(
            PRIORITY.get(priority, PRIORITY["background"]),
            state.sequence, payload, enqueued_at=self._clock()))

    def pop_for_test(self, lane: str):
        return heapq.heappop(self._lanes[lane].queue).payload

    def dust_batches(self, mints: list[str], batch_size: int = 50,
                     rounds: int | None = None) -> list[tuple[str, list[str]]]:
        """Fair FIFO sweep split across the two dust organizations."""
        unique = list(dict.fromkeys(m for m in mints if m))
        limit = len(unique) if rounds is None else min(
            len(unique), max(0, rounds) * 2 * max(1, batch_size))
        out = []
        for start in range(0, limit, max(1, batch_size)):
            lane = (FREE_DUST_A if self._dust_cursor % 2 == 0
                    else FREE_DUST_B)
            self._dust_cursor += 1
            out.append((lane, unique[start:start + max(1, batch_size)]))
        return out

    def snapshot(self) -> dict:
        """Credential-free operational state suitable for logs/dashboards."""
        now = self._clock()
        oldest_age = {
            name: max(0.0, now - min(
                (item.enqueued_at for item in state.queue), default=now))
            for name, state in self._lanes.items()
        }
        lanes = {name: {
            "configured": bool(state.key),
            "rps": state.rps,
            "calls": state.calls,
            "failures": state.failures,
            "rate_limits": state.rate_limits,
            "backlog": len(state.queue),
            "in_flight": len(state.in_flight),
            "max_backlog": state.max_backlog,
            "oldest_backlog_age_s": oldest_age[name],
            "degraded_cadence_s": max(
                0.0, oldest_age[name] - state.interval_s),
            "mean_latency_ms": (state.latency_total_ms / state.calls
                                if state.calls else 0.0),
            "priorities": dict(state.priorities),
        } for name, state in self._lanes.items()}
        lanes["_total"] = {"in_flight": self._in_flight,
                           "peak_in_flight": self._peak_in_flight,
                           "max_in_flight": self._max_in_flight}
        return lanes


def prioritize_dust(rows: list[dict], *, now: float | None = None,
                    starvation_s: float = 30.0) -> list[str]:
    """Order paper/research mints while aging every item toward service."""
    now = time.time() if now is None else float(now)

    def key(row: dict):
        last = float(row.get("last_checked") or 0.0)
        starved = starvation_s > 0 and now - last >= starvation_s
        kind = str(row.get("kind") or "research").lower()
        recent_activity = now - float(row.get("activity_at") or 0.0) <= 30.0
        meaningful = float(row.get("value_usd") or 0.0) >= 1.0
        if meaningful:
            tier = 1
        elif recent_activity:
            tier = 2
        elif kind in {"paper", "micro", "micro-bag"}:
            tier = 3
        elif kind in {"ghost", "vault"}:
            tier = 4
        else:
            tier = 5
        return (-1 if starved else tier, last, str(row.get("mint") or ""))

    return [str(row["mint"]) for row in sorted(
        (row for row in rows if row.get("mint")), key=key)]


def prioritize_positions(rows: list[dict], *,
                         now: float | None = None) -> list[str]:
    """Risk first, then oldest quoted healthy position for fair rotation."""
    now = time.time() if now is None else float(now)

    def key(row: dict):
        opened = float(row.get("opened") or 0.0)
        activity = float(row.get("pool_activity_at") or 0.0)
        pnl = float(row.get("pnl_pct") or 0.0)
        stop = float(row.get("stop_pct", -20.0))
        liquidity_delta = abs(float(row.get("liquidity_change_pct") or 0.0))
        risky = bool(row.get("risky")) or (
            0 < now - opened <= 60.0
            or 0 <= now - activity <= 10.0
            or pnl <= stop + 5.0
            or liquidity_delta >= 20.0
            or bool(row.get("urgent")))
        return (0 if risky else 1,
                float(row.get("last_quote") or 0.0),
                str(row.get("mint") or ""))

    return [str(row["mint"]) for row in sorted(
        (row for row in rows if row.get("mint")), key=key)]


def select_position_quotes(rows: list[dict], limit: int = 8) -> list[str]:
    """Risk-first selection with one rotating healthy fairness slot."""
    limit = max(0, int(limit))
    if not limit:
        return []
    valid = [row for row in rows if row.get("mint")]
    by_age = lambda row: (float(row.get("last_quote") or 0.0),
                          str(row["mint"]))
    risky = sorted((row for row in valid if row.get("risky")), key=by_age)
    healthy = sorted((row for row in valid if not row.get("risky")), key=by_age)
    healthy_slots = 1 if risky and healthy and limit > 1 else 0
    selected = risky[:limit - healthy_slots]
    selected += healthy[:limit - len(selected)]
    if len(selected) < limit:
        chosen = {row["mint"] for row in selected}
        selected += [row for row in risky
                     if row["mint"] not in chosen][:limit - len(selected)]
    return [str(row["mint"]) for row in selected]


def record_quote_observation(observed: dict[str, float], mint: str,
                             quote: dict | None, at: float) -> bool:
    """Advance quote freshness only for an actual Jupiter response."""
    if not isinstance(quote, dict):
        return False
    observed[mint] = float(at)
    return True


def developer_background_batches(*, position_batch: bool, quote_calls: int,
                                 mints: list[str], pending_quote_calls: int = 0,
                                 target_calls: int = 9,
                                 batch_size: int = 50) -> list[list[str]]:
    """Fill otherwise-idle Developer slots with low-priority price batches."""
    quote_pressure = max(0, int(quote_calls), int(pending_quote_calls))
    used = (1 if position_batch else 0) + quote_pressure
    slots = max(0, int(target_calls) - used)
    size = max(1, min(50, int(batch_size)))
    unique = list(dict.fromkeys(m for m in mints if m))
    return [unique[i * size:(i + 1) * size]
            for i in range(min(slots, (len(unique) + size - 1) // size))]
