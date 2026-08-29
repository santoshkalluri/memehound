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
_SOCIAL_PREFIXES = ("v2:",)
_HELD_INTENT_EXACT = frozenset({"fomo:held"})
_LIST_EXACT = frozenset({"profile", "boost", "gecko-new", "gecko-trend",
                         "dex-pairs", "fomo:trending", "fomo:ranked-list"})
_LIST_PREFIXES = ("gmgn", "gecko-", "fomo:trending", "fomo:ranked")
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
    selector may reorder rows, never rewrite them."""
    mint: str
    lane: DiscoveryLane
    first_received_at: float
    reconstructible: bool = True
    next_attempt_at: float = 0.0    # 0 = due now; promotion never bypasses it
    order_key: tuple = ()           # optional within-lane priority (radar
                                    # rank); () = oldest-first


@dataclass(frozen=True)
class EnrichmentReceipt:
    """Audit-only provenance handed to the enricher with a selected token:
    which lane spent the seat, when, and in which budget epoch. The
    enricher never learns source weights and never guesses priority."""
    lane: str
    selected_at: float
    budget_epoch: int
