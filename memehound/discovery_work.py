"""Source-neutral normalized ingress for discovery work.

This module deliberately records only nomination evidence.  It has no scanner,
provider, Fomo, market-data, scoring, or trading dependencies.

Category 1B architecture, ported onto validated main (2026-08-29). The port
keeps the original durable-inbox contract whole and adapts three things to
main's discovery truth:

- the candidate (policy) source families now cover main's full discovery
  universe — category 1D recovery provenance (``pumpportal-backfill:*``),
  v2 book re-promotions and the reconstructible list families — so a v1
  claims file migrates with exactly the dueness main's registry gave it.
  Fomo and unknown providers stay evidence-only (the Fomo compatibility
  contract): durable provenance, never due work.
- rows carry a ``parked`` bit: the FIX-5 source-cap park (a capped durable
  one-shot is deferred — durable on disk, exempt from examination — never
  destroyed). ``due()`` and the owner-wake deadline skip parked rows; the
  admission layer above parks and re-admits them. A v1 row's ``deferred``
  flag migrates losslessly.
- ``shed()`` records the 1E durable-displacement outcome distinctly from
  acknowledgement: a shed candidate is a LOST obligation, never a resolved
  one.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Callable


_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_BASE58_INDEX = {character: index for index, character in enumerate(_BASE58_ALPHABET)}
_MAX_SOURCE_LENGTH = 128
_MAX_KIND_LENGTH = 64
_MAX_ERROR_LENGTH = 512
_RETRY_BASE_S = 5.0
_RETRY_MAX_S = 300.0
_MAX_ATTEMPTS = 8
# rate-aware second resolver (2026-09-01): in-memory policy counters
_SECOND_RESOLVER_POLICY_KEYS = (
    "yielded_backoff", "yielded_bucket", "terminal_404")
_TOTAL_NAMES = (
    "acked_total",
    "expired_total",
    "capacity_refused_total",
    "accepted_total",
    "resolved_total",
    "refused_total",
    "lost_total",
    "shed_total",
    "load_error_total",
)
_MAPPING_PROXY_TYPE = type(MappingProxyType({}))
# Policy-bearing discovery families, aligned with main's registry: every
# source main's scanner examines may create due work here. The exact names
# and the prefix families mirror discovery_fairness's kind tables — change
# them TOGETHER or migration dueness and lane classification drift apart.
_CANDIDATE_SOURCES = frozenset({
    "profile",
    "boost",
    "gecko-new",
    "gecko-trend",
    "launch-recheck",
    "manual",
    "x-wave",
    "x-first",
    "ag-alert",
})
# plain-prefix families (fairness table parity: gmgn*, gecko-*, v2:*)
_CANDIDATE_PREFIXES = ("gmgn", "gecko-", "v2:")
# labeled one-shot families: a bounded lowercase label follows the colon
# (birth venues; category 1D recovery kinds such as create/migration)
# Category 3 part 6b (2026-09-25): ``tap:<feed>`` — the live-feed taps
# (fomo-trending / fomo-graduated / fomo-most-held / fomo-ranked-list /
# x-first / ag-alert / gmgn-kol) nominate between scans under
# fomo_taps.nominations: live; the labels are bounded like birth venues
_LABELED_CANDIDATE_PREFIXES = ("birth:", "pumpportal-backfill:", "tap:")
_BIRTH_VENUE_ALNUM = frozenset(
    "abcdefghijklmnopqrstuvwxyz0123456789")
_BIRTH_VENUE_CHARS = _BIRTH_VENUE_ALNUM | {"-", "_"}


class NominationResult(Enum):
    """The outcome of adding one nomination to the work inbox."""

    NEW = "new"
    MERGED = "merged"
    REJECTED = "rejected"


class DurabilityUncertainError(OSError):
    """The new canonical file is visible but its directory was not synced."""


class DiscoveryWorkLoadError(RuntimeError):
    """The canonical inbox could not be trusted and is mutation-locked."""


class _InvalidMetadata:
    __slots__ = ()


_INVALID_METADATA = _InvalidMetadata()


def _freeze_json(value: object) -> object:
    if isinstance(value, dict):
        return MappingProxyType({
            key: _freeze_json(item) for key, item in value.items()
        })
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _is_json_native(value: object, seen: set[int] | None = None) -> bool:
    """Require raw metadata to be a JSON object without key coercion."""
    if value is None or type(value) in (str, bool, int):
        return True
    if type(value) is float:
        return math.isfinite(value)
    if type(value) not in (dict, list):
        return False
    if seen is None:
        seen = set()
    identity = id(value)
    if identity in seen:
        return False
    seen.add(identity)
    try:
        if type(value) is dict:
            return all(type(key) is str and _is_json_native(item, seen)
                       for key, item in value.items())
        return all(_is_json_native(item, seen) for item in value)
    finally:
        seen.remove(identity)


def _metadata_snapshot(value: object) -> Mapping[str, object] | None:
    """Return an immutable copy only when strict JSON accepts the evidence."""
    try:
        if type(value) is not dict or not _is_json_native(value):
            return None
        decoded = json.loads(json.dumps(value, allow_nan=False))
        if type(decoded) is not dict:
            return None
        snapshot = _freeze_json(decoded)
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None
    if not isinstance(snapshot, Mapping):
        return None
    return snapshot


@dataclass(frozen=True, slots=True)
class DiscoveryNomination:
    mint: str
    source: str
    source_at: float
    received_at: float
    kind: str = "candidate"
    metadata: Mapping[str, object] = field(default_factory=dict)
    evidence_only: bool = False

    def __post_init__(self) -> None:
        snapshot = _metadata_snapshot(self.metadata)
        object.__setattr__(
            self, "metadata", snapshot if snapshot is not None else _INVALID_METADATA
        )


@dataclass(frozen=True, slots=True)
class DiscoveryWork:
    mint: str
    sources: frozenset[str]
    candidate_sources: frozenset[str]
    kinds: frozenset[str]
    first_received_at: float
    last_received_at: float
    next_attempt_at: float
    attempts: int
    last_error: str
    evaluation_pending: bool = False
    completed_steps: frozenset[str] = frozenset()
    active_steps: frozenset[str] = frozenset()
    # FIX-5 source-cap park: durable on disk, exempt from examination until
    # the admission layer re-admits it. Never set by the store itself.
    parked: bool = False
    _generation: int = field(default=0, repr=False, compare=True)


def is_solana_mint(value: object) -> bool:
    """Return true only for base58 text that decodes to a 32-byte key."""
    if type(value) is not str or not 32 <= len(value) <= 44:
        return False
    try:
        number = 0
        for character in value:
            number = number * 58 + _BASE58_INDEX[character]
    except KeyError:
        return False
    decoded = b"\0" * (len(value) - len(value.lstrip("1")))
    if number:
        decoded += number.to_bytes((number.bit_length() + 7) // 8, "big")
    return len(decoded) == 32


def _finite_nonnegative(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number >= 0.0


def _bounded_text(value: object, maximum: int) -> bool:
    return type(value) is str and bool(value.strip()) and len(value) <= maximum


def _valid_nomination(nomination: object) -> bool:
    if type(nomination) is not DiscoveryNomination:
        return False
    return (
        is_solana_mint(nomination.mint)
        and _bounded_text(nomination.source, _MAX_SOURCE_LENGTH)
        and _bounded_text(nomination.kind, _MAX_KIND_LENGTH)
        and _finite_nonnegative(nomination.source_at)
        and _finite_nonnegative(nomination.received_at)
        and type(nomination.metadata) is _MAPPING_PROXY_TYPE
        and type(nomination.evidence_only) is bool
    )


def _is_candidate_source(source: str) -> bool:
    """Classify only established policy-bearing discovery source families.

    Fomo (``fomo:*``) and every unknown provider default to evidence-only:
    durable provenance that can never become due work, wake the owner, or
    reach a provider — Category 2 must explicitly promote it first.
    """
    if source in _CANDIDATE_SOURCES:
        return True
    if source.startswith(_CANDIDATE_PREFIXES):
        return True
    for prefix in _LABELED_CANDIDATE_PREFIXES:
        if not source.startswith(prefix):
            continue
        label = source[len(prefix):]
        return (1 <= len(label) <= 16
                and label[0] in _BIRTH_VENUE_ALNUM
                and label[-1] in _BIRTH_VENUE_ALNUM
                and all(character in _BIRTH_VENUE_CHARS
                        for character in label))
    return False


def _nomination_is_candidate(nomination: DiscoveryNomination) -> bool:
    return (not nomination.evidence_only
            and _is_candidate_source(nomination.source))


def is_policy_nomination(nomination: object) -> bool:
    """Return whether valid ingress creates a Category 1 policy obligation."""
    return (type(nomination) is DiscoveryNomination
            and _valid_nomination(nomination)
            and _nomination_is_candidate(nomination))


def _candidate_sources(sources: Iterable[str]) -> frozenset[str]:
    return frozenset(source for source in sources if _is_candidate_source(source))


class DiscoveryWorkStore:
    """A mint-keyed inbox which keeps source evidence out of market authority."""

    def __init__(self, path: str | Path, *, max_items: int,
                 candidate_reserve: int = 0,
                 retry_base_s: float = _RETRY_BASE_S,
                 retry_cap_s: float = _RETRY_MAX_S,
                 receipt_clock: Callable[[], float] | None = None) -> None:
        if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1:
            raise ValueError("max_items must be a positive integer")
        if (isinstance(candidate_reserve, bool)
                or not isinstance(candidate_reserve, int)
                or not 0 <= candidate_reserve <= max_items):
            raise ValueError(
                "candidate_reserve must be between zero and max_items")
        if (not _finite_nonnegative(retry_base_s)
                or float(retry_base_s) <= 0
                or not _finite_nonnegative(retry_cap_s)
                or float(retry_cap_s) <= 0):
            raise ValueError("retry bounds must be positive finite numbers")
        if float(retry_base_s) > float(retry_cap_s):
            raise ValueError("retry_base_s must not exceed retry_cap_s")
        self.path = Path(path)
        self.max_items = max_items
        self.candidate_reserve = candidate_reserve
        self.retry_base_s = float(retry_base_s)
        self.retry_cap_s = float(retry_cap_s)
        self._receipt_clock = receipt_clock or time.time
        self._items: dict[str, DiscoveryWork] = {}
        self._generations: dict[str, int] = {}
        self._totals = {name: 0 for name in _TOTAL_NAMES}
        self._second_resolver = {"attempts": 0, "hits": 0, "misses": 0}
        # policy counters (yielded_backoff, yielded_bucket, terminal_404)
        # join the block only once arm_second_resolver_policy() ran
        self._pending_refusals = 0
        self._persistence_dirty = False
        self._persistence_error = ""
        self._load_error = ""
        # K3 (2026-09-10): a corrupt file is quarantined and rebuilt at
        # load; these say so in health() for the rest of the process
        self._quarantined = ""
        self._quarantined_at = 0.0
        self._salvaged_rows = 0
        # P8 (2026-09-10): rows that failed validation at load are set
        # aside in a sidecar and COUNTED — never dropped in silence
        self._rows_rejected_at_load = 0
        self._rejected_rows_file = ""
        self._rejected_at = 0.0
        self._load()

    def get(self, mint: str) -> DiscoveryWork | None:
        return self._items.get(mint)

    def snapshot(self) -> dict[str, DiscoveryWork]:
        """A point-in-time copy of every row (rows are immutable)."""
        return dict(self._items)

    @property
    def pending_count(self) -> int:
        return len(self._items)

    @property
    def load_locked(self) -> bool:
        """P3 (2026-09-10): the store could not LOAD (read fault, newer
        schema, failed quarantine) — every nomination is refused, so a
        drain would consume a producer's only copy just to drop it."""
        return bool(self._load_error)

    @property
    def mutation_locked(self) -> bool:
        """Whether external effects must wait for persistence recovery."""
        return bool(
            self._load_error
            or self._persistence_dirty
            or self._persistence_error)

    def sync(self) -> None:
        """Finish a previously failed durable mutation before external work."""
        if self._load_error:
            raise DiscoveryWorkLoadError(self._load_error)
        self._flush_dirty(flush_telemetry=True)

    def nominate(self, nomination: DiscoveryNomination, *,
                 parked: bool = False) -> NominationResult:
        """Record one nomination. ``parked`` applies only to a NEW row: the
        admission layer above decides the FIX-5 park before handing over
        ownership; merges onto an existing row keep its parked state."""
        if self._load_error or not _valid_nomination(nomination):
            return NominationResult.REJECTED
        # K1 (2026-09-10): a dirty flush failing again never stops this
        # row from joining memory; the rewrite below carries both
        self._flush_dirty_retaining()

        try:
            received_at = self._receipt_time(nomination)
        except ValueError:
            return NominationResult.REJECTED
        existing = self._items.get(nomination.mint)
        totals = None
        if existing is None:
            limit = (self.max_items if _nomination_is_candidate(nomination)
                     else self.max_items - self.candidate_reserve)
            if len(self._items) >= limit:
                self._pending_refusals += 1
                return NominationResult.REJECTED
            work = self._next_work(nomination.mint,
                mint=nomination.mint,
                sources=frozenset({nomination.source}),
                candidate_sources=(frozenset({nomination.source})
                                   if _nomination_is_candidate(nomination)
                                   else frozenset()),
                kinds=frozenset({nomination.kind}),
                first_received_at=received_at,
                last_received_at=received_at,
                next_attempt_at=received_at,
                attempts=0,
                last_error="",
                evaluation_pending=False,
                completed_steps=frozenset(),
                active_steps=frozenset(),
                parked=bool(parked),
            )
            if work.candidate_sources:
                totals = dict(self._totals)
                totals["accepted_total"] += 1
            result = NominationResult.NEW
        else:
            policy_was_pending = bool(existing.candidate_sources)
            work = self._merge_nomination(existing, nomination, received_at)
            if work.candidate_sources and not policy_was_pending:
                totals = dict(self._totals)
                totals["accepted_total"] += 1
            result = NominationResult.MERGED

        updated = dict(self._items)
        updated[nomination.mint] = work
        self._persist_replacement(
            updated, totals, retain_on_pre_replace_failure=True)
        return result

    def nominate_many(
            self, nominations: Iterable[DiscoveryNomination], *,
            parked_mints: Iterable[str] = (),
    ) -> tuple[NominationResult, ...]:
        """Record one drained producer batch with a single durable rewrite.

        Mints in ``parked_mints`` create their NEW rows parked (FIX-5) —
        the admission layer computed those verdicts before the handover;
        merges onto existing rows keep the existing parked state."""
        nominations = tuple(nominations)
        parked_mints = frozenset(parked_mints)
        if self._load_error:
            return (NominationResult.REJECTED,) * len(nominations)
        # K1 (2026-09-10): a dirty flush that fails AGAIN must not stop
        # this batch from joining memory — it is retained beside the
        # earlier dirty rows and rewritten with them; the fault is
        # re-raised only once the batch is held (a sustained EIO used to
        # raise here, before the loop, and the whole batch vanished)
        pending_error = self._flush_dirty_retaining()
        updated = dict(self._items)
        previous_generations = dict(self._generations)
        results: list[NominationResult] = []
        changed = False
        refused = 0
        accepted = 0
        for nomination in nominations:
            if not _valid_nomination(nomination):
                results.append(NominationResult.REJECTED)
                continue
            try:
                received_at = self._receipt_time(nomination)
            except ValueError:
                results.append(NominationResult.REJECTED)
                continue
            existing = updated.get(nomination.mint)
            if existing is None:
                limit = (self.max_items if _nomination_is_candidate(nomination)
                         else self.max_items - self.candidate_reserve)
                if len(updated) >= limit:
                    refused += 1
                    results.append(NominationResult.REJECTED)
                    changed = True
                    continue
                work = self._next_work(
                    nomination.mint,
                    mint=nomination.mint,
                    sources=frozenset({nomination.source}),
                    candidate_sources=(frozenset({nomination.source})
                                       if _nomination_is_candidate(nomination)
                                       else frozenset()),
                    kinds=frozenset({nomination.kind}),
                    first_received_at=received_at,
                    last_received_at=received_at,
                    next_attempt_at=received_at,
                    attempts=0,
                    last_error="",
                    evaluation_pending=False,
                    completed_steps=frozenset(),
                    active_steps=frozenset(),
                    parked=nomination.mint in parked_mints,
                )
                if work.candidate_sources:
                    accepted += 1
                result = NominationResult.NEW
            else:
                policy_was_pending = bool(existing.candidate_sources)
                work = self._merge_nomination(
                    existing, nomination, received_at)
                if work.candidate_sources and not policy_was_pending:
                    accepted += 1
                result = NominationResult.MERGED
            updated[nomination.mint] = work
            results.append(result)
            changed = True
        self._pending_refusals += refused
        if changed:
            totals = None
            if accepted:
                totals = dict(self._totals)
                totals["accepted_total"] += accepted
            items_changed = updated != self._items
            if not items_changed:
                if pending_error is not None:
                    raise pending_error
                return tuple(results)
            try:
                self._persist_replacement(
                    updated, totals,
                    retain_on_pre_replace_failure=items_changed)
            except DurabilityUncertainError:
                raise
            except OSError:
                if not items_changed:
                    self._generations = previous_generations
                raise
        elif pending_error is not None:
            raise pending_error
        return tuple(results)

    def due(self, *, now: float, limit: int) -> list[DiscoveryWork]:
        """Return the oldest currently due work, without consuming it.

        Parked rows (FIX-5) are owed, not offered: they never surface here
        until the admission layer re-admits them."""
        now = self._valid_time(now)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise ValueError("limit must be a nonnegative integer")
        if self._load_error:
            return []
        due = sorted(
            (work for work in self._items.values()
             if work.candidate_sources and not work.parked
             and work.next_attempt_at <= now),
            key=lambda work: (work.next_attempt_at, work.first_received_at, work.mint),
        )
        if not limit:
            return []
        return due[:limit]

    def current_generation(self, work: DiscoveryWork) -> DiscoveryWork | None:
        """Return the current row only while its policy generation is unchanged."""
        return self._current_generation(work)

    def ack(self, work: DiscoveryWork) -> bool:
        """Remove exactly the generation which produced a market observation."""
        if self._load_error:
            return False
        self._flush_dirty()
        if not self._is_current(work):
            return False
        updated = dict(self._items)
        del updated[work.mint]
        totals = dict(self._totals)
        totals["acked_total"] += 1
        if work.candidate_sources:
            totals["resolved_total"] += 1
        self._persist_replacement(updated, totals)
        return True

    def shed(self, work: DiscoveryWork) -> bool:
        """Durably remove one row displaced by admission (1E shedding).

        A shed is never an acknowledgement: a shed candidate is a LOST
        obligation, counted as such — silent shed is the house's named
        disease, and mislabelling it "resolved" would be the quiet form."""
        if self._load_error:
            return False
        self._flush_dirty()
        if not self._is_current(work):
            return False
        updated = dict(self._items)
        del updated[work.mint]
        totals = dict(self._totals)
        totals["shed_total"] += 1
        if work.candidate_sources:
            totals["lost_total"] += 1
        self._persist_replacement(updated, totals)
        return True

    def set_parked(self, work: DiscoveryWork,
                   parked: bool) -> DiscoveryWork | None:
        """Durably flip one current row's FIX-5 park state.

        Only the admission layer calls this: parking applies scheduling
        pressure to a capped durable one-shot, re-admission releases it.
        A stale snapshot (any newer mutation) parks nothing."""
        if type(parked) is not bool:
            raise ValueError("parked must be a boolean")
        if self._load_error:
            return None
        self._flush_dirty()
        if not self._is_current(work):
            return None
        if work.parked == parked:
            return work
        updated_work = replace(work, parked=parked)
        self._items[work.mint] = updated_work
        self._persist_current()
        return updated_work

    def defer(self, work: DiscoveryWork, *, now: float, error: str) -> bool:
        """Keep one current work generation for a bounded later retry."""
        now = self._valid_time(now)
        if type(error) is not str:
            raise ValueError("error must be text")
        if self._load_error:
            return False
        self._flush_dirty()
        if not self._is_current(work):
            return False
        attempts = min(work.attempts + 1, _MAX_ATTEMPTS)
        delay = min(
            self.retry_base_s * (2 ** work.attempts), self.retry_cap_s)
        updated_work = replace(
            work, next_attempt_at=now + delay, attempts=attempts,
            last_error=error[:_MAX_ERROR_LENGTH])
        self._items[work.mint] = updated_work
        self._persist_current()
        return True

    def settle(
            self, works: Iterable[DiscoveryWork], *, now: float,
            acknowledgements: Iterable[str] = (),
            defer_errors: Mapping[str, str] | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Ack/defer current snapshot generations in one durable mutation."""
        now = self._valid_time(now)
        works = tuple(works)
        ack_mints = frozenset(acknowledgements)
        errors = dict(defer_errors or {})
        if not all(type(mint) is str for mint in ack_mints):
            raise ValueError("acknowledgements must contain mint text")
        if not all(type(mint) is str and type(error) is str
                   for mint, error in errors.items()):
            raise ValueError("defer errors must map mint text to error text")
        if ack_mints & errors.keys():
            raise ValueError("work cannot be acknowledged and deferred")
        if self._load_error:
            return (), ()
        self._flush_dirty()

        updated = dict(self._items)
        acknowledged: list[str] = []
        deferred: list[str] = []
        for work in works:
            if type(work) is not DiscoveryWork or updated.get(work.mint) != work:
                continue
            if work.mint in ack_mints:
                del updated[work.mint]
                acknowledged.append(work.mint)
                continue
            error = errors.get(work.mint)
            if error is None:
                continue
            attempts = min(work.attempts + 1, _MAX_ATTEMPTS)
            delay = min(
                self.retry_base_s * (2 ** work.attempts), self.retry_cap_s)
            updated[work.mint] = replace(
                work, next_attempt_at=now + delay, attempts=attempts,
                last_error=error[:_MAX_ERROR_LENGTH])
            deferred.append(work.mint)
        if acknowledged or deferred:
            totals = dict(self._totals)
            totals["acked_total"] += len(acknowledged)
            totals["resolved_total"] += sum(
                bool(work.candidate_sources) for work in works
                if work.mint in acknowledged)
            self._persist_replacement(updated, totals)
        return tuple(acknowledged), tuple(deferred)

    def settle_resolution(
            self, works: Iterable[DiscoveryWork], *, now: float,
            acknowledgements: Iterable[str] = (),
            evaluations: Iterable[str] = (),
            defer_errors: Mapping[str, str] | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[DiscoveryWork, ...]]:
        """Atomically finish resolution or retain changed work for evaluation."""
        now = self._valid_time(now)
        works = tuple(works)
        ack_mints = frozenset(acknowledgements)
        evaluation_mints = frozenset(evaluations)
        errors = dict(defer_errors or {})
        if ack_mints & evaluation_mints or ack_mints & errors.keys() \
                or evaluation_mints & errors.keys():
            raise ValueError("resolution outcomes must be disjoint")
        if self._load_error:
            return (), (), ()
        self._flush_dirty()

        updated = dict(self._items)
        acknowledged: list[str] = []
        deferred: list[str] = []
        evaluating: list[DiscoveryWork] = []
        for work in works:
            if type(work) is not DiscoveryWork or updated.get(work.mint) != work:
                continue
            if work.mint in ack_mints:
                del updated[work.mint]
                acknowledged.append(work.mint)
            elif work.mint in evaluation_mints:
                retained = replace(work, evaluation_pending=True)
                updated[work.mint] = retained
                evaluating.append(retained)
            elif work.mint in errors:
                attempts = min(work.attempts + 1, _MAX_ATTEMPTS)
                delay = min(
                    self.retry_base_s * (2 ** work.attempts),
                    self.retry_cap_s)
                updated[work.mint] = replace(
                    work, next_attempt_at=now + delay, attempts=attempts,
                    last_error=errors[work.mint][:_MAX_ERROR_LENGTH])
                deferred.append(work.mint)
        if acknowledged or deferred or evaluating:
            totals = dict(self._totals)
            totals["acked_total"] += len(acknowledged)
            totals["resolved_total"] += sum(
                bool(work.candidate_sources) for work in works
                if work.mint in acknowledged)
            self._persist_replacement(updated, totals)
        return tuple(acknowledged), tuple(deferred), tuple(evaluating)

    def begin_evaluation_step(
            self, work: DiscoveryWork, step: str) -> DiscoveryWork | None:
        """Durably reserve one effect before it can cross an external boundary."""
        if not _bounded_text(step, _MAX_KIND_LENGTH):
            raise ValueError("step must be bounded text")
        if self._load_error:
            return None
        self._flush_dirty()
        current = self._current_generation(work)
        if current is None or not current.evaluation_pending:
            return None
        if step in current.completed_steps or step in current.active_steps:
            return current
        started = replace(current, active_steps=current.active_steps | {step})
        updated = dict(self._items)
        updated[work.mint] = started
        self._persist_replacement(updated)
        return started

    def abort_evaluation_step(
            self, work: DiscoveryWork, step: str) -> DiscoveryWork | None:
        """Release a journaled step after a definitive no-effect result."""
        if not _bounded_text(step, _MAX_KIND_LENGTH):
            raise ValueError("step must be bounded text")
        if self._load_error:
            return None
        self._flush_dirty()
        if type(work) is not DiscoveryWork:
            return None
        current = self._items.get(work.mint)
        if (current is None or not current.evaluation_pending
                or current._generation < work._generation
                or step in current.completed_steps):
            return None
        if step not in current.active_steps:
            return current
        aborted = replace(
            current, active_steps=current.active_steps - {step})
        self._items[work.mint] = aborted
        self._persist_current()
        return aborted

    def checkpoint(self, work: DiscoveryWork, step: str) -> DiscoveryWork | None:
        """Durably record one completed strategy step for a work generation."""
        if not _bounded_text(step, _MAX_KIND_LENGTH):
            raise ValueError("step must be bounded text")
        if self._load_error:
            return None
        self._flush_dirty()
        if type(work) is not DiscoveryWork:
            return None
        current = self._items.get(work.mint)
        if (current is None or not current.evaluation_pending
                or current._generation < work._generation):
            return None
        if step in current.completed_steps:
            return current
        if (current._generation != work._generation
                and step not in current.active_steps):
            return None
        checkpointed = replace(
            current,
            completed_steps=current.completed_steps | {step},
            active_steps=current.active_steps - {step})
        self._items[work.mint] = checkpointed
        self._persist_current()
        return checkpointed

    def complete_evaluation(self, work: DiscoveryWork) -> bool:
        """Remove an evaluated obligation unless a newer nomination replaced it."""
        if self._load_error:
            return False
        self._flush_dirty()
        current = self._current_generation(work)
        if (current is None or not current.evaluation_pending
                or current.active_steps):
            return False
        updated = dict(self._items)
        del updated[work.mint]
        totals = dict(self._totals)
        totals["acked_total"] += 1
        if current.candidate_sources:
            totals["resolved_total"] += 1
        self._persist_replacement(updated, totals)
        return True

    def defer_evaluation(self, work: DiscoveryWork, *, now: float,
                         error: str) -> bool:
        """Retry an evaluation generation while preserving its checkpoints."""
        now = self._valid_time(now)
        if type(error) is not str:
            raise ValueError("error must be text")
        if self._load_error:
            return False
        self._flush_dirty()
        current = self._current_generation(work)
        if current is None or not current.evaluation_pending:
            return False
        attempts = min(current.attempts + 1, _MAX_ATTEMPTS)
        delay = min(
            self.retry_base_s * (2 ** current.attempts), self.retry_cap_s)
        deferred = replace(
            current, next_attempt_at=now + delay, attempts=attempts,
            last_error=error[:_MAX_ERROR_LENGTH])
        self._items[work.mint] = deferred
        self._persist_current()
        return True

    def expire(self, *, now: float, max_age_s: float) -> list[DiscoveryWork]:
        """Durably remove work whose nomination age has exceeded its TTL."""
        now = self._valid_time(now)
        max_age_s = self._valid_time(max_age_s)
        if self._load_error:
            return []
        self._flush_dirty()
        expired = sorted(
            (work for work in self._items.values()
             if now - work.first_received_at >= max_age_s),
            key=lambda work: (work.first_received_at, work.mint),
        )
        if not expired:
            return []
        updated = dict(self._items)
        for work in expired:
            del updated[work.mint]
        totals = dict(self._totals)
        totals["expired_total"] += len(expired)
        totals["lost_total"] += sum(
            bool(work.candidate_sources) for work in expired)
        self._persist_replacement(updated, totals)
        return expired

    def note_second_resolver(self, *, hit: bool) -> None:
        """Count one second-resolver (GeckoTerminal token->pools) attempt.
        In-memory telemetry only — the durable totals file keeps today's
        exact key set — surfaced under ``health()["second_resolver"]``."""
        self._second_resolver["attempts"] += 1
        self._second_resolver["hits" if hit else "misses"] += 1

    def arm_second_resolver_policy(self) -> None:
        """Rate-aware resolver (2026-09-01): the scanner arms the policy
        counters when the resolver is enabled, so the block carries them
        from zero. Dark, the block keeps today's three keys exactly."""
        for name in _SECOND_RESOLVER_POLICY_KEYS:
            self._second_resolver.setdefault(name, 0)

    def note_second_resolver_policy(self, kind: str) -> None:
        """Count one rate-policy event: ``yielded_backoff`` (an epoch
        with eligible claims skipped whole because the Gecko host is in
        429 backoff or gecko-lists has a failure streak),
        ``yielded_bucket`` (an epoch that wanted more calls than the
        sliding-minute bucket allowed) or ``terminal_404`` (a mint Gecko
        answered 404 for, held out of the resolver for 6h)."""
        if kind not in _SECOND_RESOLVER_POLICY_KEYS:
            raise ValueError(f"unknown second-resolver policy event {kind}")
        self.arm_second_resolver_policy()
        self._second_resolver[kind] += 1

    def health(self, *, now: float) -> dict[str, object]:
        now = self._valid_time(now)
        works = list(self._items.values())
        policy = [work for work in works if work.candidate_sources]
        # parked rows are owed but not offered: dueness and the owner-wake
        # deadline both skip them until admission re-admits (FIX-5)
        offered = [work for work in policy if not work.parked]
        totals = self._totals_with_pending()
        return {
            "items": len(works),
            "pending": len(works),
            "due": sum(work.next_attempt_at <= now for work in offered),
            "evaluation_pending": sum(
                work.evaluation_pending for work in works),
            "retrying": sum(work.attempts > 0 for work in works),
            "parked": sum(work.parked for work in works),
            "oldest_age_s": (max(0.0, now - min(
                work.first_received_at for work in works)) if works else 0.0),
            "next_attempt_at": min(
                (work.next_attempt_at for work in offered), default=None),
            "policy_pending": len(policy),
            "saturated": len(works) >= self.max_items,
            "optional_saturated": (
                len(works) >= self.max_items - self.candidate_reserve),
            **totals,
            "refusal_pending": self._pending_refusals,
            "second_resolver": dict(self._second_resolver),
            "refusal_totals_durable": (
                self._pending_refusals == 0 and not self.mutation_locked),
            "persistence_dirty": self._persistence_dirty,
            "persistence_error": self._persistence_error,
            "load_error": self._load_error,
            "quarantined": self._quarantined,
            "quarantined_at": self._quarantined_at,
            "salvaged_rows": self._salvaged_rows,
            "rows_rejected_at_load": self._rows_rejected_at_load,
            "rejected_rows_file": self._rejected_rows_file,
            "rejected_at": self._rejected_at,
        }

    def _flush_dirty(self, *, flush_telemetry: bool = False) -> None:
        if self._load_error:
            raise DiscoveryWorkLoadError(self._load_error)
        if (not self._persistence_dirty and not self._persistence_error
                and (not flush_telemetry or not self._pending_refusals)):
            return
        previous_totals = self._totals
        pending_refusals = self._pending_refusals
        staged_totals = self._totals_with_pending()
        try:
            self._write_items(self._items, staged_totals)
        except DurabilityUncertainError as error:
            self._totals = staged_totals
            self._pending_refusals -= pending_refusals
            self._record_persistence_error(error, dirty=True)
            raise
        except OSError as error:
            self._totals = previous_totals
            self._record_persistence_error(error, dirty=True)
            raise
        self._totals = staged_totals
        self._pending_refusals -= pending_refusals
        self._clear_persistence_error()

    def _flush_dirty_retaining(self) -> OSError | None:
        """K1: try the pending dirty flush; a failure is RETURNED, not
        raised, so the caller's own rows still join memory (dirty) and
        ride the next rewrite. The caller re-raises it when its batch
        does not get written by itself."""
        try:
            self._flush_dirty()
        except OSError as error:      # DurabilityUncertainError included
            return error
        return None

    def _persist_current(self, *, totals: dict[str, int] | None = None) -> None:
        previous_totals = self._totals
        pending_refusals = self._pending_refusals
        staged_totals = self._totals_with_pending(totals)
        try:
            if totals is None and not pending_refusals:
                self._write_items(self._items)
            else:
                self._write_items(self._items, staged_totals)
        except DurabilityUncertainError as error:
            self._totals = staged_totals
            self._pending_refusals -= pending_refusals
            self._record_persistence_error(error, dirty=True)
            raise
        except OSError as error:
            self._totals = previous_totals
            self._record_persistence_error(error, dirty=True)
            raise
        self._totals = staged_totals
        self._pending_refusals -= pending_refusals
        self._clear_persistence_error()

    def _persist_replacement(
            self, updated: dict[str, DiscoveryWork],
            totals: dict[str, int] | None = None, *,
            retain_on_pre_replace_failure: bool = False) -> None:
        previous_totals = self._totals
        pending_refusals = self._pending_refusals
        staged_totals = self._totals_with_pending(totals)
        self._totals = staged_totals
        try:
            self._write_items(updated)
        except DurabilityUncertainError as error:
            # replace completed, so memory must follow the visible canonical
            # state even though a crash could still lose that directory entry.
            self._items = updated
            self._totals = staged_totals
            self._pending_refusals -= pending_refusals
            self._record_persistence_error(error, dirty=True)
            raise
        except OSError as error:
            if retain_on_pre_replace_failure:
                self._items = updated
                self._totals = staged_totals
                self._pending_refusals -= pending_refusals
                self._record_persistence_error(error, dirty=True)
            else:
                self._totals = previous_totals
                self._record_persistence_error(error, dirty=False)
            raise
        self._items = updated
        self._totals = staged_totals
        self._pending_refusals -= pending_refusals
        self._clear_persistence_error()

    def _totals_with_pending(
            self, totals: Mapping[str, int] | None = None) -> dict[str, int]:
        staged = dict(self._totals if totals is None else totals)
        staged["capacity_refused_total"] += self._pending_refusals
        staged["refused_total"] += self._pending_refusals
        return staged

    def _record_persistence_error(self, error: OSError, *, dirty: bool) -> None:
        self._persistence_dirty = dirty
        self._persistence_error = f"{type(error).__name__}: {error}"

    def _clear_persistence_error(self) -> None:
        self._persistence_dirty = False
        self._persistence_error = ""

    @staticmethod
    def _valid_time(value: object) -> float:
        if not _finite_nonnegative(value):
            raise ValueError("time must be finite and nonnegative")
        return float(value)

    def _receipt_time(self, nomination: DiscoveryNomination) -> float:
        """Read the inbox-owner clock; producer timestamps are evidence only."""
        del nomination
        try:
            value = self._receipt_clock()
        except Exception as error:
            raise ValueError("receipt clock failed") from error
        return self._valid_time(value)

    def _next_work(self, key: str, **values: object) -> DiscoveryWork:
        generation = self._generations.get(key, 0) + 1
        self._generations[key] = generation
        return DiscoveryWork(**values, _generation=generation)  # type: ignore[arg-type]

    def _merge_nomination(
            self, existing: DiscoveryWork, nomination: DiscoveryNomination,
            received_at: float) -> DiscoveryWork:
        candidate = _nomination_is_candidate(nomination)
        first_policy_candidate = candidate and not existing.candidate_sources
        evidence_only_row = not candidate and not existing.candidate_sources
        if first_policy_candidate:
            first_received_at = received_at
            last_received_at = received_at
        elif evidence_only_row:
            first_received_at = min(existing.first_received_at, received_at)
            last_received_at = max(existing.last_received_at, received_at)
        elif candidate:
            first_received_at = min(existing.first_received_at, received_at)
            last_received_at = max(existing.last_received_at, received_at)
        else:
            # Optional evidence cannot alter the authoritative policy TTL.
            first_received_at = existing.first_received_at
            last_received_at = existing.last_received_at
        values = {
            "sources": existing.sources | {nomination.source},
            "candidate_sources": (existing.candidate_sources
                                  | ({nomination.source} if candidate else set())),
            "kinds": existing.kinds | {nomination.kind},
            "first_received_at": first_received_at,
            "last_received_at": last_received_at,
        }
        if not candidate:
            return replace(existing, **values)
        if first_policy_candidate:
            return self._next_work(
                nomination.mint, mint=existing.mint, **values,
                next_attempt_at=received_at,
                attempts=0, last_error="",
                evaluation_pending=False,
                completed_steps=frozenset(), active_steps=frozenset(),
                parked=existing.parked)
        return self._next_work(
            nomination.mint, mint=existing.mint, **values,
            next_attempt_at=min(existing.next_attempt_at, received_at),
            attempts=existing.attempts, last_error=existing.last_error,
            evaluation_pending=existing.evaluation_pending,
            completed_steps=existing.completed_steps,
            active_steps=existing.active_steps,
            parked=existing.parked)

    def _is_current(self, work: object) -> bool:
        return (type(work) is DiscoveryWork
                and self._items.get(work.mint) == work)

    def _current_generation(self, work: object) -> DiscoveryWork | None:
        if type(work) is not DiscoveryWork:
            return None
        current = self._items.get(work.mint)
        if current is None or current._generation != work._generation:
            return None
        return current

    def _load(self) -> None:
        try:
            encoded = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as error:
            self._set_load_error(f"read failed: {type(error).__name__}")
            return
        except UnicodeError:
            self._quarantine("invalid UTF-8", self._lenient_text())
            return
        try:
            raw = json.loads(encoded)
        except (TypeError, ValueError):
            self._quarantine("invalid JSON", encoded)
            return
        if type(raw) is not dict:
            self._quarantine("root must be an object", None)
            return
        if "version" in raw:
            version = raw.get("version")
            if type(version) is not int or version != 2:
                self._set_load_error("unsupported schema version")
                return
            rows = raw.get("items")
            if type(rows) is not dict:
                self._quarantine("v2 items must be an object", None)
                return
            totals = raw.get("totals", {})
            if type(totals) is dict:
                for name in _TOTAL_NAMES:
                    value = totals.get(name, 0)
                    if type(value) is int and value >= 0:
                        self._totals[name] = value
            rejected: dict[str, object] = {}
            for mint, row in rows.items():
                work = self._parse_v2_row(mint, row)
                if work is not None:
                    self._items[mint] = work
                    self._generations[mint] = work._generation
                else:
                    rejected[str(mint)[:64]] = row
            self._set_aside_rejected(rejected)
            return
        rejected = {}
        for mint, row in raw.items():
            work = self._parse_v1_row(mint, row)
            if work is not None:
                self._items[mint] = work
                self._generations[mint] = work._generation
            else:
                rejected[str(mint)[:64]] = row
        self._set_aside_rejected(rejected)

    def _set_aside_rejected(self, rejected: dict[str, object]) -> None:
        """P8 (2026-09-10): rows the validator refused at load are
        counted and written beside the inbox as
        ``<name>.rejected-<utc>.json`` (never re-loaded, never lost); the
        count and the sidecar name ride health() so the pulse can say it
        once. A sidecar that cannot be written still leaves the count."""
        if not rejected:
            return
        self._rows_rejected_at_load = len(rejected)
        self._rejected_at = time.time()
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        target = self.path.with_name(f"{self.path.name}.rejected-{stamp}")
        serial = 0
        while target.exists():
            serial += 1
            target = self.path.with_name(
                f"{self.path.name}.rejected-{stamp}.{serial}")
        try:
            payload = json.dumps(
                {"at": self._rejected_at, "reason": "row-validation",
                 "rows": rejected}, sort_keys=True, default=str)
            target.write_text(payload, encoding="utf-8")
            self._rejected_rows_file = target.name
        except (OSError, TypeError, ValueError):
            self._rejected_rows_file = ""

    def _lenient_text(self) -> str | None:
        try:
            return self.path.read_bytes().decode("utf-8", "replace")
        except OSError:
            return None

    def _quarantine(self, message: str, encoded: str | None) -> None:
        """K3 (2026-09-10): CORRUPTION is moved aside as
        <name>.corrupt-<utc stamp>, every complete row still parseable in
        the torn text is salvaged, and the store starts WRITABLE — the
        durable inbox must not stay dead until a human edits JSON (a
        torn write used to mutation-lock it forever: every nomination
        refused, pending 0, nothing said). The move is what makes this
        safe: nothing is overwritten, the operator can still diff the
        quarantined file. A read fault or a NEWER schema is not
        corruption and keeps the lock (that is a human decision); a
        move that fails keeps it too."""
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        serial = 0
        while target.exists():
            serial += 1
            target = self.path.with_name(
                f"{self.path.name}.corrupt-{stamp}.{serial}")
        try:
            os.replace(self.path, target)
        except OSError as error:
            self._set_load_error(
                f"{message}; quarantine failed: {type(error).__name__}")
            return
        self._totals["load_error_total"] += 1
        for mint, row in self._salvage_rows(encoded or "").items():
            work = self._parse_v2_row(mint, row)
            if work is not None:
                self._items[mint] = work
                self._generations[mint] = work._generation
        self._quarantined = target.name
        self._quarantined_at = time.time()
        self._salvaged_rows = len(self._items)
        try:
            self._persist_current()   # the rebuilt file exists first
        except OSError:
            pass      # dirty + persistence_error: the next mutation retries

    @staticmethod
    def _salvage_rows(encoded: str) -> dict[str, object]:
        """Every complete ``"mint": {...}`` pair inside ``"items"`` of a
        torn v2 payload, parsed one value at a time; stops at the first
        pair the tear cut through. Best effort, never raises."""
        decoder = json.JSONDecoder()
        start = encoded.find('"items"')
        if start < 0:
            return {}
        pos = encoded.find("{", start + len('"items"'))
        if pos < 0:
            return {}
        pos += 1
        rows: dict[str, object] = {}
        length = len(encoded)
        while True:
            while pos < length and encoded[pos] in " \t\r\n,":
                pos += 1
            if pos >= length or encoded[pos] != '"':
                break
            try:
                key, pos = decoder.raw_decode(encoded, pos)
            except ValueError:
                break
            while pos < length and encoded[pos] in " \t\r\n":
                pos += 1
            if pos >= length or encoded[pos] != ":":
                break
            pos += 1
            while pos < length and encoded[pos] in " \t\r\n":
                pos += 1
            try:
                value, pos = decoder.raw_decode(encoded, pos)
            except ValueError:
                break
            if type(key) is str:
                rows[key] = value
        return rows

    def _set_load_error(self, message: str) -> None:
        self._load_error = message[:_MAX_ERROR_LENGTH]
        self._totals["load_error_total"] = max(
            1, self._totals["load_error_total"])

    def _parse_v1_row(self, mint: object, row: object) -> DiscoveryWork | None:
        if type(mint) is not str or type(row) is not dict:
            return None
        sources = self._parse_labels(row.get("sources"), _MAX_SOURCE_LENGTH)
        claimed_at = row.get("claimed_at")
        if not is_solana_mint(mint) or not sources or not _finite_nonnegative(claimed_at):
            return None
        claimed_at = float(claimed_at)
        return self._next_work(
            mint,
            mint=mint,
            sources=sources,
            candidate_sources=_candidate_sources(sources),
            kinds=frozenset({"legacy"}),
            first_received_at=claimed_at,
            last_received_at=claimed_at,
            next_attempt_at=claimed_at,
            attempts=0,
            last_error="",
            evaluation_pending=False,
            completed_steps=frozenset(),
            active_steps=frozenset(),
            # a v1 source-cap park (FIX-5 ``deferred``) migrates losslessly
            parked=bool(row.get("deferred")),
        )

    def _parse_v2_row(self, mint: object, row: object) -> DiscoveryWork | None:
        if type(mint) is not str or type(row) is not dict or not is_solana_mint(mint):
            return None
        sources = self._parse_labels(row.get("sources"), _MAX_SOURCE_LENGTH)
        candidate_raw = row.get("candidate_sources")
        kinds = self._parse_labels(row.get("kinds"), _MAX_KIND_LENGTH)
        first = row.get("first_received_at")
        last = row.get("last_received_at")
        next_attempt = row.get("next_attempt_at")
        attempts = row.get("attempts")
        error = row.get("last_error")
        evaluation_pending = row.get("evaluation_pending", False)
        parked = row.get("parked", False)
        completed_steps = self._parse_labels(
            row.get("completed_steps", []), _MAX_KIND_LENGTH)
        active_steps = self._parse_labels(
            row.get("active_steps", []), _MAX_KIND_LENGTH)
        generation = row.get("generation")
        if (not sources or not kinds or not _finite_nonnegative(first)
                or not _finite_nonnegative(last)
                or not _finite_nonnegative(next_attempt)
                or type(attempts) is not int
                or not 0 <= attempts <= _MAX_ATTEMPTS
                or type(error) is not str or len(error) > _MAX_ERROR_LENGTH):
            return None
        parsed_candidates = (sources if candidate_raw is None else
                             self._parse_labels(candidate_raw, _MAX_SOURCE_LENGTH))
        if (parsed_candidates is None or not parsed_candidates <= sources
                or type(evaluation_pending) is not bool
                or type(parked) is not bool
                or completed_steps is None
                or active_steps is None
                or completed_steps & active_steps
                or ((completed_steps or active_steps) and not evaluation_pending)
                or (generation is not None and (
                    type(generation) is not int
                    or not 1 <= generation <= (2 ** 63 - 1)))):
            return None
        candidate_sources = _candidate_sources(parsed_candidates)
        first = float(first)
        last = float(last)
        next_attempt = float(next_attempt)
        if first > last:
            return None
        values = {
            "mint": mint,
            "sources": sources,
            "candidate_sources": candidate_sources,
            "kinds": kinds,
            "first_received_at": first,
            "last_received_at": last,
            "next_attempt_at": next_attempt,
            "attempts": attempts,
            "last_error": error,
            "evaluation_pending": evaluation_pending,
            "completed_steps": completed_steps,
            "active_steps": active_steps,
            "parked": parked,
        }
        if generation is None:
            return self._next_work(mint, **values)
        self._generations[mint] = generation
        return DiscoveryWork(**values, _generation=generation)

    @staticmethod
    def _parse_labels(value: object, maximum: int) -> frozenset[str] | None:
        if type(value) is not list:
            return None
        if not all(_bounded_text(label, maximum) for label in value):
            return None
        labels = frozenset(value)
        if len(labels) != len(value):
            return None
        return labels

    def _payload(
            self, items: Mapping[str, DiscoveryWork],
            totals: Mapping[str, int] | None = None) -> bytes:
        totals = self._totals if totals is None else totals
        return (json.dumps({
            "version": 2,
            "totals": {name: totals[name] for name in _TOTAL_NAMES},
            "items": {
                mint: {
                    "sources": sorted(work.sources),
                    "candidate_sources": sorted(work.candidate_sources),
                    "kinds": sorted(work.kinds),
                    "first_received_at": work.first_received_at,
                    "last_received_at": work.last_received_at,
                    "next_attempt_at": work.next_attempt_at,
                    "attempts": work.attempts,
                    "last_error": work.last_error,
                    "evaluation_pending": work.evaluation_pending,
                    "completed_steps": sorted(work.completed_steps),
                    "active_steps": sorted(work.active_steps),
                    "parked": work.parked,
                    "generation": work._generation,
                }
                for mint, work in sorted(items.items())
            },
        }, separators=(",", ":"), sort_keys=True, allow_nan=False) + "\n").encode("utf-8")

    def _write_items(
            self, items: Mapping[str, DiscoveryWork],
            totals: Mapping[str, int] | None = None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = self._payload(items, totals)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.path)
            try:
                directory = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError as error:
                raise DurabilityUncertainError(
                    f"replaced {self.path} but could not sync its directory: {error}"
                ) from error
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


__all__ = [
    "DiscoveryNomination",
    "DiscoveryWork",
    "DiscoveryWorkLoadError",
    "DiscoveryWorkStore",
    "DurabilityUncertainError",
    "NominationResult",
    "is_policy_nomination",
    "is_solana_mint",
]


class DiscoverySpill:
    """P5 (2026-09-10): the durable hand-off for producers that hold no
    replayable copy of their nominations (the pump gap reconciler used a
    ``deque(maxlen=200)`` drained ≥5 s later: a crash lost them, a flood
    displaced them, and the gap was already marked terminal).

    Append-only JSONL, fsynced per row, bounded by ``max_rows``: a
    refused append returns False so the producer can own the loss (its
    own audit row) instead of a silent drop. ``drain`` hands the oldest
    rows to the scanner's event drain; ``ack`` removes exactly the rows
    the last drain handed over, and only the scanner calls it — after
    the inbox batch is durable — so a crash between the two replays them
    (the inbox merges duplicates by mint). Rows appended between drain
    and ack are kept."""

    def __init__(self, path: str, max_rows: int = 5000):
        self.path = str(path)
        self.max_rows = max(1, int(max_rows))
        self.appended_total = 0
        self.refused_total = 0
        self.failed_total = 0
        self.drained_total = 0
        self.acked_total = 0
        self._taken = 0
        self._rows = self._count_rows()

    def _count_rows(self) -> int:
        try:
            with open(self.path, "rb") as fh:
                return sum(1 for line in fh if line.strip())
        except OSError:
            return 0

    def append(self, mint: str, src: str, at: float | None = None) -> bool:
        if not isinstance(mint, str) or not mint or not isinstance(src, str):
            return False
        if self._rows >= self.max_rows:
            self.refused_total += 1
            return False
        row = json.dumps({"mint": mint, "src": src[:_MAX_SOURCE_LENGTH],
                          "at": time.time() if at is None else float(at)},
                         separators=(",", ":"))
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.path, "ab") as fh:
                fh.write(row.encode("utf-8") + b"\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            self.failed_total += 1
            return False
        self._rows += 1
        self.appended_total += 1
        return True

    def _lines(self) -> list[bytes]:
        try:
            with open(self.path, "rb") as fh:
                return fh.readlines()
        except FileNotFoundError:
            if not self._rows and not self._taken:
                return []              # a never-created, empty spill
            raise

    def drain(self, limit: int = 200) -> list[tuple[str, str]]:
        """The oldest ``limit`` rows (mint, src); remembered for ack()."""
        try:
            lines = self._lines()
        except OSError:
            self.failed_total += 1
            raise                       # keep the previous pending ACK
        out: list[tuple[str, str]] = []
        taken = 0
        for line in lines:
            if len(out) >= limit:
                break
            taken += 1
            try:
                row = json.loads(line)
            except ValueError:
                continue                       # torn tail: skipped, acked
            if (isinstance(row, dict) and isinstance(row.get("mint"), str)
                    and isinstance(row.get("src"), str)):
                out.append((row["mint"], row["src"]))
        self._taken = taken
        self.drained_total += len(out)
        return out

    def ack(self) -> bool:
        """Drop the rows the last drain handed over (atomic rewrite)."""
        taken = self._taken
        if taken <= 0:
            return True
        tmp = self.path + ".tmp"
        try:
            # A failed read is not an empty spill: never overwrite it.
            lines = self._lines()
            rest = lines[taken:]
            with open(tmp, "wb") as fh:
                fh.writelines(rest)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except OSError:
            self.failed_total += 1
            return False
        self._taken = 0
        self._rows = sum(1 for line in rest if line.strip())
        self.acked_total += taken
        return True

    def health(self) -> dict[str, int]:
        return {"rows": self._rows, "max_rows": self.max_rows,
                "appended_total": self.appended_total,
                "refused_total": self.refused_total,
                "failed_total": self.failed_total,
                "drained_total": self.drained_total,
                "acked_total": self.acked_total}
