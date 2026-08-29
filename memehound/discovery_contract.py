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

This module holds types and validation only — no scanner, provider, network
or trading dependencies.
"""
from __future__ import annotations

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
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
