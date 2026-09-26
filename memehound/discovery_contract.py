"""Typed discovery truth contracts: observations, merges, source results.

Category 1C consolidation. Every market freshness, pair authority and source
liveness claim in discovery must derive from validated evidence:

- ``MarketObservation`` classifies one provider row: which fields are
  canonical market claims, which are supporting metadata, and whether the row
  carries a usable market anchor at all. Rank-only zeros, bool-as-number
  garbage, non-finite values and malformed pair identities are stripped here,
  before any merge can see them.
- ``MarketAuthority`` is the ceiling a SOURCE has earned. Dex/Gecko pair
  sources are canonical pair authorities; GMGN is market evidence that may
  refresh fields under guard but never pair trust; every unknown provider
  (Fomo included) defaults to evidence-only and cannot touch canonical
  market fields (Fomo compatibility contract).
- ``SourceResult``/``SourceOutcome`` type one provider call: exit status or
  HTTP 200 alone is never success — only output parsed into the expected
  shape is (the exit-0-garbage lesson).
- ``MergeResult`` is the single merge authority's receipt: only
  ``market_applied`` with a non-null ``observed_at`` may advance market
  freshness, price history or claim acknowledgement.
- ``FieldProvenance``/``merge_provenance`` (category 2B, additive): the
  per-field provenance carrier and the pure value rules the merge
  authority will call in a later phase — stale never replaces fresh,
  zero/unknown never become values, secondaries never move the canonical
  pair, generations never rewind, fresh disagreements are retained
  BOUNDED. No production caller yet (pinned by tripwire).

This module holds types and validation only — no scanner, provider, network
or trading dependencies.
"""
from __future__ import annotations

import json
import math
import os
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum
from types import MappingProxyType
from typing import Generic, TypeVar

T = TypeVar("T")

# Canonical pair-market claims. Anything outside this set is supporting
# metadata (rank, social, security, provenance) and can never refresh
# price/liquidity/volume age. scanner.py imports this as its authority split.
PAIR_MARKET_FIELDS = frozenset({
    "price_usd", "liquidity_usd", "fdv", "market_cap_usd",
    "vol_m5", "vol_h1", "vol_h24",
    "buys_m5", "sells_m5", "buys_h1", "sells_h1",
    "chg_m5", "chg_m30", "chg_h1", "chg_h24",
    "pair_created_ms", "pair_address", "dex",
})
# The subset whose finite positive value makes a row a CURRENT market
# observation (bool/NaN-proofed): valuations and volumes — actual market
# readings. Identity fields are deliberately NOT here (audit FIX-2): a
# bare {dex, pair_address} row used to count as an anchor and stamped
# freshness onto a RETAINED OLD PRICE — exactly the "metadata cannot
# make an old price look fresh" violation 1C exists to prevent.
_ANCHOR_FIELDS = ("price_usd", "liquidity_usd", "fdv", "market_cap_usd",
                  "vol_m5", "vol_h1", "vol_h24")
_IDENTITY_FIELDS = ("pair_address", "dex")
# Internal Token bookkeeping a provider row may NEVER name: identity,
# freshness stamps and lifecycle anchors. The merge authority's guarantees
# cannot rest on adapters merely happening not to emit these keys — the
# fresh-context disprove pass showed a row carrying "seen_at" would
# otherwise ride the supporting merge straight past every guard. Keys with
# a leading underscore are private bookkeeping and quarantined wholesale.
_RESERVED_TOKEN_FIELDS = frozenset({
    "mint", "sources", "seen_at", "first_seen", "graduated_at",
    "first_seen_price",
})
# Supporting-field whitelist (1C validator WARN-2). The reserved set above
# quarantines identity/freshness, but every OTHER Token attribute was still
# reachable through the supporting merge — an evidence-only row could hand
# itself roundtrip_pct, renounced authorities, top10_pct, a score and a
# verdict. Vetting fields are EARNED by enrichment, never delivered by a
# feed, so the supporting bucket is now allowlisted: the universal metadata
# keys below, plus keys namespaced to the observing source's own root
# ("gmgn-hot-1h" may carry gmgn_*, "fomo:trending" may carry fomo_*).
# Everything else is dropped at the contract boundary and counted.
_SUPPORTING_COMMON = frozenset({
    "symbol", "name", "socials", "websites", "boosts",
})
# Public name for the merge authority (scout INVENTORY C hotspot 4): the
# shared supporting slots are FILL-ONLY for evidence-only sources — an
# unknown provider may complete a bare token's identity but never displace
# what a stronger source already delivered. The rule itself lives at the
# merge site (scanner.apply_market_observation); this export is the one
# field list both sides share so they cannot drift apart.
SUPPORTING_COMMON_FIELDS = _SUPPORTING_COMMON
_SUPPORTING_DROPS: dict[str, int] = {}
_SUPPORTING_DROPS_MAX_ROOTS = 64
_DROPPED_FIELDS_MAX = 8


def supporting_drop_counts() -> dict[str, int]:
    """source root -> supporting keys dropped by the whitelist (in-process
    diagnostics counter, same lifetime as SOURCE_LEDGER)."""
    return dict(_SUPPORTING_DROPS)


def _note_supporting_drops(root: str, count: int) -> None:
    if count <= 0:
        return
    key = root or "?"
    if key not in _SUPPORTING_DROPS \
            and len(_SUPPORTING_DROPS) >= _SUPPORTING_DROPS_MAX_ROOTS:
        key = "?"
    _SUPPORTING_DROPS[key] = _SUPPORTING_DROPS.get(key, 0) + count


class MarketAuthority(Enum):
    """How far one observation's market claims are allowed to reach."""

    CANONICAL_PAIR = "canonical-pair"    # may set pair identity and trust
    MARKET_EVIDENCE = "market-evidence"  # market fields under guard, no trust
    EVIDENCE_ONLY = "evidence-only"      # metadata/provenance only


class SourceOutcome(Enum):
    """The parsed truth of one provider call."""

    SUCCESS = "success"      # parsed into the expected success shape
    EMPTY = "empty"          # valid response, genuinely nothing to report
    INVALID = "invalid"      # completed but malformed/error envelope
    TRANSIENT = "transient"  # timeout/429/5xx/transport: provider never decided
    REJECTED = "rejected"    # refused before the request (budget, backoff)


# Sources whose pair rows are canonical: they alone may establish pair trust.
_CANONICAL_SOURCE_ROOTS = frozenset({"dex", "gecko", "manual"})
# Sources granted market-evidence authority: fields may refresh under guard,
# pair identity is never trusted from them.
_MARKET_EVIDENCE_SOURCE_ROOTS = frozenset({"gmgn"})


def source_root(source: str) -> str:
    """A source name's namespace root: "gmgn-hot-1h" -> "gmgn"."""
    root = str(source or "").lower()
    for separator in (":", "-", "."):
        root = root.split(separator, 1)[0]
    return root


def source_authority_ceiling(source: str) -> MarketAuthority:
    """The maximum authority a source name has earned. Unknown providers —
    Fomo and every future adapter — default to evidence-only."""
    root = source_root(source)
    if root in _CANONICAL_SOURCE_ROOTS:
        return MarketAuthority.CANONICAL_PAIR
    if root in _MARKET_EVIDENCE_SOURCE_ROOTS:
        return MarketAuthority.MARKET_EVIDENCE
    return MarketAuthority.EVIDENCE_ONLY


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _require_finite(name: str, value: float) -> float:
    if not _finite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _valid_market_value(key: str, value) -> bool:
    """True when one canonical market field carries a usable typed value.

    Bool-as-number, non-finite numbers and malformed pair identity are
    rejected here so no merge downstream can ever see them.
    """
    if key in _IDENTITY_FIELDS:
        return isinstance(value, str)
    if key == "pair_created_ms":
        return _finite(value) and value >= 0
    return _finite(value)


def has_market_anchor(fields: Mapping) -> bool:
    """True only when a row carries a CURRENT market reading: a finite
    positive valuation or volume. Identity fields (pair_address, dex)
    are NOT anchors (audit FIX-2 — behavior change from the pre-1C
    parity rule): identity may still merge as identity and satisfy the
    pair-switch logic, but a bare identity row must never advance
    ``_pair_market_seen_at``/``seen_at`` while the token retains an old
    price. Zeros, bools, NaN and infinities remain metadata noise."""
    for key in _ANCHOR_FIELDS:
        value = fields.get(key)
        if _finite(value) and value > 0:
            return True
    return False


@dataclass(frozen=True)
class MarketObservation:
    """One validated provider row, split by authority.

    ``market_fields`` are the canonical pair-market claims that survived
    validation; ``supporting_fields`` is everything else. For evidence-only
    sources the canonical field names are quarantined: they stay visible in
    ``market_fields`` for audit but the merge authority refuses them, and
    they never leak into ``supporting_fields``.
    """

    source: str
    pair_address: str
    market_fields: Mapping
    supporting_fields: Mapping
    provider_at: float | None
    received_at: float
    authority: MarketAuthority
    has_market_anchor: bool
    dropped_fields: tuple = ()

    @classmethod
    def build(cls, *, source: str, received_at: float, fields: Mapping,
              provider_at: float | None = None) -> "MarketObservation":
        received = _require_finite("received_at", received_at)
        if provider_at is not None and (
                not _finite(provider_at) or provider_at < 0):
            provider_at = None       # a garbage provider stamp is no stamp
        if not isinstance(fields, Mapping):
            fields = {}              # a non-mapping row is malformed, not
                                     # a reason to abort the caller's scan
        root = source_root(source)
        namespace = f"{root}_" if root else None
        market: dict = {}
        supporting: dict = {}
        dropped: list[str] = []
        for key, value in dict(fields).items():
            key = str(key)
            if key.startswith("_") or key in _RESERVED_TOKEN_FIELDS:
                continue             # internal bookkeeping never arrives
                                     # from a provider — quarantined
            if key in PAIR_MARKET_FIELDS:
                if _valid_market_value(key, value):
                    market[key] = value
                continue             # malformed canonical values are dropped
            if key in _SUPPORTING_COMMON or (
                    namespace is not None and key.startswith(namespace)):
                supporting[key] = value
            else:                    # outside the whitelist: a provider row
                dropped.append(key)  # may not name vetting/internal fields
        _note_supporting_drops(root, len(dropped))
        anchor = has_market_anchor(market)
        ceiling = source_authority_ceiling(source)
        authority = ceiling if market else MarketAuthority.EVIDENCE_ONLY
        return cls(
            source=str(source or ""),
            pair_address=str(market.get("pair_address") or ""),
            market_fields=MappingProxyType(market),
            supporting_fields=MappingProxyType(supporting),
            provider_at=provider_at,
            received_at=received,
            authority=authority,
            has_market_anchor=anchor,
            dropped_fields=tuple(sorted(dropped)[:_DROPPED_FIELDS_MAX]),
        )


@dataclass(frozen=True)
class SourceResult(Generic[T]):
    """One provider call's typed outcome. ``attempted_at`` always advances a
    source's attempt clock; only ``SUCCESS``/``EMPTY`` may advance its
    success clock."""

    outcome: SourceOutcome
    value: T | None
    attempted_at: float
    received_at: float
    error_code: str = ""

    def __post_init__(self):
        _require_finite("attempted_at", self.attempted_at)
        _require_finite("received_at", self.received_at)

    @property
    def ok(self) -> bool:
        return self.outcome in (SourceOutcome.SUCCESS, SourceOutcome.EMPTY)


@dataclass(frozen=True)
class MergeResult:
    """Receipt from the single market-merge authority. Only
    ``market_applied`` with a non-null ``observed_at`` may advance
    ``_pair_market_seen_at``, ``Token.seen_at``, price history or claim
    acknowledgement."""

    supporting_applied: bool
    market_applied: bool
    pair_changed: bool
    observed_at: float | None
    rejected_reason: str = ""


def error_envelope_code(payload) -> str:
    """A provider error envelope's code, or "" for a success shape.

    Many providers (GMGN CLI included) answer failures with exit 0 / HTTP 200
    and the refusal inside the body: ``{"code": N, "msg": ...}`` with a
    non-zero code, or an ``error`` key. Such a response parsed is still not a
    success — treating it as one painted the feed green while every caller
    received nothing.
    """
    if not isinstance(payload, Mapping):
        return ""
    code = payload.get("code")
    if code is not None and str(code) not in ("0", ""):
        # only status-number-shaped codes pass through: the code slot is
        # provider-controlled text, and anything else (a reflected token
        # included) collapses to a classified constant
        text = str(code)
        if text.lstrip("-").isdigit() and len(text) <= 12:
            return text
        return "error-code"
    if payload.get("error"):
        return "error"
    return ""


# Keys under which providers ship their row container. GMGN's CLI envelopes
# use "data"; several routes answer bare lists or {"rank"/"list"/...} maps.
_PAYLOAD_CONTAINER_KEYS = ("data", "rank", "list", "items", "tokens")


def payload_outcome(payload) -> tuple[SourceOutcome, str]:
    """Classify one parsed provider payload into (outcome, error_code).

    The expected success shapes are a list of rows, a mapping carrying a row
    container, or a plain non-envelope mapping that IS the payload. A JSON
    null, a bare scalar, an error envelope, a success envelope with its data
    container missing, and a non-container data value are all
    completed-but-INVALID — never success, never unknown. An explicitly
    null/empty container is a documented valid EMPTY result.
    """
    if payload is None:
        return SourceOutcome.INVALID, "unparseable"
    if isinstance(payload, list):
        return (SourceOutcome.SUCCESS if payload
                else SourceOutcome.EMPTY), ""
    if isinstance(payload, Mapping):
        code = error_envelope_code(payload)
        if code:
            return SourceOutcome.INVALID, f"error-envelope-{code}"
        for key in _PAYLOAD_CONTAINER_KEYS:
            if key in payload:
                value = payload[key]
                if value is None:
                    return SourceOutcome.EMPTY, ""
                if isinstance(value, (list, Mapping)):
                    return (SourceOutcome.SUCCESS if value
                            else SourceOutcome.EMPTY), ""
                return SourceOutcome.INVALID, "malformed-data"
        if "code" in payload or "msg" in payload:
            # a success envelope that never shipped its data container
            return SourceOutcome.INVALID, "missing-data"
        return (SourceOutcome.SUCCESS if payload
                else SourceOutcome.EMPTY), ""
    return SourceOutcome.INVALID, "wrong-top-level-type"


class SourceLedger:
    """In-process attempt/success/invalid separation, one row per source.

    Liveness truth for discovery feeds: ``last_attempt`` advances for every
    completed or transient call, ``last_success`` only for a parsed valid
    (possibly empty) response, ``last_invalid`` for completed-but-malformed
    output. REJECTED results (backoff/budget suppressions) are not attempts
    and touch nothing. Error codes stored here are classified constants,
    never raw provider text — reflected secrets cannot survive into health.
    """

    def __init__(self):
        self._rows: dict[str, dict] = {}

    def note(self, source: str, outcome, at: float | None = None,
             error_code: str = "") -> None:
        if isinstance(outcome, SourceResult):
            error_code = error_code or outcome.error_code
            at = outcome.received_at if at is None else at
            outcome = outcome.outcome
        if outcome is SourceOutcome.REJECTED:
            return
        at = time.time() if at is None else float(at)
        row = self._rows.setdefault(str(source), {
            "last_attempt": 0.0, "last_success": 0.0, "last_invalid": 0.0,
            "consecutive_failures": 0, "last_outcome": "",
            "last_error_code": "",
        })
        row["last_attempt"] = max(row["last_attempt"], at)
        row["last_outcome"] = outcome.value
        row["last_error_code"] = str(error_code)[:64]
        if outcome in (SourceOutcome.SUCCESS, SourceOutcome.EMPTY):
            row["last_success"] = max(row["last_success"], at)
            row["consecutive_failures"] = 0
        else:
            if outcome is SourceOutcome.INVALID:
                row["last_invalid"] = max(row["last_invalid"], at)
            row["consecutive_failures"] += 1

    @staticmethod
    def _age(now: float, stamp: float) -> float | None:
        return max(0.0, now - stamp) if stamp > 0 else None

    def row(self, source: str, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        raw = self._rows.get(str(source)) or {}
        return {
            "source": str(source),
            "last_attempt_age_s": self._age(now, raw.get("last_attempt", 0.0)),
            "last_success_age_s": self._age(now, raw.get("last_success", 0.0)),
            "last_invalid_age_s": self._age(now, raw.get("last_invalid", 0.0)),
            "consecutive_failures": int(raw.get("consecutive_failures", 0)),
            "last_outcome": raw.get("last_outcome", ""),
            "last_error_code": raw.get("last_error_code", ""),
        }

    def rows(self, now: float | None = None) -> list[dict]:
        return [self.row(source, now) for source in sorted(self._rows)]


# --------------------------------------------------------------------------
# Category 2B: per-field provenance on this same lineage. Pure carriers and
# merge rules; the production field_provenance adapter calls these from
# existing write sites. apply_market_observation remains the market authority.


class FieldState(Enum):
    """One field value's freshness verdict at classification time."""

    FRESH = "fresh"
    STALE = "stale"
    UNKNOWN = "unknown"


def provenance_state(provider_ts: float | None = None,
                     receipt_ts: float | None = None,
                     freshness_limit_s: float | None = None,
                     now: float | None = None) -> FieldState:
    """Classify a stamp pair against a field's freshness bound.

    No receipt = never observed = UNKNOWN. Age is measured from the
    provider's own stamp when one exists — a slow pipe must not launder
    old data into freshness — and a ``None`` bound means the value does
    not expire once actually read (chain mint config)."""
    now = time.time() if now is None else float(now)
    if receipt_ts is None or not _finite(receipt_ts):
        return FieldState.UNKNOWN
    anchor = provider_ts if provider_ts is not None \
        and _finite(provider_ts) else receipt_ts
    if freshness_limit_s is None:
        return FieldState.FRESH
    return (FieldState.FRESH if now - anchor <= float(freshness_limit_s)
            else FieldState.STALE)


@dataclass(frozen=True)
class FieldProvenance:
    """One field's value plus the provenance septuple (2B).

    ``provider`` carries the 2A canonical label ("dexscreener"), which is
    NOT a 1C source root ("dex") — never feed it to
    ``source_authority_ceiling``. ``authority`` is the existing
    ``MarketAuthority`` enum: 2B adds no confidence float."""

    value: object
    provider: str
    provider_ts: float | None
    receipt_ts: float | None
    state: FieldState
    authority: MarketAuthority
    generation: int = 0

    def __post_init__(self):
        if not isinstance(self.state, FieldState):
            raise TypeError(f"state must be FieldState, got {self.state!r}")
        if not isinstance(self.authority, MarketAuthority):
            raise TypeError(
                f"authority must be MarketAuthority, got {self.authority!r}")


@dataclass(frozen=True)
class FieldConflict:
    """A retained fresh-vs-fresh disagreement, kept for diagnosis."""

    field: str
    incumbent: FieldProvenance
    challenger: FieldProvenance
    noted_at: float

    @staticmethod
    def _side(prov: FieldProvenance) -> dict:
        value = prov.value
        if not isinstance(value, (int, float, str, bool, type(None))):
            value = str(value)
        return {"value": value, "provider": prov.provider,
                "provider_ts": prov.provider_ts,
                "receipt_ts": prov.receipt_ts, "state": prov.state.value,
                "authority": prov.authority.value,
                "generation": prov.generation}

    def to_dict(self) -> dict:
        return {"field": self.field, "noted_at": self.noted_at,
                "incumbent": self._side(self.incumbent),
                "challenger": self._side(self.challenger)}


@dataclass(frozen=True)
class ProvenanceMerge:
    """Receipt from one provenance merge: what now sits in the slot."""

    accepted: bool
    merged: FieldProvenance | None
    conflict: FieldConflict | None
    reason: str = ""


# Live book run 2026-08-24: Fomo tracked Jupiter within ~1.1% on the
# overlapping positions, so 25% relative delta is a genuine two-story
# disagreement, never jitter. Cold review 2026-09-10: this is the ONE
# threshold — scanner's refused-observation writer aliases it (two
# knobs, 10% here and 25% there, disagreed about what a conflict was).
CONFLICT_MATERIAL_REL_DIFF = 0.25
# Cold review 2026-09-10 (F1): a conflict is a disagreement about a
# READING. Identity/text fields (two pools naming differently is the
# pair authority's business; "pump" vs "pumpfun" vs a placeholder is a
# label, not a value) and rolling-window fields (the m5/h1 windows and
# every change percent differ between providers by construction — each
# reads its own clock) never form one. Live, they flooded the 8-deep
# per-mint ring (dex 551, chg_m5 507, buys_m5 420 of 5.7k ledger rows)
# and evicted price/liquidity conflicts before the record froze.
CONFLICT_EXCLUDED_FIELDS = frozenset({
    "pair_address", "dex", "name", "symbol", "socials", "websites",
    "boosts", "market_src", "top10_src", "tape_src", "gmgn_rug_src",
    "gmgn_risk_src", "fomo_source", "gmgn_pool_exchange", "gmgn_launchpad",
    "vol_m5", "buys_m5", "sells_m5", "chg_m5", "chg_m30",
    "vol_h1", "buys_h1", "sells_h1", "chg_h1", "chg_h24",
    # Cold re-attack 2026-09-10 (S4): the tape's rolling windows (whale /
    # dolphin flow, large buyers, breadth, organic score) are each
    # provider's own window too — never a two-story disagreement.
    "tape_organic", "whale_buy", "whale_net_sol", "dolphin_net_sol",
    "large_buyers", "flow_breadth",
})
# per-(mint, field) latest-conflict memory, beside the ring
CONFLICT_FIELDS_PER_MINT = 16
# Cold re-attack 2026-09-10 (S4): the material readings hold reserved
# slots in that memory — a flood of conflicts on OTHER fields can evict
# each other, never these; only a newer conflict on the SAME field
# replaces one.
CONFLICT_RESERVED_FIELDS = frozenset({
    "price_usd", "liquidity_usd", "market_cap_usd", "fdv", "vol_h24",
})


def _materially_different(a, b) -> bool:
    """A conflict is a disagreement about a numeric READING. Text, maps,
    sets and lists (phase, inflow maps, smart-buyer sets...) never form
    one (cold re-attack 2026-09-10, S4): two providers naming or listing
    differently is not two stories about the coin."""
    if _finite(a) and _finite(b):
        if a == b:
            return False
        base = max(abs(a), abs(b))
        return bool(base) and abs(a - b) / base > CONFLICT_MATERIAL_REL_DIFF
    return False


def _zero_like(value) -> bool:
    # bool is excluded on purpose: freeze_renounced=False is a reading,
    # never a zero (the 1C bool-as-number lesson)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value == 0
    return value == ""


def merge_provenance(field: str, incumbent: FieldProvenance | None,
                     challenger: FieldProvenance, *,
                     zero_valid: bool = False,
                     source_field: str | None = None,
                     now: float | None = None) -> ProvenanceMerge:
    """Pure 2B value rules for one field slot.

    ``zero_valid`` comes from the field's 2A row (the caller passes
    ``contract_for(field).zero_valid``); this module stays decoupled from
    the matrix so neither import can make the other hot. ``source_field``
    names where the value was READ when that differs from where it is
    being written — any mismatch is refused, market_cap↔fdv being the
    founding case ("never silently derived into each other")."""
    now = time.time() if now is None else float(now)

    def refused(reason: str) -> ProvenanceMerge:
        return ProvenanceMerge(False, incumbent, None, reason)

    if source_field is not None and source_field != field:
        return refused("cross-field")
    if challenger is None or challenger.value is None \
            or challenger.state is FieldState.UNKNOWN:
        return refused("unknown-never-merges")
    if not zero_valid and _zero_like(challenger.value):
        return refused("zero-means-unknown")
    if (field in _IDENTITY_FIELDS and incumbent is not None
            and incumbent.authority is MarketAuthority.CANONICAL_PAIR
            and challenger.authority is not MarketAuthority.CANONICAL_PAIR):
        return refused("canonical-pair-held")
    if (incumbent is not None and incumbent.state is FieldState.FRESH
            and challenger.state is not FieldState.FRESH):
        return refused("stale-never-replaces-fresh")
    # Round-2 repair 2026-09-09: receipts never go backwards. A response
    # received EARLIER than the one that filled the slot cannot replace
    # it (same provider or another) — live, a cached GMGN deep row
    # re-applied with its original fetch time rewound fields a newer
    # batch had refreshed, and one older stale GMGN value displaced a
    # newer Dex vol_h24. An unknown/absent incumbent still admits any
    # receipt; an equal receipt (the same cached row again) still applies.
    # An empty-text incumbent ("" — the src-stamp "no source" marker that
    # top10_src/gmgn_rug_src write beside a cleared value) is unknown for
    # this rule too, or provenance would fork from value at the gmgn-deep
    # top10 fallback (rpc "" lands at now, the fallback's receipt is the
    # earlier deep fetch).
    # Cold re-attack 2026-09-10 (S8): an explicit unknown (value None,
    # written by a clear) KEEPS the receipt of the clear — "we asked at
    # T and got nothing" is a reading about T — so a response received
    # before the clear can no longer regress the slot to the value the
    # clear just wiped (roundtrip 90@-10 -> unknown@-5 -> 80@-8 landed).
    # A slot never written (incumbent None) still admits any receipt.
    if (incumbent is not None and incumbent.value != ""
            and incumbent.receipt_ts is not None
            and challenger.receipt_ts is not None
            and challenger.receipt_ts < incumbent.receipt_ts):
        return refused("older-receipt")
    # Cold review 2026-09-10 (F3): provider time never goes backwards
    # either. When BOTH sides carry the provider's own stamp, a
    # challenger whose provider time is older than the incumbent's is
    # older data however late it arrived — live, a Fomo trending row
    # (source_at -200 s) received after a ws tick (event_at -10 s)
    # replaced it. An equal stamp (the same row again) still applies; a
    # side without a provider stamp keeps the receipt rule above.
    if (incumbent is not None and incumbent.value is not None
            and incumbent.value != ""
            and incumbent.state is not FieldState.UNKNOWN
            and incumbent.provider_ts is not None
            and challenger.provider_ts is not None
            and challenger.provider_ts < incumbent.provider_ts):
        return refused("older-provider")
    # Cold re-attack 2026-09-10 (S5): when the incumbent carries NO
    # provider stamp, its receipt is the latest moment its data can date
    # from. A challenger the provider stamped BEFORE that receipt is
    # provably older than what the slot already holds, however late it
    # arrived (a trending row at source_at -200 s beat a ranked-list
    # value received at -30 s). Stamped at/after the receipt: applies.
    if (incumbent is not None and incumbent.value is not None
            and incumbent.value != ""
            and incumbent.state is not FieldState.UNKNOWN
            and incumbent.provider_ts is None
            and incumbent.receipt_ts is not None
            and challenger.provider_ts is not None
            and challenger.provider_ts < incumbent.receipt_ts):
        return refused("older-provider")
    conflict = None
    if (incumbent is not None and incumbent.state is FieldState.FRESH
            and challenger.state is FieldState.FRESH
            and field not in CONFLICT_EXCLUDED_FIELDS
            and incumbent.provider != challenger.provider
            and _materially_different(incumbent.value, challenger.value)):
        conflict = FieldConflict(field=field, incumbent=incumbent,
                                 challenger=challenger, noted_at=now)
    generation = challenger.generation if incumbent is None \
        else max(incumbent.generation, challenger.generation)
    merged = challenger if generation == challenger.generation \
        else replace(challenger, generation=generation)
    return ProvenanceMerge(True, merged, conflict, "")


class ConflictRing:
    """Bounded in-memory retention of merge conflicts, per mint.

    Retention without a cap is how diagnosis becomes the next incident
    (two disk crises this summer; this is memory, same law): at most
    ``per_mint`` conflicts survive per mint and at most ``max_mints``
    mints are tracked, oldest-tracked evicted first."""

    def __init__(self, per_mint: int = 8, max_mints: int = 512,
                 fields_per_mint: int = CONFLICT_FIELDS_PER_MINT):
        self._per_mint = max(1, int(per_mint))
        self._max_mints = max(1, int(max_mints))
        self._fields_per_mint = max(1, int(fields_per_mint))
        self._rings: dict[str, deque] = {}
        # Cold review 2026-09-10 (F1): the ring alone let 8 conflicts on
        # OTHER fields evict a price conflict before the record froze.
        # Beside it, the latest conflict per (mint, field) is kept —
        # bounded at fields_per_mint, oldest-noted field evicted first —
        # so one field's disagreement can only be replaced by a newer
        # disagreement on the SAME field.
        self._latest: dict[str, dict[str, FieldConflict]] = {}

    def note(self, mint: str, conflict: FieldConflict) -> None:
        mint = str(mint)
        ring = self._rings.get(mint)
        if ring is None:
            while len(self._rings) >= self._max_mints:
                evicted = next(iter(self._rings))
                self._rings.pop(evicted)
                self._latest.pop(evicted, None)
            ring = self._rings[mint] = deque(maxlen=self._per_mint)
            self._latest[mint] = {}
        ring.append(conflict)
        latest = self._latest[mint]
        latest.pop(conflict.field, None)
        while len(latest) >= self._fields_per_mint:
            # S4: reserved (material) fields are never evicted by
            # another field's conflict; oldest-noted of the rest goes
            evictable = [f for f in latest if f not in CONFLICT_RESERVED_FIELDS]
            if not evictable:
                break
            oldest = min(evictable, key=lambda f: latest[f].noted_at)
            latest.pop(oldest)
        latest[conflict.field] = conflict

    def conflicts(self, mint: str) -> tuple:
        mint = str(mint)
        ring = self._rings.get(mint)
        if not ring:
            return ()
        held = list(ring)
        seen = {id(c) for c in held}
        held.extend(c for c in self._latest.get(mint, {}).values()
                    if id(c) not in seen)
        held.sort(key=lambda c: c.noted_at)
        return tuple(held)


class ConflictLedger:
    """Capped JSONL appender for conflict records. Wired to NOTHING yet.

    ``rotations`` generations (``<path>.1`` .. ``<path>.N``, default one),
    so disk exposure is bounded at (N+1)×``max_bytes`` forever; a single
    record larger than the cap is refused outright — it must never
    rotate its way in. Rotation shifts ``.N-1`` -> ``.N`` down to
    ``path`` -> ``.1``; the oldest generation falls off the end."""

    def __init__(self, path, max_bytes: int = 4_000_000, rotations: int = 1):
        self._path = str(path)
        self._max_bytes = max(1, int(max_bytes))
        self.rotations = max(1, int(rotations))
        self._size: int | None = None    # measured lazily on first append
        self.last_line_bytes = 0
        self.rotate_errors = 0
        self.last_rotate_error = ""
        self._rotate_from: int | None = None   # a failed shift resumes here
        # record AG (2026-09-26, AF P10): a write that fails mid-line
        # (ENOSPC/EIO) leaves a torn tail; the next append used to glue
        # its record onto it — two unreadable rows, none counted. The
        # size is dropped after a failed write, and measuring it again
        # also looks at the last byte: a tail without its newline gets
        # one before the next record, and is counted here. A file torn
        # by a crash heals the same way on the first append after boot.
        self.write_errors = 0
        self.torn_lines = 0
        self._needs_newline = False

    def _measure(self) -> None:
        """Real size on disk plus whether the tail is a torn line."""
        try:
            self._size = os.path.getsize(self._path)
        except OSError:
            self._size = 0
        self._needs_newline = False
        if self._size <= 0:
            return
        try:
            with open(self._path, "rb") as fh:
                fh.seek(self._size - 1)
                self._needs_newline = fh.read(1) != b"\n"
        except OSError:
            pass

    def _rotate(self) -> bool:
        """Shift the generations down by one. A missing source is a
        generation not on disk yet; ANY other rename failure stops the
        shift at that step, is counted, and reports False — the next
        append resumes at that step, so no generation is ever shifted
        twice and none is overwritten by its neighbour (record Y #6)."""
        for n in range(self._rotate_from or self.rotations, 0, -1):
            src = self._path if n == 1 else f"{self._path}.{n - 1}"
            try:
                os.replace(src, f"{self._path}.{n}")
            except FileNotFoundError:
                continue                 # that generation not on disk yet
            except OSError as exc:
                self.rotate_errors += 1
                self.last_rotate_error = f"{type(exc).__name__}: {exc}"[:200]
                self._rotate_from = n
                return False
        self._rotate_from = None
        return True

    def append(self, record: Mapping) -> bool:
        line = (json.dumps(record, default=str, separators=(",", ":"))
                + "\n").encode("utf-8")
        if len(line) > self._max_bytes:
            return False
        if self._size is None:
            self._measure()
        prefix = b"\n" if self._needs_newline else b""
        if self._size + len(prefix) + len(line) > self._max_bytes:
            if not self._rotate():
                return False             # never a write past the cap
            self._size = 0
            self._needs_newline = False  # a fresh file has no torn tail
            prefix = b""
        directory = os.path.dirname(self._path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        try:
            with open(self._path, "ab") as fh:
                fh.write(prefix + line)
        except OSError:
            self.write_errors += 1
            self._size = None            # how much landed is unknown:
            raise                        # measure (and heal) next time
        if prefix:
            self.torn_lines += 1
            self._needs_newline = False
        self._size += len(prefix) + len(line)
        self.last_line_bytes = len(line)
        return True
