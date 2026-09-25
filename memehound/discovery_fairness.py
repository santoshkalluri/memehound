"""Category 1E: deterministic multi-lane discovery fairness.

The radar's work inbox serves several intents at once — held/wallet
truth, fresh birth events, curated social calls, durable retries,
re-examinations and background list rows — through one pair-resolution
batch and ten enrichment seats. Unpartitioned, a flood from any one list
source starves the rest: the coin an operator actually holds, or a
week-old retry obligation, waits behind two thousand trending rows.

This module is the selector that sits ABOVE the existing durable inbox
(`scanner._discovery_claims`) and decides WHO is served next. It never
decides what happens to them: every market/safety gate downstream judges
exactly as before, provider budgets and call ceilings are untouched, and
a lane is an intent — never authority. Classification derives from the
normalized source kind plus ACTUAL Memehound state (a mint is
held-or-wallet because the Trader holds it, not because a source says
"held"), so a source name can never buy priority.

Scheduling is deficit-weighted round-robin with age promotion: every
nonempty lane is served within a deterministic bound, an old row climbs
one lane per crossed threshold (never into held authority), duplicate
nominations of one mint consume one slot, and rows not yet due
(`next_attempt_at`) are untouchable — promotion cannot bypass backoff.
Durable one-shot obligations are never evicted; reconstructible list
rows may shed, and every shed is logged — silent shed is the house's
named disease. Selector state is in-memory only; restarts stay fair
through persisted row timestamps, not a second fragile state file.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class DiscoveryLane(Enum):
    HELD_OR_WALLET = "held-or-wallet"
    FRESH_EVENT = "fresh-event"
    SOCIAL_CURATED = "social-curated"
    RETRY = "retry"
    REEXAMINE = "reexamine"
    BACKGROUND = "background"


# service order for deterministic tie-breaks: held first, background last
LANE_ORDER = (
    DiscoveryLane.HELD_OR_WALLET,
    DiscoveryLane.FRESH_EVENT,
    DiscoveryLane.SOCIAL_CURATED,
    DiscoveryLane.RETRY,
    DiscoveryLane.REEXAMINE,
    DiscoveryLane.BACKGROUND,
)

DEFAULT_WEIGHTS = {
    DiscoveryLane.HELD_OR_WALLET: 4,
    DiscoveryLane.FRESH_EVENT: 4,
    DiscoveryLane.SOCIAL_CURATED: 3,
    DiscoveryLane.RETRY: 3,
    DiscoveryLane.REEXAMINE: 1,
    DiscoveryLane.BACKGROUND: 1,
}

DEFAULT_RETRY_AFTER_S = 90.0

# --------------------------------------------------- source kind normalization
#
# Kinds, not providers: `event` (one-shot birth/transaction sightings),
# `social` (curated human calls), `held-intent` (a provider CLAIMS the
# mint is held — honored only against actual Trader state), `ranked-list`
# (reproducible list rows: the source re-emits them on its next poll).
# Unknown names get `ranked-list` treatment for LANE purposes (no
# priority by naming yourself well) but are NOT sheddable — an
# unclassified obligation fails safe as durable.

_EVENT_EXACT = frozenset({"launch-recheck", "manual", "fomo:transaction"})
_EVENT_PREFIXES = ("birth:", "pumpportal-backfill:")
_SOCIAL_EXACT = frozenset({"x-wave", "x-first", "ag-alert", "fomo:social"})
_SOCIAL_PREFIXES = ("v2:", "tap:x-", "tap:ag-", "tap:gmgn")
_HELD_INTENT_EXACT = frozenset({"fomo:held"})
_LIST_EXACT = frozenset({"profile", "boost", "gecko-new", "gecko-trend",
                         "dex-pairs", "fomo:trending", "fomo:ranked-list"})
_LIST_PREFIXES = ("gmgn", "gecko-", "fomo:trending", "fomo:ranked",
                  "tap:fomo")      # part 6b: Fomo list taps re-emit
# v2 book re-promotions re-enter on every poll while hot: reconstructible
_RECONSTRUCTIBLE_PREFIXES = _LIST_PREFIXES + ("v2:",)


def source_kind(source: str) -> str:
    """`event` | `social` | `held-intent` | `ranked-list` | `unknown`."""
    source = str(source or "")
    if source in _EVENT_EXACT or source.startswith(_EVENT_PREFIXES):
        return "event"
    if source in _SOCIAL_EXACT or source.startswith(_SOCIAL_PREFIXES):
        return "social"
    if source in _HELD_INTENT_EXACT:
        return "held-intent"
    if source in _LIST_EXACT or source.startswith(_LIST_PREFIXES):
        return "ranked-list"
    return "unknown"


def is_reconstructible_source(source: str) -> bool:
    """Can the source reproduce this nomination on its next poll?
    Ranked-list rows: yes. One-shot wallet/social/launch/manual work: no.
    Unknown names: no — an unclassified obligation is never sheddable."""
    source = str(source or "")
    return (source in _LIST_EXACT
            or source.startswith(_RECONSTRUCTIBLE_PREFIXES))


def is_reconstructible(sources) -> bool:
    """A row is sheddable only when EVERY nominating source can reproduce
    it. One durable nomination makes the whole row durable; a row with no
    provenance at all fails safe as durable."""
    sources = set(sources or ())
    if not sources:
        return False
    return all(is_reconstructible_source(source) for source in sources)


def classify_lane(sources, *, held: bool = False, reexamine: bool = False,
                  claim_age_s: float | None = None,
                  retry_after_s: float = DEFAULT_RETRY_AFTER_S
                  ) -> DiscoveryLane:
    """Lane = intent, decided by state first and normalized kind second.

    - actual Trader state wins everything: a held mint is held-or-wallet
      whoever nominated it, and `fomo:held` WITHOUT that state is just a
      list row;
    - a re-examination marker earns the reexamine lane;
    - a durable claim older than ``retry_after_s`` already had its chance
      and was not acknowledged: it is a retry obligation now;
    - otherwise the strongest kind across the nominating sources decides:
      event > social > list/unknown (background).
    """
    if held:
        return DiscoveryLane.HELD_OR_WALLET
    if reexamine:
        return DiscoveryLane.REEXAMINE
    if claim_age_s is not None and claim_age_s > max(0.0,
                                                     float(retry_after_s)):
        return DiscoveryLane.RETRY
    kinds = {source_kind(source) for source in sources or ()}
    if "event" in kinds:
        return DiscoveryLane.FRESH_EVENT
    if "social" in kinds:
        return DiscoveryLane.SOCIAL_CURATED
    return DiscoveryLane.BACKGROUND


@dataclass(frozen=True)
class DiscoveryWorkRow:
    """One schedulable unit of discovery work — immutable by design: the
    selector may reorder rows, never rewrite them. ``lane`` is the
    ORIGIN intent; selection returns copies with ``served_lane`` filled
    (audit FIX-6: scheduling under a promoted lane while recording under
    the origin bent seat/service telemetry — both are now carried)."""
    mint: str
    lane: DiscoveryLane
    first_received_at: float
    reconstructible: bool = True
    next_attempt_at: float = 0.0    # 0 = due now; promotion never bypasses it
    order_key: tuple = ()           # optional within-lane priority (radar
                                    # rank); () = oldest-first
    served_lane: DiscoveryLane | None = None   # set on SELECTED copies


@dataclass(frozen=True)
class EnrichmentReceipt:
    """Audit-only provenance handed to the enricher with a selected token:
    which lane spent the seat (the SERVED lane), when, in which budget
    epoch, and the origin intent lane (FIX-6 dual attribution). The
    enricher never learns source weights and never guesses priority."""
    lane: str
    selected_at: float
    budget_epoch: int
    origin_lane: str = ""


class FairnessLedger:
    """Per-lane service counters and delay reservoirs — the observable
    difference between queue admission, selection and final gate
    rejection. Counters are cumulative for the process; delays are
    bounded reservoirs (newest 200 per lane) for p50/p95 reporting."""

    KEYS = ("selected", "deferred", "refused", "shed", "acknowledged",
            "promoted_in", "promoted_out")

    def __init__(self):
        from collections import deque
        self.counters = {lane: dict.fromkeys(self.KEYS, 0)
                         for lane in LANE_ORDER}
        self._delays: dict[DiscoveryLane, object] = {
            lane: deque(maxlen=200) for lane in LANE_ORDER}

    def count(self, lane: DiscoveryLane, key: str, n: int = 1) -> None:
        if lane in self.counters and key in self.counters[lane]:
            self.counters[lane][key] += max(0, int(n))

    def note_delay(self, lane: DiscoveryLane, seconds: float) -> None:
        if lane in self._delays:
            self._delays[lane].append(max(0.0, float(seconds)))

    @staticmethod
    def _percentile(values, fraction: float):
        if not values:
            return None
        ordered = sorted(values)
        index = min(len(ordered) - 1,
                    max(0, int(round(fraction * (len(ordered) - 1)))))
        return round(ordered[index], 1)

    def delay_percentiles(self, lane: DiscoveryLane):
        values = list(self._delays.get(lane) or ())
        return (self._percentile(values, 0.50),
                self._percentile(values, 0.95))


# ------------------------------------------------------------- the selector

# age promotion climbs this ladder one lane per crossed threshold and
# stops at fresh-event: promotion can rescue the starving, never mint
# held/wallet authority
PROMOTION_LADDER = (
    DiscoveryLane.BACKGROUND,
    DiscoveryLane.REEXAMINE,
    DiscoveryLane.RETRY,
    DiscoveryLane.SOCIAL_CURATED,
    DiscoveryLane.FRESH_EVENT,
)

DEFAULT_PROMOTE_AFTER_S = {
    DiscoveryLane.BACKGROUND: 600.0,
    DiscoveryLane.REEXAMINE: 480.0,
    DiscoveryLane.RETRY: 360.0,
    DiscoveryLane.SOCIAL_CURATED: 300.0,
}


class FairDiscoverySelector:
    """Deterministic smooth weighted round-robin over the six lanes.

    Each pick, every ACTIVE lane (due rows, positive weight) accrues its
    weight as credit; the richest lane is served (ties break toward the
    stronger lane in LANE_ORDER) and pays the active total back. The
    result is proportional interleave with a hard bound: a lane of weight
    ``w`` among active total ``W`` is served within ``ceil(W / w) + 1``
    picks (validator W1: the measured worst gap for the weight-4 lanes
    in a full six-lane rotation is 5, not ceil(16/4)=4) — no nonempty
    lane can starve. Credits live in memory only and reset
    for lanes with nothing due, so a restart with identical persisted
    rows selects identically (fairness carries through row age, not a
    second fragile state file).

    Within a lane rows serve oldest ``first_received_at`` first with the
    mint as the deterministic tie-break; a caller may instead supply
    ``order_key`` per row (the enrichment path passes radar rank for
    background rows — ordinary radar facts, not source privilege).
    Duplicate nominations of one mint collapse to the strongest lane and
    consume ONE slot. Rows whose ``next_attempt_at`` is in the future are
    untouchable: age promotion never bypasses backoff or pacing.
    """

    def __init__(self, weights=None, promote_after_s=None):
        self.weights = dict(DEFAULT_WEIGHTS)
        for lane, weight in (weights or {}).items():
            lane = lane if isinstance(lane, DiscoveryLane) \
                else DiscoveryLane(str(lane))
            self.weights[lane] = max(0, int(weight))
        self.promote_after_s = dict(DEFAULT_PROMOTE_AFTER_S)
        if promote_after_s is not None:
            self.promote_after_s = {}
            for lane, threshold in promote_after_s.items():
                lane = lane if isinstance(lane, DiscoveryLane) \
                    else DiscoveryLane(str(lane))
                self.promote_after_s[lane] = float(threshold or 0.0)
        self._credit: dict[DiscoveryLane, float] = \
            dict.fromkeys(LANE_ORDER, 0.0)

    def promoted_lane(self, lane: DiscoveryLane,
                      age_s: float) -> DiscoveryLane:
        """One lane upward per crossed threshold, ladder-capped below
        held authority. A missing/zero threshold stops the ladder."""
        if lane not in PROMOTION_LADDER:
            return lane
        index = PROMOTION_LADDER.index(lane)
        remaining = max(0.0, float(age_s))
        while index < len(PROMOTION_LADDER) - 1:
            threshold = float(
                self.promote_after_s.get(PROMOTION_LADDER[index]) or 0.0)
            if threshold <= 0 or remaining < threshold:
                break
            remaining -= threshold
            index += 1
        return PROMOTION_LADDER[index]

    def service_bound_picks(self, lane: DiscoveryLane,
                            active=None) -> int:
        """Deterministic worst-case picks before ``lane`` is served among
        ``active`` lanes (default: all): ``ceil(W / w) + 1`` — the
        MEASURED smooth-WRR bound (validator W1: a weight-4 lane's worst
        gap in the full six-lane rotation is 5, one past ceil(16/4);
        weight-3 and weight-1 lanes sit exactly at ceil(W/w), which the
        +1 still covers)."""
        import math
        lanes = list(active) if active is not None else list(LANE_ORDER)
        weight = max(1, int(self.weights.get(lane, 1)))
        total = sum(max(0, int(self.weights.get(l, 0))) for l in lanes)
        return max(1, math.ceil(total / weight) + 1)

    def service_bound_s(self, lane: DiscoveryLane, scan_interval_s: float,
                        slack_scans: int = 10) -> float:
        """Deterministic ALERTING bound (telemetry, never a gate): the
        time for age promotion to lift a row as high as its thresholds
        allow, plus ``slack_scans`` service rounds at the reached lane's
        worst-case pick interval (the measured ``ceil(W/w)+1`` bound,
        validator W1). A nonempty lane whose oldest wait exceeds this is
        starving and the pulse says so."""
        reached = lane
        promote = 0.0
        if lane in PROMOTION_LADDER:
            index = PROMOTION_LADDER.index(lane)
            while index < len(PROMOTION_LADDER) - 1:
                threshold = float(
                    self.promote_after_s.get(PROMOTION_LADDER[index])
                    or 0.0)
                if threshold <= 0:
                    break
                promote += threshold
                index += 1
            reached = PROMOTION_LADDER[index]
        return promote + (self.service_bound_picks(reached)
                          * max(1.0, float(scan_interval_s))
                          * max(1, int(slack_scans)))

    def select(self, rows, budget: int, now: float
               ) -> tuple[DiscoveryWorkRow, ...]:
        budget = max(0, int(budget))
        if budget == 0:
            return ()
        now = float(now)
        # due rows only; duplicate mints collapse to the strongest
        # effective (promotion-adjusted) lane, oldest sighting on ties
        best: dict[str, tuple[int, tuple, DiscoveryWorkRow]] = {}
        for row in rows or ():
            if row.next_attempt_at > now:
                continue
            lane = self.promoted_lane(
                row.lane, now - float(row.first_received_at))
            within = (tuple(row.order_key) if row.order_key
                      else (float(row.first_received_at),))
            lane_index = LANE_ORDER.index(lane)
            best_entry = best.get(row.mint)
            if best_entry is None or (lane_index, within) < \
                    (best_entry[0], best_entry[1]):
                best[row.mint] = (lane_index, within, row)
        queues: dict[DiscoveryLane, list] = {lane: [] for lane in LANE_ORDER}
        for lane_index, within, row in best.values():
            queues[LANE_ORDER[lane_index]].append((within, str(row.mint),
                                                   row))
        for lane in LANE_ORDER:
            if queues[lane]:
                queues[lane].sort()
                queues[lane].reverse()      # pop() serves the oldest
            else:
                self._credit[lane] = 0.0    # no banked burst from empties
        chosen: list[DiscoveryWorkRow] = []
        from dataclasses import replace as _replace
        while len(chosen) < budget:
            active = [lane for lane in LANE_ORDER
                      if queues[lane] and self.weights.get(lane, 0) > 0]
            if not active:
                break
            total = sum(self.weights[lane] for lane in active)
            for lane in active:
                self._credit[lane] += self.weights[lane]
            pick = max(active,
                       key=lambda lane: (self._credit[lane],
                                         -LANE_ORDER.index(lane)))
            self._credit[pick] -= total
            # FIX-6: the returned copy names the lane that actually
            # served it; the original row (and its origin lane) is
            # untouched
            chosen.append(_replace(queues[pick].pop()[2],
                                   served_lane=pick))
            if not queues[pick]:
                self._credit[pick] = 0.0
        return tuple(chosen)
