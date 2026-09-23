"""The radar: merge every discovery feed, enrich the leaders, rank everything."""
from __future__ import annotations

import asyncio
import json
import math
import os
import time
from collections import deque

from dataclasses import dataclass

from . import discovery_fairness as fairness, safety, sources as S
from .audit import NullAudit, radar_gate, score_reasons, token_snapshot
from .discovery_contract import (
    PAIR_MARKET_FIELDS,
    SUPPORTING_COMMON_FIELDS,
    CONFLICT_EXCLUDED_FIELDS,
    CONFLICT_MATERIAL_REL_DIFF,
    ConflictLedger,
    ConflictRing,
    FieldConflict,
    FieldState,
    MarketAuthority,
    MarketObservation,
    MergeResult,
    SourceOutcome,
    SourceResult,
    has_market_anchor,
    source_authority_ceiling,
)
from .field_provenance import MAX_FIELDS, commit_field, prepare_field, write_fields, write_union
from .discovery_schedule import SourceSchedule
from .discovery_work import (
    DiscoveryNomination,
    DiscoveryWork,
    DiscoveryWorkLoadError,
    DiscoveryWorkStore,
    NominationResult,
    is_policy_nomination,
    is_solana_mint,
)
from .models import Token, is_curve_dex
from .rpc import Rpc
from .v2gate import HotFeed

PRUNE_AFTER_S = 24 * 3600
DISCOVERY_CLAIM_MAX = 5000
DISCOVERY_CLAIMS_FILE = "discovery-claims.json"
# The destructive producers can hand over at most 20 + 10 + 10 + 30 + 40
# callback nominations (launch-recheck, x-wave, x-first, ag-alert, foreign
# births) plus 200 queued 1D recovery nominations per drain. The durable
# inbox reserves this many candidate slots so evidence-only rows can never
# crowd out an ownership handover; partial transfer cannot be rolled back
# into the producers' queues. Pinned against the producers' actual bounds.
EVENT_DRAIN_RESERVATION = 310
# Shared HTTP can spend three 12s attempts plus ~5.8s retry backoff/jitter.
# Leave that contract intact while reserving most of the outer 120s scan budget
# for enrichment, strategy, and exits.
PAIR_RESOLUTION_TIMEOUT_S = 45.0
# second resolver (2026-09-01): one GeckoTerminal token->pools lookup per
# claim; per_epoch x this + the Dex batch must stay inside the 120s epoch
SECOND_RESOLVER_TIMEOUT_S = 10.0
# rate-aware second resolver (2026-09-01 21:47-22:05 arming starved
# gecko-lists on the shared 0.45 rps host pacer): resolver calls are
# bucketed per sliding minute, the resolver yields whole while the host is
# in 429 backoff or gecko-lists is failing, and a Gecko 404 holds the mint
# out for 6h (RAM map, bounded). Nothing here touches the flag-off path.
SECOND_RESOLVER_WINDOW_S = 60.0
SECOND_RESOLVER_404_HOLD_S = 6 * 3600.0
SECOND_RESOLVER_404_MAX = 5000
GECKO_LISTS_SOURCE = "gecko-lists"
FIRST_SEEN_FILE = "first_seen.json"
GRAD_FILE = "graduations.json"
GRAD_KEEP_S = 48 * 3600   # a 30-min fresh gate never needs week-old stamps
REEXAMINE_FILE = "reexamine.json"
REEXAMINE_KEEP_S = 48 * 3600   # TTL bookkeeping ages out with the coins
GRAD_FIRST_SIGHT_MAX_S = 2 * 3600  # young pool first-seen = graduation; an
                                   # OLD coin's fresh parasite pool must not
                                   # re-arm the fresh window
BARS = "▁▂▃▄▅▆▇█"
META_STOP = {"the", "coin", "token", "official", "solana", "sol", "pump",
             "fun", "and", "for", "with", "inu", "meme"}
PAIR_SWITCH_MAX_PRICE_RATIO = 20.0
PAIR_SWITCH_MAX_CAP_RATIO = 20.0
# dust-pair pricing (gary, 2026-07-29): a $73 meteoradbc dust pool was first-
# seen via gecko new_pools and became the "trusted" pair; the real pumpswap
# pool ran to $182k fdv, but every switch attempt failed the 20x plausibility
# ratios BECAUSE the dust pool's frozen birth print made the real market look
# like the fantasy. A pair this much deeper than the incumbent IS the market —
# the ratio veto only means something when the incumbent is a credible pool.
# 50x keeps the fantasy-parasite veto intact (observed clone: 7.6x deeper).
PAIR_DEEP_FLIP_LIQ_RATIO = 50.0


def shakeout_state(prices: list) -> str:
    """New tokens spike, retrace 30-50% as snipers exit, and the durable move
    starts on the reclaim — the most consistent entry doctrine on record.
    pre = still first-leg | dipping = inside the retrace | reclaiming = entry."""
    vals = [p for p in prices if p > 0]
    if len(vals) < 4:
        return "unknown"
    peak = max(vals)
    pi = vals.index(peak)
    after = vals[pi:]
    trough = min(after)
    retrace = (peak - trough) / peak
    if retrace < 0.30:
        return "pre"
    return "reclaiming" if vals[-1] >= trough * 1.15 else "dipping"


class MetaRadar:
    """Which narrative is paying TODAY: word frequencies from actual winners'
    names, decayed hourly. A new token matching the hot meta gets a tag."""

    def __init__(self):
        self.words: dict[str, list] = {}     # word -> [weight, last_ts]

    @staticmethod
    def _tokenize(*names) -> set:
        import re
        out = set()
        for n in names:
            for w in re.findall(r"[a-z]{3,12}", (n or "").lower()):
                if w not in META_STOP:
                    out.add(w)
        return out

    def note_winner(self, tok: Token):
        now = time.time()
        for w in self._tokenize(tok.symbol, tok.name):
            row = self.words.setdefault(w, [0.0, now])
            age_h = (now - row[1]) / 3600
            row[0] = row[0] * (0.9 ** age_h) + 1.0     # decay then count
            row[1] = now
        if len(self.words) > 500:
            for w in sorted(self.words, key=lambda w: self.words[w][0])[:100]:
                del self.words[w]

    def heat(self, tok: Token) -> int:
        now = time.time()
        n = 0
        for w in self._tokenize(tok.symbol, tok.name):
            row = self.words.get(w)
            if row and row[0] * (0.9 ** ((now - row[1]) / 3600)) >= 3.0:
                n += 1
        return n


def sparkline(values, width: int = 10) -> str:
    vals = list(values)[-width:]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    return "".join(BARS[int((v - lo) / span * (len(BARS) - 1))] for v in vals)


def price_values(points) -> list[float]:
    vals: list[float] = []
    for point in points or []:
        if isinstance(point, (list, tuple)) and len(point) >= 2:
            point = point[1]
        try:
            v = float(point)
        except (TypeError, ValueError):
            continue
        if v > 0:
            vals.append(v)
    return vals


def window_change_pct(points, minutes: float,
                      max_ref_gap_s: float | None = None) -> float | None:
    rows: list[tuple[float, float]] = []
    for point in points or []:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            continue
        try:
            ts = float(point[0])
            px = float(point[1])
        except (TypeError, ValueError):
            continue
        if ts > 0 and px > 0:
            rows.append((ts, px))
    if len(rows) < 2:
        return None
    current_ts, current_px = rows[-1]
    target_ts = current_ts - minutes * 60
    if rows[0][0] > target_ts:
        return None
    max_ref_gap_s = (max(120.0, minutes * 60 * 0.25)
                     if max_ref_gap_s is None else max_ref_gap_s)
    ref = None
    for ts, px in rows:
        if ts <= target_ts:
            ref = (ts, px)
        else:
            break
    if not ref:
        return None
    ref_ts, ref_px = ref
    if target_ts - ref_ts > max_ref_gap_s:
        return None
    return (current_px / ref_px - 1.0) * 100.0


def note_price_sample(price_hist: dict[str, deque], tok: Token,
                      ts: float) -> None:
    if not tok.price_usd:
        return
    ph = price_hist.setdefault(tok.mint, deque(maxlen=120))
    ph.append((ts, tok.price_usd))
    chg_m30 = window_change_pct(ph, 30)
    write_fields(tok, {'chg_m30': round(chg_m30, 1) if chg_m30 is not None else None},
                 source='local', received_at=time.time(), clear_unknown=True)


def _far_apart(a, b, max_ratio: float) -> bool:
    try:
        left = float(a)
        right = float(b)
    except (TypeError, ValueError):
        return False
    if left <= 0 or right <= 0:
        return False
    return max(left / right, right / left) > max_ratio


def _supporting_slot_open(tok: Token, key: str) -> bool:
    """A shared supporting slot is open only while it holds nothing — the
    model's "?" placeholder included (safety's identity rule, same shape)."""
    current = getattr(tok, key, None)
    return not current or current == "?"


def _implausible_pair_switch(tok: Token, fields: dict) -> bool:
    if _far_apart(tok.price_usd, fields.get("price_usd"),
                  PAIR_SWITCH_MAX_PRICE_RATIO):
        return True
    old_cap = tok.market_cap_usd or tok.fdv
    new_cap = fields.get("market_cap_usd") or fields.get("fdv")
    return _far_apart(old_cap, new_cap, PAIR_SWITCH_MAX_CAP_RATIO)


def merge_pair_fields(tok: Token, fields: dict,
                      protect_downgrade: bool = True, *,
                      apply_fields=None) -> bool:
    """Merge feed fields onto a token, refusing a pair DOWNGRADE.

    Hot mints attract parasite pools (observed: 10 pools on one mint, nine
    holding <$250). A thin clone's fields would otherwise overwrite the real
    pool's price with fantasy prints and reset pair age — which re-arms
    fresh-green and books entries at prices that never existed."""
    new_pair = fields.get("pair_address") or ""
    if (protect_downgrade and tok.pair_address and new_pair
            and new_pair != tok.pair_address):
        new_liq = fields.get("liquidity_usd") or 0.0
        incumbent_liq = max(tok.liquidity_usd, 1.0)
        if new_liq < incumbent_liq * 0.5:
            return False
        # a vastly deeper pool is the real market by definition — the
        # price/cap plausibility veto below is only meaningful between
        # pools of comparable depth (dust-pair pricing, gary 2026-07-29)
        deep_flip = new_liq >= incumbent_liq * PAIR_DEEP_FLIP_LIQ_RATIO
        if not deep_flip and _implausible_pair_switch(tok, fields):
            return False
    same = bool(new_pair) and new_pair == tok.pair_address
    prev_dex = tok.dex
    prev_created_ms = tok.pair_created_ms
    selected = {}
    for k, v in fields.items():
        if (k == "liquidity_usd" and not v and same
                and is_curve_dex(fields.get("dex") or tok.dex)):
            # curve-phase pairs have no pool reserve for pair sources to
            # read — their zero is "no data", not a drain. Zeroing here
            # erased gmgn's real reading every scan and got curve coins
            # rejected "low-liquidity" for their whole curve life (HOPIUM).
            # Graduated pools keep the rule: a same-pair zero IS the rug.
            continue
        # chg zeros are real flat readings, but an ABSENT chg is unknown:
        # None never merges (absent GMGN/Dex percents used to coerce to
        # 0.0 and flatten real readings — chg_h24 drives re-examination).
        # A zero market cap is definitional (the dex/gmgn virtual-curve
        # marker), never a reading: it must not erase the other provider's
        # real number and must not fill an empty slot as 0.
        if (v or (v is not None
                  and k in ("chg_m5", "chg_m30", "chg_h1", "chg_h24"))
                or (same and k in ("liquidity_usd", "price_usd",
                                   "vol_m5", "vol_h1"))):
            selected[k] = v
    if apply_fields is None:
        for key, value in selected.items():
            setattr(tok, key, value)
        applied = bool(selected)
    else:
        applied = bool(apply_fields(selected))
    if (applied and is_curve_dex(prev_dex) and tok.dex
            and not is_curve_dex(tok.dex) and not tok.graduated_at):
        # curve → real pool observed live: this is the moment the coin
        # became a properly-priced market. Prefer the new pair's created
        # stamp when it's sane (after the curve pair, not in the future).
        now = time.time()
        created = (fields.get("pair_created_ms") or 0) / 1000
        prev_created = (prev_created_ms or 0) / 1000
        write_fields(tok, {'graduated_at': created if prev_created < created <= now + 60
                           else now}, source='local', received_at=now, now=now)
    return applied


# ---- refusal-conflict retention (Phase A ConflictRing's production
# writer). A refusal is only a CONFLICT when two CURRENT readings
# disagree materially: the ONE threshold lives in discovery_contract
# (cold review 2026-09-10: two knobs disagreed) — 25% relative delta,
# live agreement noise between providers on the same pool ran ~1%
# (fomo-vs-jupiter book check 2026-08-24).
CONFLICT_MATERIAL_REL_DELTA = CONFLICT_MATERIAL_REL_DIFF
# both sides must be CURRENT for the loser to matter: same window the
# fomo attach treats as fresh (category2.fomo_freshness_s default) —
# beyond it the refused side is old data, not a live disagreement
CONFLICT_FRESH_WINDOW_S = 300.0
EVIDENCE_CONFLICTS_FILE = "evidence-conflicts.jsonl"
# the refusal reasons where market fields were actually turned away with
# an incumbent standing — the only places a conflict can exist
_CONFLICT_REFUSALS = frozenset({"rejected-pair-downgrade",
                                "untrusted-pair-source",
                                "evidence-only-source"})
# identity is not a reading: two pools NAMING differently is the pair
# authority's business, never a value disagreement — the shared set
# (identity/text + rolling-window jitter) lives in discovery_contract
_CONFLICT_IDENTITY_FIELDS = CONFLICT_EXCLUDED_FIELDS


class ConflictSink:
    """One scanner-held drop point: the in-memory ring the 2G shadow
    probes (scanner.conflict_ring) plus the byte-capped JSONL ledger.
    note() never raises — recording is diagnosis and runs on the
    discovery clock; a broken disk is a counter, not a scan crash."""

    def __init__(self, ring: ConflictRing, ledger: ConflictLedger):
        self.ring = ring
        self.ledger = ledger
        self.recorded = 0
        self.errors = 0

    def note(self, mint: str, conflict: FieldConflict) -> None:
        self.ring.note(mint, conflict)
        self.recorded += 1
        try:
            self.ledger.append({"mint": mint, **conflict.to_dict()})
        except Exception:
            self.errors += 1


def _finite_reading(value) -> bool:
    return isinstance(value, (int, float)) \
        and not isinstance(value, bool) and math.isfinite(value)


def _field_receipt(field, received_at, field_received_at):
    if field_received_at is None:
        return received_at
    if not isinstance(field_received_at, dict):
        return None
    return field_received_at.get(field, received_at)


def _note_refused_market_conflicts(sink: ConflictSink, tok: Token,
                                   obs: MarketObservation,
                                   now: float, field_received_at=None) -> None:
    """Record fresh-vs-fresh material disagreements from ONE refused
    observation. Non-conflicts never record: a stale challenger (age from
    the provider's own stamp — a slow pipe must not launder old data into
    a disagreement), a stale/unknown incumbent, definitional zeros (B1),
    None, identity fields, and sub-threshold deltas."""
    for field in sorted(obs.market_fields):
        if field in _CONFLICT_IDENTITY_FIELDS:
            continue
        received_at = _field_receipt(field, obs.received_at, field_received_at)
        anchor = obs.provider_at if obs.provider_at is not None else received_at
        if not _finite_reading(anchor) or now - anchor > CONFLICT_FRESH_WINDOW_S:
            continue
        challenger_value = obs.market_fields[field]
        if not _finite_reading(challenger_value) or challenger_value == 0:
            continue
        incumbent_value = getattr(tok, field, None)
        if not _finite_reading(incumbent_value) or incumbent_value == 0:
            continue
        base = max(abs(incumbent_value), abs(challenger_value))
        if abs(incumbent_value - challenger_value) / base \
                <= CONFLICT_MATERIAL_REL_DELTA:
            continue
        # diagnosis only (S6): this row was refused upstream and is never
        # written, so its dry-run refusals must not count in health
        decision = prepare_field(tok, field, challenger_value,
            source=obs.source, received_at=received_at,
            provider_at=obs.provider_at, authority=obs.authority, now=now,
            count=False)
        if decision.conflict is not None:
            sink.note(tok.mint, decision.conflict)


def apply_market_observation(tok: Token, obs: MarketObservation, *,
                             now: float | None = None,
                             price_hist: dict | None = None,
                             conflicts: ConflictSink | None = None,
                             field_received_at: dict | None = None
                             ) -> MergeResult:
    """The single authority through which market fields reach a token.

    Authority decides the merge shape (category 1C):
    - CANONICAL_PAIR (Dex/Gecko pair rows): one whole-row merge under the
      pair-downgrade veto; on an anchored apply the trusted-pair stamp
      advances, monotonically — an older injected clock or provider stamp
      can never rewind it.
    - MARKET_EVIDENCE (GMGN): supporting metadata merges unguarded; market
      fields merge only when no trusted pair exists or the row names the
      SAME pool, and an anchored apply refreshes ``seen_at`` and price
      history but never pair trust — the canonical Dex batch must stay able
      to replace a stale/wrong GMGN pool without downgrade protection.
    - EVIDENCE_ONLY (metadata rows, Fomo and every unknown provider):
      supporting metadata only; canonical market fields are refused.

    Only ``market_applied`` with a non-null ``observed_at`` may advance any
    freshness, price history or claim acknowledgement downstream.
    """
    now = time.time() if now is None else now
    trusted_pair = bool(getattr(tok, "_pair_market_seen_at", 0.0) or 0.0)
    prev_pair = tok.pair_address
    supporting_applied = False
    market_applied = False
    rejected = ""
    accepted = set()
    fresh_market = {}
    fresh_receipts = {}
    provenance_refused = False
    generation = int(getattr(tok, '_field_generation', 0)) + 1

    def apply_fields(fields):
        nonlocal provenance_refused
        decisions = {key: prepare_field(
            tok, key, value, source=obs.source,
            received_at=_field_receipt(key, obs.received_at, field_received_at),
            provider_at=obs.provider_at, authority=obs.authority, now=now,
            # The legacy field selector above already admitted contextual
            # same-pair and percentage zeros, including curve exclusions.
            allow_zero=value == 0, generation=generation)
            for key, value in fields.items()}
        switching = bool(obs.pair_address and obs.pair_address != prev_pair)
        book = getattr(tok, '_field_provenance', {})
        capacity = len(book) + sum(key not in book and decision.accepted
                                  for key, decision in decisions.items())
        if switching and (capacity > MAX_FIELDS or any(
                not decision.accepted for key, decision in decisions.items()
                if key in obs.market_fields)):
            provenance_refused = True
            return set()
        committed = set()
        for key, decision in decisions.items():
            if not decision.accepted:
                if key in obs.market_fields:
                    provenance_refused = True
                continue
            if commit_field(tok, key, decision, conflicts=conflicts):
                committed.add(key)
                if (key in obs.market_fields
                        and decision.merged.state is FieldState.FRESH):
                    fresh_market[key] = decision.merged.value
                    fresh_receipts[key] = decision.merged.receipt_ts
        accepted.update(committed)
        return committed

    if obs.authority is MarketAuthority.CANONICAL_PAIR:
        fields = {**obs.supporting_fields, **obs.market_fields}
        applied = merge_pair_fields(tok, fields,
                                    protect_downgrade=trusted_pair,
                                    apply_fields=apply_fields)
        if (not applied and trusted_pair and obs.pair_address
                and obs.pair_address != prev_pair):
            rejected = "rejected-pair-downgrade"
    else:
        if obs.supporting_fields:
            supporting = dict(obs.supporting_fields)
            if source_authority_ceiling(obs.source) \
                    is MarketAuthority.EVIDENCE_ONLY:
                # scout hotspot 4: the shared supporting slots (symbol,
                # name, socials, websites, boosts) merged UNGUARDED for
                # evidence-only sources — with the Fomo attach live, a
                # forged fomo:* row could rename a token or restamp its
                # social counts. An evidence-only SOURCE may FILL an open
                # slot, never displace a delivered value; its own
                # namespaced keys (fomo_*) stay its business. The guard
                # keys on the source's earned CEILING, not the row's
                # downgraded authority: a metadata-only GMGN row is
                # evidence-only for THIS row but GMGN keeps today's
                # supporting behavior — only unknown providers change.
                supporting = {
                    key: value for key, value in supporting.items()
                    if key not in SUPPORTING_COMMON_FIELDS
                    or _supporting_slot_open(tok, key)}
            if supporting:
                supporting_applied = merge_pair_fields(
                    tok, supporting, protect_downgrade=False,
                    apply_fields=apply_fields)
        if not obs.market_fields:
            pass
        elif obs.authority is MarketAuthority.MARKET_EVIDENCE:
            market_allowed = (not trusted_pair or (
                obs.pair_address and obs.pair_address == tok.pair_address))
            if market_allowed:
                market_applied = merge_pair_fields(
                    tok, dict(obs.market_fields),
                    protect_downgrade=trusted_pair,
                    apply_fields=apply_fields)
                if not market_applied and trusted_pair:
                    rejected = "rejected-pair-downgrade"
            else:
                rejected = "untrusted-pair-source"
        else:
            rejected = "evidence-only-source"

    supporting_applied = bool(accepted.intersection(obs.supporting_fields))
    market_applied = bool(accepted.intersection(obs.market_fields))
    if provenance_refused and not market_applied:
        rejected = 'rejected-field-provenance'

    if market_applied:
        # 2H src:market — whole-snapshot provenance, written ONLY here in
        # the one authority and only when market fields actually applied:
        # a refused pool or an evidence-only row (fomo:*, unknown
        # providers) can never claim the snapshot it never wrote
        tok.market_src = str(obs.source)

    if conflicts is not None and rejected in _CONFLICT_REFUSALS:
        try:
            _note_refused_market_conflicts(conflicts, tok, obs, now, field_received_at)
        except Exception:
            pass                # diagnosis must never break the merge

    observed_at = None
    if market_applied and has_market_anchor(fresh_market):
        observed_at = min(now, max(fresh_receipts[key] for key, value
                                  in fresh_market.items()
                                  if has_market_anchor({key: value})))
        if obs.authority is MarketAuthority.CANONICAL_PAIR:
            prev_seen = float(getattr(tok, "_pair_market_seen_at", 0.0)
                              or 0.0)
            tok._pair_market_seen_at = max(prev_seen, observed_at)
        elif observed_at > tok.seen_at:
            tok.seen_at = observed_at
            if price_hist is not None:
                note_price_sample(price_hist, tok, observed_at)
    return MergeResult(
        supporting_applied=supporting_applied,
        market_applied=market_applied,
        pair_changed=bool(tok.pair_address) and tok.pair_address != prev_pair,
        observed_at=observed_at,
        rejected_reason=rejected,
    )


DEFAULT_SOURCE_INTERVALS = {
    "event-drains": 5.0,
    "gecko-lists": 30.0,
    "dex-lists": 60.0,
    "gmgn-flow": 60.0,
    "gmgn-market": 300.0,
    "full-reexamine": 45.0,
}


@dataclass(frozen=True, slots=True)
class IncrementalResult:
    """One bounded inbox pass, separated by observable outcome."""

    attempted: tuple[str, ...] = ()
    attempted_generations: tuple[tuple[str, int], ...] = ()
    examined: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    acknowledged: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()
    # trusted registry pairs re-resolved by the stale-pair refresh (not
    # inbox work: never attempted/acknowledged, only examined/changed)
    refreshed: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PairObservation:
    """Normalized provider fields waiting for scanner-owned mutation.

    Lanes: ``tag`` (found-entry only: profiles, v2 re-promotions),
    ``boost`` (boost-units merge), ``gecko`` (canonical pair rows),
    ``gmgn`` (market-evidence rows). Every market write still goes
    through the merge authority at evaluation time — this is transport,
    never a classifier."""

    mint: str
    sources: frozenset
    fields: dict
    lane: str
    received_at: float | None = None
    field_received_at: dict | None = None


def _nomination_kind(source: str) -> str:
    """Normalized nomination kind for one destructive-callback source."""
    if source == "launch-recheck":
        return "recheck"
    if source in ("x-wave", "x-first"):
        return "social"
    if source == "ag-alert":
        return "curated"
    if source.startswith("birth:"):
        return "birth"
    if source.startswith("pumpportal-backfill:"):
        return "recovery"
    return "candidate"


def _sync_seen_from_pair_market(tok: Token,
                                price_hist: dict | None = None
                                ) -> float | None:
    """Propagate trusted pair-market freshness into ``Token.seen_at``.

    The stamp itself only ever advances inside ``apply_market_observation``
    on an anchored canonical apply, so this sync can never invent freshness
    — and it never moves ``seen_at`` backward.
    """
    market_seen_at = float(getattr(tok, "_pair_market_seen_at", 0.0) or 0.0)
    if market_seen_at > tok.seen_at:
        tok.seen_at = market_seen_at
        if price_hist is not None:
            note_price_sample(price_hist, tok, market_seen_at)
        return market_seen_at
    return None


def cycle_decision(tok, cfg) -> tuple[str, tuple]:
    """(decision, reasons) exactly as the scan's candidate audit rows
    record them. ONE mapping with two readers — the audit loop and the 2G
    shadow capture — so the shadow's ``reasons`` can never drift from
    what the scan itself testified for the same cycle."""
    if tok.verdict == "🟢":
        return "green", ("score-green",)
    if tok.verdict == "🟡":
        return "watch", ("score-yellow",)
    return "reject", tuple(score_reasons(tok, cfg))


class _SlidingMinuteBucket:
    """At most ``per_min`` takes in ANY trailing ``window_s`` seconds. A
    refill bucket that starts full would let 2 x per_min through in the
    first minute (full burst, then a full refill); the sliding window is
    the rate Gecko's own limiter measures. RAM only: a restart starts
    empty of history, which is also what the host sees."""

    __slots__ = ("per_min", "window_s", "_taken")

    def __init__(self, per_min: int, window_s: float = 60.0):
        self.per_min = max(0, int(per_min))
        self.window_s = float(window_s)
        self._taken: deque = deque()

    def available(self, now: float) -> int:
        while self._taken and now - self._taken[0] >= self.window_s:
            self._taken.popleft()
        return max(0, self.per_min - len(self._taken))

    def take(self, now: float) -> bool:
        if self.available(now) <= 0:
            return False
        self._taken.append(now)
        return True


class Scanner:
    def __init__(self, cfg, rpc: Rpc, audit=None):
        self.cfg = cfg
        self.rpc = rpc
        self.audit = audit or NullAudit()
        self.v2hot = HotFeed(cfg)          # seam #2, off unless v2.book_radar
        self.launch_recheck = None         # app wires LaunchLane.recheck_due
        self.x_wave = None                 # app wires KolBook.wave_mints
        self.x_first = None                # app wires KolBook.x_first_mints
        self.ag_nominate = None            # app wires AgNominator.mints
        # 1B (2026-09-10): producers keep their obligation until the inbox
        # batch is durable; the scanner acks them after the flush
        self.x_wave_ack = None             # app wires KolBook.wave_ack
        self.ag_ack = None                 # app wires AgNominator.ack
        self.foreign_births = None         # app wires feed.drain_foreign
        self.recovered_nominations = None  # app wires gap-recovery drain
        self.recovered_ack = None          # P5: spill ack after a durable
                                           # inbox flush (app wires)
        self.drained_while_locked_total = 0  # P3: drains run under a
                                           # persistence lock (memory)
        self.held_check = None             # app wires: "does the Trader
                                           # actually hold this mint?"
        # category 1E: the fairness selector sits ABOVE this inbox and
        # decides WHO is served next — never what gates apply after.
        # Enforcement is one default-off flag; off = byte-for-byte legacy
        # service order, while the selector still projects (shadow) so
        # rollout can compare before flipping.
        dcfg = getattr(cfg, "discovery", None)

        def _plain(section):
            if section is None:
                return None
            return (section.as_dict() if hasattr(section, "as_dict")
                    else dict(section))

        self.fairness_enabled = bool(getattr(dcfg, "fairness_enabled",
                                             False))
        # F1(b): the strategy dedupe arms on its OWN flag so the
        # scheduler/seats/admission can deploy independently of it
        self.strategy_dedupe = bool(getattr(dcfg, "strategy_dedupe",
                                            False))
        # category 2 seam (2C, default off): armed AND runtime wired by
        # the app -> scan() submits the enrichment seats instead of
        # awaiting them. Flag off — or runtime unwired — keeps the inline
        # path exactly; enrichment is never silently dropped.
        self.category2_offloaded = getattr(
            getattr(cfg, "category2", None),
            "enrichment_offloaded", False) is True
        # phase D (2G SHADOW, default off): armed AND runtime wired ->
        # the post-rank seam captures each cycle's outputs and ENQUEUES
        # them to the runtime; assembly never runs on the discovery clock.
        self.evidence_shadow = getattr(
            getattr(cfg, "category2", None),
            "evidence_shadow", False) is True
        self.category2 = None           # app wires Category2Runtime here
        self.pair_batch = max(1, int(getattr(dcfg, "pair_batch", 400)
                                     or 400))
        self.retry_after_s = float(getattr(dcfg, "retry_after_s", 90) or 90)
        self.source_claim_max = max(0, int(
            getattr(dcfg, "source_claim_max", 500) or 0))
        self.durable_reserve = max(0, int(
            getattr(dcfg, "durable_reserve", 500) or 0))
        self.reconstructible_reserve = max(0, int(
            getattr(dcfg, "reconstructible_reserve", 250) or 0))
        self.fair_selector = fairness.FairDiscoverySelector(
            weights=_plain(getattr(dcfg, "weights", None)),
            promote_after_s=_plain(getattr(dcfg, "promote_after_s", None)))
        # the enrichment seats keep their own credit state: seat fairness
        # must not be distorted by who won the pair batch this scan
        self.fair_enrich_selector = fairness.FairDiscoverySelector(
            weights=_plain(getattr(dcfg, "weights", None)),
            promote_after_s=_plain(getattr(dcfg, "promote_after_s", None)))
        self.fairness_ledger = fairness.FairnessLedger()
        self.last_enrich_seats: dict[str, int] = {}
        self._pair_served_at: dict[str, float] = {}   # in-memory rotation
        self._claims_by_source: dict[str, int] = {}
        # observation generations (1E task 5): a generation advances when
        # the truth the ranked strategies READ changes — market fields,
        # verdict/phase, flow triggers — never on a timestamp refresh or a
        # duplicate nomination. changed_mints is the last scan's delta.
        self._obs_gen: dict[str, int] = {}
        self._obs_fp: dict[str, tuple] = {}
        self.changed_mints: frozenset = frozenset()
        # Destructive discovery callbacks hand ownership to the scanner. Keep
        # the claim until Dex returns a market row; an empty/failed lookup is
        # not an examination and must not consume a one-shot nomination.
        # Category 1B port: behind discovery.inbox_enabled the registry IS
        # the durable DiscoveryWorkStore (same file, schema v2, lossless v1
        # migration including FIX-5 parks); flag off keeps the legacy dict
        # and the v1 file format exactly.
        self.inbox_enabled = getattr(dcfg, "inbox_enabled", False) is True
        # stage 2 (requires the inbox, enforced at config load): collection
        # runs on the per-source monotonic clocks instead of polling every
        # provider on every scan
        self.source_aware = (self.inbox_enabled and getattr(
            dcfg, "source_aware_enabled", False) is True)
        self._discovery_now = time.monotonic
        # second resolver + stale-pair refresh (2026-09-01): both live in
        # the inbox's incremental epoch (resolve_pending); default off
        self.second_resolver_enabled = (self.inbox_enabled and getattr(
            dcfg, "second_resolver_enabled", False) is True)
        self.second_resolver_per_epoch = max(0, int(getattr(
            dcfg, "second_resolver_per_epoch", 5) or 0))
        self.second_resolver_after_attempts = max(1, int(getattr(
            dcfg, "second_resolver_after_attempts", 2) or 1))
        self.second_resolver_max_tries = max(1, int(getattr(
            dcfg, "second_resolver_max_tries", 3) or 1))
        self._second_resolver_tries: dict[str, int] = {}   # in-memory
        self.second_resolver_per_min = max(0, int(getattr(
            dcfg, "second_resolver_per_min", 2) or 0))
        self._second_resolver_bucket = _SlidingMinuteBucket(
            self.second_resolver_per_min, SECOND_RESOLVER_WINDOW_S)
        # mint -> monotonic time of Gecko's 404; insertion order == age
        self._second_resolver_404: dict[str, float] = {}
        self.refresh_stale_pairs = (self.inbox_enabled and getattr(
            dcfg, "refresh_stale_pairs", False) is True)
        self.refresh_stale_per_epoch = max(0, int(getattr(
            dcfg, "refresh_stale_per_epoch", 20) or 0))
        self._epoch_found: frozenset = frozenset()
        if self.source_aware:
            schedule_cfg = getattr(dcfg, "source_intervals_s", None)
            if hasattr(schedule_cfg, "as_dict"):
                schedule_cfg = schedule_cfg.as_dict()
            self._source_schedule = SourceSchedule(
                schedule_cfg or DEFAULT_SOURCE_INTERVALS,
                retry_base_s=float(
                    getattr(dcfg, "retry_base_s", 5.0) or 5.0),
                retry_cap_s=float(
                    getattr(dcfg, "retry_cap_s", 300.0) or 300.0),
            )
        else:
            self._source_schedule = None
        self._discovery_claims: dict[str, dict] = {}
        self._claims_path = os.path.join(
            getattr(cfg, "data_dir", "data"), DISCOVERY_CLAIMS_FILE)
        self._claims_dirty = False
        self._staged_claims: dict[str, dict] | None = None
        self.inbox_persist_failures = 0    # K1: failed inbox writes (rows kept)
        if self.inbox_enabled:
            work_limit = min(DISCOVERY_CLAIM_MAX, max(1, int(
                getattr(dcfg, "work_limit", DISCOVERY_CLAIM_MAX)
                or DISCOVERY_CLAIM_MAX)))
            self.discovery_work = DiscoveryWorkStore(
                self._claims_path,
                max_items=work_limit,
                candidate_reserve=min(EVENT_DRAIN_RESERVATION, work_limit),
                retry_base_s=float(
                    getattr(dcfg, "retry_base_s", 5.0) or 5.0),
                retry_cap_s=float(
                    getattr(dcfg, "retry_cap_s", 300.0) or 300.0),
                receipt_clock=time.time,
            )
            boot_health = self.discovery_work.health(now=time.time())
            quarantined = boot_health.get("quarantined")
            rejected = int(boot_health.get("rows_rejected_at_load") or 0)
            if rejected:
                # P8 (2026-09-10): rows the validator refused were set
                # aside beside the file — counted, named, never silent
                sample = sorted(self._rejected_sample(
                    boot_health.get("rejected_rows_file")))[:5]
                self.audit.write(
                    "radar", "discovery-inbox", decision="set-aside",
                    reason="rows-rejected-at-load",
                    evidence={"count": rejected,
                              "file": boot_health.get("rejected_rows_file"),
                              "sample_mints": sample})
            if quarantined:
                # K3 (2026-09-10): the store moved a corrupt file aside
                # and rebuilt itself from the rows it could still read
                self.audit.write(
                    "radar", "discovery-inbox", decision="quarantine",
                    reason="corrupt-inbox-file",
                    evidence={"file": quarantined,
                              "salvaged_rows":
                                  self.discovery_work.pending_count})
            if self.second_resolver_enabled:
                self.discovery_work.arm_second_resolver_policy()
            for work in self.discovery_work.snapshot().values():
                if work.parked:
                    continue            # parked rows never counted (FIX-5)
                for source in work.candidate_sources:
                    self._claims_by_source[source] = \
                        self._claims_by_source.get(source, 0) + 1
            self._incremental_batch_mints = max(1, int(getattr(
                dcfg, "incremental_batch_mints", 20) or 20))
        else:
            self.discovery_work = None
            try:
                with open(self._claims_path, encoding="utf-8") as file:
                    raw_claims = json.load(file)
                now = time.time()
                for mint, row in raw_claims.items():
                    if not isinstance(row, dict):
                        continue
                    try:
                        claimed_at = float(row.get("claimed_at") or 0)
                        sources = {
                            str(source) for source in row.get("sources") or []
                            if str(source)}
                    except (TypeError, ValueError):
                        continue
                    if (isinstance(mint, str) and mint and sources
                            and 0 <= now - claimed_at <= PRUNE_AFTER_S):
                        restored = {"sources": sources,
                                    "claimed_at": claimed_at}
                        if row.get("deferred"):
                            restored["deferred"] = True   # parked (FIX-5)
                        self._discovery_claims[mint] = restored
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            for row in self._discovery_claims.values():
                if row.get("deferred"):
                    continue                    # parked rows never counted
                for source in row["sources"]:
                    self._claims_by_source[source] = \
                        self._claims_by_source.get(source, 0) + 1
        self.enricher = safety.Enricher(rpc, cfg, audit=self.audit)
        # refusal-conflict retention: the ring is the EXACT attribute the
        # 2G shadow probes (evidence_shadow reads scanner.conflict_ring),
        # the ledger is disk-bounded at 2x its cap forever (one rotation),
        # and the sink is what every merge call site hands to
        # apply_market_observation
        self.conflict_ring = ConflictRing()
        self.conflict_ledger = ConflictLedger(os.path.join(
            getattr(cfg, "data_dir", "data"), EVIDENCE_CONFLICTS_FILE))
        self.conflict_sink = ConflictSink(self.conflict_ring,
                                          self.conflict_ledger)
        self.tokens: dict[str, Token] = {}
        self.history: dict[str, deque] = {}     # mint -> recent scores
        self._stale_audited: set[str] = set()   # stale-market: once per spell
        self.tape_wants: list[str] = []         # current top mints (tape subs)
        self.meta = MetaRadar()
        self.price_hist: dict[str, deque] = {}  # mint -> recent (ts, price)
        # first-seen price anchor, persisted across restarts: the momentum
        # dock in safety.score() needs the price at FIRST sighting, and a
        # restart must not re-anchor a runner at its already-pumped price
        # (bought febu at 10x above first sight, unaware)
        self.first_seen_price: dict[str, float] = {}
        self._first_seen_path = os.path.join(
            getattr(cfg, "data_dir", "data"), FIRST_SEEN_FILE)
        self._first_seen_dirty = False
        # cold attack F3.1 (round 4): a passive App sets this; the
        # scanner then keeps its anchors and lane truth in RAM only —
        # first_seen.json and discovery-fairness.json belong to the daemon
        self.read_only = False
        try:
            with open(self._first_seen_path, encoding="utf-8") as f:
                raw = json.load(f)
            self.first_seen_price = {m: float(p) for m, p in raw.items()
                                     if p and float(p) > 0}
        except (OSError, ValueError, TypeError, AttributeError):
            pass                # missing/corrupt anchor file: start fresh
        # graduation stamps, persisted across restarts: graduated_at lived
        # only in this registry, so every deploy restart forgot which coins
        # had just left the curve — the fresh gate then re-read BIRTH age and
        # skipped them "age" (csdncijsnd, 96-score, skipped 12min after the
        # 2026-07-14 19:59 restart — the exact HOPIUM dead-zone again)
        self.graduations: dict[str, float] = {}
        self._grad_path = os.path.join(
            getattr(cfg, "data_dir", "data"), GRAD_FILE)
        self._grad_dirty = False
        try:
            with open(self._grad_path, encoding="utf-8") as f:
                raw = json.load(f)
            now = time.time()
            self.graduations = {
                m: float(t) for m, t in raw.items()
                if t and 0 < now - float(t) < GRAD_KEEP_S}
        except (OSError, ValueError, TypeError, AttributeError):
            pass                # missing/corrupt stamp file: start fresh
        # re-examine state (2026-07-15): a mint drive-by-rejected pre-
        # enrichment (low-m5-volume/safety on a stale snapshot) never got a
        # second look after it MOVED — MEMEDb rejected at 07:22, then
        # +31,582% while we sat on the 3-second-old rejection. A big day-move
        # earns one forced full enrichment per TTL so the stale reject can't
        # be inherited forever.
        self._reexamined: dict[str, float] = {}
        self._reex_path = os.path.join(
            getattr(cfg, "data_dir", "data"), REEXAMINE_FILE)
        self._reex_dirty = False
        try:
            with open(self._reex_path, encoding="utf-8") as f:
                raw = json.load(f)
            now = time.time()
            self._reexamined = {
                m: float(t) for m, t in raw.items()
                if t and 0 < now - float(t) < REEXAMINE_KEEP_S}
        except (OSError, ValueError, TypeError, AttributeError):
            pass                # missing/corrupt file: start fresh
        self.scans = 0
        self.last_scan_s = 0.0

    def _drop_claim(self, mint: str) -> dict | None:
        """The ONE place a claim row leaves the registry: keeps the
        per-source admission counters honest across expiry, ack and shed."""
        row = self._discovery_claims.pop(mint, None)
        if row is None:
            return None
        if not row.get("deferred"):        # parked rows never counted
            for source in row["sources"]:
                count = self._claims_by_source.get(source, 0) - 1
                if count > 0:
                    self._claims_by_source[source] = count
                else:
                    self._claims_by_source.pop(source, None)
        self._claims_dirty = True
        return row

    # ---- category 1B port: one registry seam for both modes. Flag off,
    # these read the legacy dict exactly; flag on, the durable inbox. The
    # admission/fairness layer above is identical either way.

    def _registry_pending(self) -> int:
        if self.inbox_enabled:
            return (self.discovery_work.pending_count
                    + len(self._staged_claims or ()))
        return len(self._discovery_claims)

    def _registry_capacity(self) -> int:
        if self.inbox_enabled:
            return self.discovery_work.max_items
        return DISCOVERY_CLAIM_MAX

    def _registry_claim_row(self, mint: str):
        """(admitted sources, claimed_at) for a registered mint, parked
        included — the age/lane surfaces treat both modes identically.
        Evidence-only inbox rows (no policy source) never surface here:
        provenance cannot buy a lane."""
        if self.inbox_enabled:
            work = self.discovery_work.get(mint)
            if work is None or not work.candidate_sources:
                return None
            return work.candidate_sources, work.first_received_at
        claim = self._discovery_claims.get(mint)
        if claim is None:
            return None
        return claim["sources"], claim["claimed_at"]

    def _work_counters_drop(self, work: DiscoveryWork) -> None:
        """Mirror of ``_drop_claim``'s counter bookkeeping for store rows."""
        if work.parked:
            return                          # parked rows never counted
        for source in work.candidate_sources:
            count = self._claims_by_source.get(source, 0) - 1
            if count > 0:
                self._claims_by_source[source] = count
            else:
                self._claims_by_source.pop(source, None)

    def _rejected_sample(self, name) -> list[str]:
        """Mints named in the P8 sidecar (best effort, for the audit row)."""
        if not name:
            return []
        try:
            with open(os.path.join(os.path.dirname(
                    str(self.discovery_work.path)), str(name)),
                    encoding="utf-8") as fh:
                rows = json.load(fh).get("rows") or {}
            return [str(m) for m in rows][:5]
        except (OSError, ValueError, AttributeError):
            return []

    def _sync_discovery_work(self) -> None:
        try:
            self.discovery_work.sync()
        except (OSError, DiscoveryWorkLoadError):
            pass                # persistence trouble never blocks a scan

    def _expire_discovery_work(self, now: float) -> None:
        try:
            expired = self.discovery_work.expire(
                now=now, max_age_s=PRUNE_AFTER_S)
        except (OSError, DiscoveryWorkLoadError):
            return              # rows retained; the store retries later
        for work in expired:
            self._work_counters_drop(work)
            self.audit.write(
                "radar", "discovery-claim", mint=work.mint,
                decision="expire", reason="nomination-aged-out",
                evidence={"sources": sorted(work.sources),
                          "age_s": round(now - work.first_received_at, 1)},
            )

    def _readmit_parked_work(self, now: float) -> None:
        """FIX-5 re-admission on the store: parked one-shots activate
        oldest-first as their sources' active counts drain — and with
        enforcement off there is no cap, so everything activates."""
        parked = sorted(
            (work.first_received_at, mint)
            for mint, work in self.discovery_work.snapshot().items()
            if work.parked)
        for _at, mint in parked:
            work = self.discovery_work.get(mint)
            if work is None or not work.parked:
                continue
            if (self.fairness_enabled and self.source_claim_max
                    and not any(
                        self._claims_by_source.get(source, 0)
                        < self.source_claim_max
                        for source in work.candidate_sources)):
                continue                      # still parked under pressure
            try:
                released = self.discovery_work.set_parked(work, False)
            except (OSError, DiscoveryWorkLoadError):
                return                        # keep the rest parked for now
            if released is None:
                continue
            for source in released.candidate_sources:
                self._claims_by_source[source] = \
                    self._claims_by_source.get(source, 0) + 1
            self.audit.write(
                "radar", "discovery-claim", mint=mint,
                decision="admit", reason="source-cap-drained",
                evidence={"sources": sorted(released.sources),
                          "parked_s": round(
                              now - released.first_received_at, 1)},
            )

    def _claim_into_work(self, mint, src: str, now: float,
                         staged: dict, offer) -> None:
        """Admission plus staging for one destructive nomination (armed).

        Verdicts and counters are exactly the legacy claim() flow; rows
        stage in memory and flush durably in ONE batch at the same point
        the legacy path saves its claims file. A malformed mint is a
        terminal audited drop — never a 24h retry obligation."""
        if not is_solana_mint(mint):
            self.audit.write(
                "radar", "discovery-claim", mint=mint,
                decision="drop", reason="invalid-mint",
                evidence={"source": src},
            )
            return
        row = staged.get(mint)
        work = self.discovery_work.get(mint)
        if row is None and work is None:
            verdict = self._admit_new_claim(mint, src, now)
            if verdict == "refuse":
                return
            parked = verdict == "defer"
            staged[mint] = {"sources": {src}, "parked": parked}
            if not parked:
                self._claims_by_source[src] = \
                    self._claims_by_source.get(src, 0) + 1
                offer(mint, src)
            return
        if row is not None:
            parked = row["parked"]
            if src not in row["sources"]:
                row["sources"].add(src)
                if not parked:
                    self._claims_by_source[src] = \
                        self._claims_by_source.get(src, 0) + 1
        else:
            parked = work.parked
            entry = staged.setdefault(
                mint, {"sources": set(), "parked": parked})
            if src not in work.sources and src not in entry["sources"]:
                entry["sources"].add(src)
                if not parked:
                    self._claims_by_source[src] = \
                        self._claims_by_source.get(src, 0) + 1
        if not parked:
            offer(mint, src)         # parked (FIX-5): owed, not offered yet

    def _flush_staged_claims(self, staged: dict, now: float) -> None:
        """Persist one scan's staged nominations in a single durable
        rewrite — ownership transfers before any later provider parsing
        or pair fetch can fail/cancel the scan."""
        self._staged_claims = None
        if not staged:
            self._sync_discovery_work()
            return
        nominations = []
        parked_mints = set()
        for mint, row in sorted(staged.items()):
            if row["parked"]:
                parked_mints.add(mint)
            for src in sorted(row["sources"]):
                nominations.append(DiscoveryNomination(
                    mint=mint, source=src, source_at=now, received_at=now,
                    kind=_nomination_kind(src)))
        try:
            results = self.discovery_work.nominate_many(
                nominations, parked_mints=parked_mints)
        except (OSError, DiscoveryWorkLoadError) as error:
            # K1 (2026-09-10): the store holds the batch in memory (dirty)
            # and rewrites it with the next durable mutation; the fault
            # is never silent — one row per coin says what is held at
            # risk (the RAM-only producers behind launch-recheck / x-first
            # / births / backfill cannot be re-asked after a crash), and
            # nobody is acked while the store is mutation-locked
            self.inbox_persist_failures += 1
            detail = f"{type(error).__name__}: {error}"[:200]
            for mint, row in sorted(staged.items()):
                self.audit.write(
                    "radar", "discovery-claim", mint=mint,
                    decision="retain", reason="inbox-persist-failed",
                    evidence={"sources": sorted(row["sources"]),
                              "parked": bool(row["parked"]),
                              "error": detail,
                              "failures": self.inbox_persist_failures})
            return
        rejected = [nomination for nomination, result
                    in zip(nominations, results)
                    if result is NominationResult.REJECTED]
        if rejected:
            for nomination in rejected:
                # reconcile the optimistic admission counter
                if nomination.mint in parked_mints:
                    continue
                count = self._claims_by_source.get(nomination.source, 0) - 1
                if count > 0:
                    self._claims_by_source[nomination.source] = count
                else:
                    self._claims_by_source.pop(nomination.source, None)
            self.audit.write(
                "radar", "discovery-claim",
                decision="drop", reason="claim-registry-full-or-invalid",
                evidence={"count": len(rejected),
                          "sources": sorted({nomination.source
                                             for nomination in rejected}),
                          "sample_mints": [nomination.mint
                                           for nomination in rejected[:5]],
                          "limit": self.discovery_work.max_items},
            )

    def _stage_work_ack(self, mint: str, snapshot_work, staged_acks: dict,
                        result: MergeResult) -> None:
        """Compare-before-transition on store generations: an examination
        may only consume the row generation it actually looked at."""
        if snapshot_work is None:
            return
        current = self.discovery_work.current_generation(snapshot_work)
        if current is None:
            row = self.discovery_work.get(mint)
            if row is not None:
                self.audit.write(
                    "radar", "discovery-claim", mint=mint,
                    decision="retain", reason="newer-nomination",
                    evidence={"sources": sorted(row.sources),
                              "claimed_at": row.first_received_at,
                              "examined_at":
                                  snapshot_work.first_received_at},
                )
            return
        staged_acks[mint] = (current, result)

    def _stage_work_defer(self, mint: str, snapshot_work,
                          staged_defers: dict, reason: str) -> None:
        """#15: the full epoch's counterpart of the incremental defer —
        only the generation this epoch actually asked about is pushed;
        a row a newer nomination replaced mid-flight stays due as it is."""
        if snapshot_work is None:
            return
        current = self.discovery_work.current_generation(snapshot_work)
        if current is None:
            return
        staged_defers[mint] = (current, reason)

    def _settle_work_acks(self, staged_acks: dict, now: float,
                          staged_defers: dict | None = None) -> None:
        """Acknowledge one scan's genuine examinations — and defer (#15)
        the rows it asked about and got nothing for — in one durable
        mutation, with the same ledger counts and audit receipts the
        legacy per-claim ack produced."""
        staged_defers = staged_defers or {}
        if not staged_acks and not staged_defers:
            return
        works = [work for work, _result in staged_acks.values()]
        works += [work for work, _reason in staged_defers.values()]
        try:
            acknowledged, deferred = self.discovery_work.settle(
                works, now=now, acknowledgements=list(staged_acks),
                defer_errors={mint: reason for mint, (_work, reason)
                              in staged_defers.items()})
        except (OSError, DiscoveryWorkLoadError):
            return              # rows stay owed; the store retries
        if deferred:
            reasons = sorted({staged_defers[m][1] for m in deferred})
            self.audit.write(
                "radar", "pair-resolution", decision="defer",
                reason="full-epoch-backoff",
                evidence={"mints": len(deferred), "reasons": reasons,
                          "pending_claims": self._registry_pending()},
            )
        for mint in acknowledged:
            work, result = staged_acks[mint]
            self._work_counters_drop(work)
            self.fairness_ledger.count(
                fairness.classify_lane(
                    work.candidate_sources,
                    claim_age_s=now - work.first_received_at,
                    retry_after_s=self.retry_after_s), "acknowledged")
            evidence = {"sources": sorted(work.sources),
                        "age_s": round(now - work.first_received_at, 1),
                        "market_applied": (bool(result.market_applied)
                                           if result is not None else True)}
            if result is not None and result.rejected_reason:
                evidence["rejected"] = result.rejected_reason
            self.audit.write(
                "radar", "discovery-claim", mint=mint,
                decision="ack", reason="market-row", evidence=evidence,
            )

    def _durable_capacity_admit(self, mint: str, src: str, lane,
                                now: float) -> bool:
        """Registry-capacity half of durable admission: room, or shed the
        oldest reconstructible above the floor — never another durable."""
        if self._registry_pending() < self._registry_capacity():
            return True
        if self.inbox_enabled:
            victims = sorted(
                (work.first_received_at, victim_mint)
                for victim_mint, work
                in self.discovery_work.snapshot().items()
                if fairness.is_reconstructible(work.sources))
        else:
            victims = sorted(
                (row["claimed_at"], victim_mint)
                for victim_mint, row in self._discovery_claims.items()
                if fairness.is_reconstructible(row["sources"]))
        if len(victims) <= self.reconstructible_reserve:
            self.fairness_ledger.count(lane, "refused")
            self.audit.write(
                "radar", "discovery-claim", mint=mint,
                decision="refuse", reason="no-reconstructible-victim",
                evidence={"source": src,
                          "reconstructible": len(victims),
                          "reserve": self.reconstructible_reserve},
            )
            return False
        victim_at, victim_mint = victims[0]       # oldest sheds first
        if self.inbox_enabled:
            victim_work = self.discovery_work.get(victim_mint)
            try:
                shed_ok = (victim_work is not None
                           and self.discovery_work.shed(victim_work))
            except (OSError, DiscoveryWorkLoadError):
                shed_ok = False
            if not shed_ok:
                # the row moved or persistence refused: no room was made,
                # so this durable cannot be admitted honestly
                self.fairness_ledger.count(lane, "refused")
                self.audit.write(
                    "radar", "discovery-claim", mint=mint,
                    decision="refuse", reason="no-reconstructible-victim",
                    evidence={"source": src, "victim": victim_mint},
                )
                return False
            self._work_counters_drop(victim_work)
            victim_sources = victim_work.sources
        else:
            victim = self._drop_claim(victim_mint)
            victim_sources = victim["sources"]
        self.fairness_ledger.count(
            fairness.classify_lane(victim_sources), "shed")
        self.audit.write(
            "radar", "discovery-claim", mint=victim_mint,
            decision="shed", reason="durable-displacement",
            evidence={"sources": sorted(victim_sources),
                      "age_s": round(now - victim_at, 1),
                      "displaced_by": mint},
        )
        return True

    def _admit_new_claim(self, mint: str, src: str, now: float) -> str:
        """Admission verdict for a NEW claim slot: ``admit`` | ``defer``
        | ``refuse`` (adding a source to an existing mint is a normal
        merge and never charged here).

        Enforcement off: the legacy bound — full registry drops the
        nomination, audited. Enforcement on (category 1E): a per-source
        cap applies SCHEDULING PRESSURE, never destruction (audit
        FIX-5): a capped RECONSTRUCTIBLE row refuses outright — its
        source re-emits it next poll — but a capped DURABLE one-shot
        (drain-once callbacks, 6h emit dedupe upstream) parks as a
        deferred claim: durable on disk, exempt from examination, and
        re-admitted as the source's active count drains. Durable
        obligations keep a reserve reconstructible rows may not enter;
        at a genuinely full registry a durable may shed the oldest
        reconstructible (logged) but never another durable. Refusals
        are audited; provider polling continues either way."""
        if not self.fairness_enabled:
            if self._registry_pending() >= self._registry_capacity():
                self.audit.write(
                    "radar", "discovery-claim", mint=mint,
                    decision="drop", reason="claim-registry-full",
                    evidence={"source": src,
                              "limit": self._registry_capacity()},
                )
                return "refuse"
            return "admit"
        lane = fairness.classify_lane({src})
        reconstructible = fairness.is_reconstructible_source(src)
        capped = bool(self.source_claim_max
                      and self._claims_by_source.get(src, 0)
                      >= self.source_claim_max)
        if capped and reconstructible:
            self.fairness_ledger.count(lane, "refused")
            self.audit.write(
                "radar", "discovery-claim", mint=mint,
                decision="refuse", reason="source-cap",
                evidence={"source": src, "cap": self.source_claim_max},
            )
            return "refuse"
        if reconstructible:
            ceiling = max(0, self._registry_capacity()
                          - self.durable_reserve)
            if self._registry_pending() >= ceiling:
                self.fairness_ledger.count(lane, "refused")
                self.audit.write(
                    "radar", "discovery-claim", mint=mint,
                    decision="refuse", reason="durable-reserve",
                    evidence={"source": src, "ceiling": ceiling},
                )
                return "refuse"
            return "admit"
        if not self._durable_capacity_admit(mint, src, lane, now):
            return "refuse"
        if capped:
            self.fairness_ledger.count(lane, "deferred")
            self.audit.write(
                "radar", "discovery-claim", mint=mint,
                decision="defer", reason="source-cap-park",
                evidence={"source": src, "cap": self.source_claim_max},
            )
            return "defer"
        return "admit"

    def _save_discovery_claims(self) -> None:
        if not self._claims_dirty:
            return
        try:
            payload = {
                mint: ({"sources": sorted(row["sources"]),
                        "claimed_at": row["claimed_at"],
                        "deferred": True} if row.get("deferred")
                       else {"sources": sorted(row["sources"]),
                             "claimed_at": row["claimed_at"]})
                for mint, row in self._discovery_claims.items()
            }
            temporary = self._claims_path + ".tmp"
            with open(temporary, "w", encoding="utf-8") as file:
                json.dump(payload, file, separators=(",", ":"), sort_keys=True)
            os.replace(temporary, self._claims_path)
            self._claims_dirty = False
        except OSError:
            pass

    # ---- category 1B port: the wake owner's scanner surface (stage 3).

    def nominate_discovery(self, nominations) -> tuple[NominationResult, ...]:
        """Source-neutral ingress (the App wrapper / Category 2 Fomo).

        Policy nominations pass the SAME admission verdicts as the
        callback drain (source-cap park, reserves, displacement);
        evidence-only nominations are durable provenance under the
        store's own candidate reserve. One durable batch; a persistence
        error propagates — ownership is retained in memory either way."""
        nominations = tuple(nominations)
        if not self.inbox_enabled or self.discovery_work is None:
            return (NominationResult.REJECTED,) * len(nominations)
        now = time.time()
        staged: dict[str, dict] = {}
        self._staged_claims = staged
        try:
            batch: list[DiscoveryNomination] = []
            slots: list[int | None] = []
            counted: list[tuple[int, str, str]] = []   # slot, mint, source
            for nomination in nominations:
                if type(nomination) is not DiscoveryNomination \
                        or not is_solana_mint(nomination.mint):
                    slots.append(None)
                    continue
                if is_policy_nomination(nomination):
                    mint, src = nomination.mint, nomination.source
                    row = staged.get(mint)
                    work = self.discovery_work.get(mint)
                    if row is None and work is None:
                        verdict = self._admit_new_claim(mint, src, now)
                        if verdict == "refuse":
                            slots.append(None)
                            continue
                        parked = verdict == "defer"
                        staged[mint] = {"sources": {src}, "parked": parked}
                        if not parked:
                            self._claims_by_source[src] = \
                                self._claims_by_source.get(src, 0) + 1
                            counted.append((len(batch), mint, src))
                    else:
                        parked = (row["parked"] if row is not None
                                  else work.parked)
                        entry = staged.setdefault(
                            mint, {"sources": set(), "parked": parked})
                        known = set(entry["sources"])
                        if work is not None:
                            known |= work.sources
                        if src not in known and not parked:
                            self._claims_by_source[src] = \
                                self._claims_by_source.get(src, 0) + 1
                            counted.append((len(batch), mint, src))
                        entry["sources"].add(src)
                slots.append(len(batch))
                batch.append(nomination)
            parked_mints = {mint for mint, row in staged.items()
                            if row["parked"]}
        finally:
            self._staged_claims = None
        outcomes = self.discovery_work.nominate_many(
            batch, parked_mints=parked_mints)
        for slot, _mint, src in counted:
            if outcomes[slot] is NominationResult.REJECTED:
                count = self._claims_by_source.get(src, 0) - 1
                if count > 0:
                    self._claims_by_source[src] = count
                else:
                    self._claims_by_source.pop(src, None)
        return tuple(
            NominationResult.REJECTED if slot is None else outcomes[slot]
            for slot in slots)

    def source_work_due(self, now: float | None = None) -> bool:
        """Whether any source clock has reached its monotonic deadline."""
        if self._source_schedule is None \
                or self.discovery_work.mutation_locked:
            return False
        return bool(self._source_schedule.due(
            self._discovery_now() if now is None else now))

    def next_source_due_at(self) -> float | None:
        """Expose the earliest source deadline to the serialized owner."""
        if self._source_schedule is None \
                or self.discovery_work.mutation_locked:
            return None
        return self._source_schedule.next_due_at()

    def due_source_requested_at(
            self, now: float | None = None) -> float | None:
        """The earliest non-startup deadline awaiting owner service."""
        if self._source_schedule is None \
                or self.discovery_work.mutation_locked:
            return None
        now = self._discovery_now() if now is None else now
        due = self._source_schedule.due(now)
        return min((self._source_schedule.clocks[name].next_due
                    for name in due
                    if self._source_schedule.clocks[name].last_attempt > 0),
                   default=None)

    async def collect_due_sources(self) -> dict[str, set[str]]:
        """Collect due sources under the owner's serialization."""
        found = await self._discover_source_aware()
        if self.refresh_stale_pairs:
            # the epoch's offered set: the stale-pair refresh must not
            # fetch a mint the collection just served (consumed there)
            self._epoch_found = frozenset(found)
        return found

    def _defer_snapshot(self, snapshot, *, now: float,
                        reason: str) -> tuple[str, ...]:
        current = tuple(
            row for work in snapshot
            if (row := self.discovery_work.current_generation(work))
            is not None)
        try:
            _acknowledged, deferred = self.discovery_work.settle(
                current, now=now,
                defer_errors={work.mint: reason for work in current})
        except (OSError, DiscoveryWorkLoadError):
            return ()           # rows stay owed; the store retries
        return deferred

    async def resolve_pending(self, now: float,
                              limit: int) -> IncrementalResult:
        """Resolve one immutable, generation-checked inbox batch through
        the merge authority.

        Ack-after-examination, exactly the full scan's rule: an anchored
        market observation acknowledges the generation it examined; an
        empty or identity-only answer, a provider failure, a timeout and
        a cancellation all defer with backoff and never consume. Market
        truth from a genuine answer is applied even when a newer
        nomination generation arrived mid-flight — the ROW is retained
        for the newer generation (main's semantics; the branch withheld
        the market apply as well)."""
        if not self.inbox_enabled or self.discovery_work is None:
            return IncrementalResult()
        self._sync_discovery_work()
        if self.discovery_work.mutation_locked:
            return IncrementalResult()
        batch_limit = max(1, min(int(limit), getattr(
            self, "_incremental_batch_mints", 20)))
        snapshot = tuple(self.discovery_work.due(now=now, limit=batch_limit))
        if not snapshot:
            if not self.refresh_stale_pairs:
                return IncrementalResult()
            return await self._refresh_stale_pairs(
                now, IncrementalResult(), skip=frozenset())
        mints = [work.mint for work in snapshot]
        attempted_generations = tuple(
            (work.mint, work._generation) for work in snapshot)
        try:
            fields_by_mint = await asyncio.wait_for(
                S.dex_token_pairs(mints), timeout=PAIR_RESOLUTION_TIMEOUT_S)
            if type(fields_by_mint) is not dict:
                raise ValueError("pair provider returned a non-map response")
        except asyncio.CancelledError:
            self._defer_snapshot(snapshot, now=time.time(),
                                 reason="cancelled")
            raise
        except asyncio.TimeoutError:
            received_at = time.time()
            deferred = self._defer_snapshot(
                snapshot, now=received_at, reason="timeout")
            self.audit.write(
                "radar", "pair-resolution", decision="defer",
                reason="timeout",
                evidence={"timeout_s": PAIR_RESOLUTION_TIMEOUT_S,
                          "mints": len(snapshot)},
            )
            return IncrementalResult(
                attempted=tuple(mints),
                attempted_generations=attempted_generations,
                deferred=deferred)
        except Exception as error:
            received_at = time.time()
            reason = f"{type(error).__name__}: {error}"
            deferred = self._defer_snapshot(
                snapshot, now=received_at, reason=reason)
            self.audit.write(
                "radar", "pair-resolution", decision="defer",
                reason="provider-failure",
                evidence={"mints": len(snapshot), "error": reason[:160]},
            )
            return IncrementalResult(
                attempted=tuple(mints),
                attempted_generations=attempted_generations,
                deferred=deferred)

        received_at = time.time()
        examined: list[str] = []
        changed: list[str] = []
        settle_rows: list[DiscoveryWork] = []
        ack_rows: dict[str, tuple] = {}
        defer_errors: dict[str, str] = {}
        for work in snapshot:
            current = self.discovery_work.current_generation(work)
            fields = fields_by_mint.get(work.mint)
            if type(fields) is not dict:
                fields = {}
            observation = MarketObservation.build(
                source="dex-pairs", received_at=received_at, fields=fields)
            if not observation.has_market_anchor:
                # not an examination: the obligation stays owed
                if current is not None:
                    settle_rows.append(current)
                    defer_errors[work.mint] = "empty-market-row"
                continue
            self._examine_pending_row(
                work, current, observation, received_at,
                examined=examined, changed=changed,
                settle_rows=settle_rows, ack_rows=ack_rows)
        if self.second_resolver_enabled and defer_errors:
            try:
                await self._second_resolve(
                    snapshot, examined=examined, changed=changed,
                    settle_rows=settle_rows, ack_rows=ack_rows,
                    defer_errors=defer_errors)
            except asyncio.CancelledError:
                # cancel never consumes: exactly the Dex path's rule
                self._defer_snapshot(snapshot, now=time.time(),
                                     reason="cancelled")
                raise
            received_at = time.time()
        acknowledged: tuple[str, ...] = ()
        deferred: tuple[str, ...] = ()
        if settle_rows:
            try:
                acknowledged, deferred = self.discovery_work.settle(
                    settle_rows, now=received_at,
                    acknowledgements=list(ack_rows),
                    defer_errors=defer_errors)
            except (OSError, DiscoveryWorkLoadError):
                acknowledged, deferred = (), ()
        for mint in acknowledged:
            work, result = ack_rows[mint]
            self._work_counters_drop(work)
            self.fairness_ledger.count(
                fairness.classify_lane(
                    work.candidate_sources,
                    claim_age_s=received_at - work.first_received_at,
                    retry_after_s=self.retry_after_s), "acknowledged")
            evidence = {"sources": sorted(work.sources),
                        "age_s": round(
                            received_at - work.first_received_at, 1),
                        "market_applied": bool(result.market_applied)}
            if result.rejected_reason:
                evidence["rejected"] = result.rejected_reason
            self.audit.write(
                "radar", "discovery-claim", mint=mint,
                decision="ack", reason="market-row", evidence=evidence,
            )
        result = IncrementalResult(
            attempted=tuple(mints),
            attempted_generations=attempted_generations,
            examined=tuple(examined),
            changed=tuple(changed),
            acknowledged=acknowledged,
            deferred=deferred,
        )
        if self.refresh_stale_pairs:
            result = await self._refresh_stale_pairs(
                now, result, skip=frozenset(mints))
        return result

    def _examine_pending_row(self, work: DiscoveryWork, current,
                             observation: MarketObservation,
                             received_at: float, *, examined: list,
                             changed: list, settle_rows: list,
                             ack_rows: dict) -> None:
        """ONE anchored examination of an inbox row, whichever resolver
        answered: market truth applies through the merge authority, the
        observation generation advances on real change, and the claim is
        staged for ack only while its generation is still the one this
        pass looked at (compare-before-transition)."""
        tok = self.tokens.get(work.mint) or Token(mint=work.mint)
        tok.sources |= set(work.candidate_sources)
        result = apply_market_observation(
            tok, observation, now=received_at,
            conflicts=self.conflict_sink)
        _sync_seen_from_pair_market(tok, self.price_hist)
        self.note_first_seen(tok)
        self.note_graduation(tok)
        self.tokens[work.mint] = tok
        self._pair_served_at[work.mint] = received_at
        examined.append(work.mint)
        fingerprint = self._market_fingerprint(tok)
        if self._obs_fp.get(work.mint) != fingerprint:
            self._obs_fp[work.mint] = fingerprint
            self._obs_gen[work.mint] = \
                self._obs_gen.get(work.mint, 0) + 1
            changed.append(work.mint)
        if current is None:
            row = self.discovery_work.get(work.mint)
            if row is not None:
                self.audit.write(
                    "radar", "discovery-claim", mint=work.mint,
                    decision="retain", reason="newer-nomination",
                    evidence={"sources": sorted(row.sources),
                              "claimed_at": row.first_received_at,
                              "examined_at": work.first_received_at},
                )
            return
        settle_rows.append(current)
        ack_rows[work.mint] = (current, result)

    async def _second_resolve(self, snapshot, *, examined: list,
                              changed: list, settle_rows: list,
                              ack_rows: dict, defer_errors: dict) -> None:
        """Second resolver (2026-09-01): claims DexScreener answered
        empty ``second_resolver_after_attempts`` times running are offered
        to GeckoTerminal's token->pools page, at most
        ``second_resolver_per_epoch`` per epoch, least-tried and oldest
        nomination first, ``second_resolver_max_tries`` misses per claim.
        A hit is an ordinary anchored examination through
        ``_examine_pending_row`` (same ack law); a miss leaves the staged
        ``empty-market-row`` defer exactly as the Dex pass wrote it.

        Rate-aware (2026-09-01): resolver calls come out of a sliding-
        minute bucket (``second_resolver_per_min``); the whole epoch
        yields while the Gecko host is in 429 backoff or the scanner's own
        source schedule shows gecko-lists failing; a Gecko 404 holds the
        mint out for ``SECOND_RESOLVER_404_HOLD_S``. Only transport/429/
        5xx failures and empties are retried up to ``max_tries``."""
        for mint in [m for m in self._second_resolver_tries
                     if self.discovery_work.get(m) is None]:
            del self._second_resolver_tries[mint]   # claim left the inbox
        monotonic_now = self._discovery_now()
        self._prune_second_resolver_404(monotonic_now)
        eligible = []
        for work in snapshot:
            if work.mint not in defer_errors:
                continue
            if work.attempts + 1 < self.second_resolver_after_attempts:
                continue          # attempts counts failures BEFORE this one
            if work.mint in self._second_resolver_404:
                continue          # Gecko said 404 within the hold
            tries = self._second_resolver_tries.get(work.mint, 0)
            if tries >= self.second_resolver_max_tries:
                continue
            eligible.append((tries, work.first_received_at, work.mint, work))
        if not eligible:
            return
        eligible.sort(key=lambda item: item[:3])
        wanted = eligible[:self.second_resolver_per_epoch]
        yield_reason = self._second_resolver_yield_reason(monotonic_now)
        if yield_reason:
            self.discovery_work.note_second_resolver_policy("yielded_backoff")
            self.audit.write(
                "radar", "second-resolve", decision="yield",
                reason=yield_reason,
                evidence={"eligible": len(eligible), "wanted": len(wanted)})
            return
        for tries, _at, mint, work in wanted:
            if not self._second_resolver_bucket.take(self._discovery_now()):
                self.discovery_work.note_second_resolver_policy(
                    "yielded_bucket")
                self.audit.write(
                    "radar", "second-resolve", decision="yield",
                    reason="bucket",
                    evidence={"eligible": len(eligible),
                              "wanted": len(wanted),
                              "per_min": self.second_resolver_per_min})
                break
            self._second_resolver_tries[mint] = tries + 1
            fields: dict = {}
            error = ""
            not_found = False
            try:
                answer = await asyncio.wait_for(
                    S.gecko_token_pools_result(mint),
                    timeout=SECOND_RESOLVER_TIMEOUT_S)
                if type(answer) is not SourceResult:
                    raise ValueError("pool resolver returned a non-result")
                if type(answer.value) is dict:
                    fields = answer.value
                not_found = (answer.outcome is SourceOutcome.EMPTY
                             and answer.error_code == "not-found")
                if not answer.ok:
                    # transient/invalid/rejected: the provider never
                    # decided — audit it as a failure, not as an empty
                    error = (answer.error_code or answer.outcome.value)[:160]
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                error = "timeout"
            except Exception as failure:
                error = f"{type(failure).__name__}: {failure}"[:160]
            received_at = time.time()
            observation = MarketObservation.build(
                source="gecko-pools", received_at=received_at,
                fields=fields)
            hit = observation.has_market_anchor
            self.discovery_work.note_second_resolver(hit=hit)
            evidence = {"sources": sorted(work.sources),
                        "dex_attempts": work.attempts + 1,
                        "gecko_tries": tries + 1,
                        "age_s": round(received_at - work.first_received_at,
                                       1)}
            if error:
                evidence["error"] = error
            if not_found and not hit:
                self._note_second_resolver_404(mint,
                                               now=self._discovery_now())
                self.discovery_work.note_second_resolver_policy(
                    "terminal_404")
                evidence["hold_s"] = SECOND_RESOLVER_404_HOLD_S
            self.audit.write(
                "radar", "second-resolve", mint=mint,
                decision="hit" if hit else "miss",
                reason=("gecko-hit" if hit else
                        "gecko-failure" if error else
                        "gecko-not-found" if not_found else "gecko-empty"),
                evidence=evidence)
            if not hit:
                continue          # the staged defer stands: normal path
            # an examination after all: the staged defer is withdrawn and
            # the row goes through the one ack path
            defer_errors.pop(mint, None)
            settle_rows[:] = [row for row in settle_rows if row.mint != mint]
            current = self.discovery_work.current_generation(work)
            self._examine_pending_row(
                work, current, observation, received_at,
                examined=examined, changed=changed,
                settle_rows=settle_rows, ack_rows=ack_rows)

    def _second_resolver_yield_reason(self, now: float) -> str:
        """Why the resolver must not touch Gecko this epoch, or ''."""
        if S.gecko_backoff_active(now):
            return "gecko-backoff"
        schedule = self._source_schedule
        if schedule is not None:
            clock = schedule.clocks.get(GECKO_LISTS_SOURCE)
            if clock is not None and clock.failures >= 1:
                return "gecko-lists-failing"
        return ""

    def _note_second_resolver_404(self, mint: str, *, now: float) -> None:
        """Hold ``mint`` out of the resolver for the 404 window. The map
        is insertion-ordered by time (a repeat moves the entry to the
        young end) and bounded: past ``SECOND_RESOLVER_404_MAX`` the
        oldest holds are dropped, never the newest."""
        held = self._second_resolver_404
        held.pop(mint, None)
        held[mint] = now
        while len(held) > SECOND_RESOLVER_404_MAX:
            del held[next(iter(held))]

    def _prune_second_resolver_404(self, now: float) -> None:
        held = self._second_resolver_404
        while held:
            mint, at = next(iter(held.items()))
            if now - at < SECOND_RESOLVER_404_HOLD_S:
                break
            del held[mint]

    async def _refresh_stale_pairs(self, now: float,
                                   result: IncrementalResult, *,
                                   skip: frozenset) -> IncrementalResult:
        """Stale-pair refresh (2026-09-01): registry tokens holding a
        trusted Dex/Gecko pair whose stamp is past 0.6 x max_stale_s, that
        would be radar candidates but for freshness, and that this epoch
        did not already serve, are Dex-re-resolved oldest-first, at most
        ``refresh_stale_per_epoch`` per epoch, through the same batch path
        and merge authority as the full scan. Claims stay the inbox's
        business; a miss rotates behind the served stamp instead of
        re-requesting every epoch. No gate, score or clock moves."""
        skip = set(skip) | set(self._epoch_found)
        self._epoch_found = frozenset()              # consumed
        bound = self.refresh_stale_per_epoch
        window = 0.6 * float(getattr(
            getattr(self.cfg, "radar", None), "max_stale_s", 180) or 0.0)
        if bound <= 0 or window <= 0:
            return result
        due: list[tuple[float, str]] = []
        for mint, tok in self.tokens.items():
            seen = float(getattr(tok, "_pair_market_seen_at", 0.0) or 0.0)
            if not seen or now - seen <= window or mint in skip:
                continue
            if now - self._pair_served_at.get(mint, 0.0) <= window:
                continue                             # served recently
            if self.discovery_work.get(mint) is not None:
                continue                             # inbox work, not ours
            _passed, reasons = radar_gate(tok, self.cfg, now)
            if any(reason != "stale-market" for reason in reasons):
                continue                             # freshness is not
                                                     # what blocks it
            due.append((seen, mint))
        due.sort()
        picked = [mint for _seen, mint in due[:bound]]
        if not picked:
            return result
        for mint in picked:
            self._pair_served_at[mint] = now         # rotation on a miss
        try:
            fields_by_mint = await asyncio.wait_for(
                S.dex_token_pairs(picked), timeout=PAIR_RESOLUTION_TIMEOUT_S)
            if type(fields_by_mint) is not dict:
                raise ValueError("pair provider returned a non-map response")
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            self.audit.write(
                "radar", "pair-refresh", decision="defer", reason="timeout",
                evidence={"timeout_s": PAIR_RESOLUTION_TIMEOUT_S,
                          "mints": len(picked)})
            return result
        except Exception as error:
            self.audit.write(
                "radar", "pair-refresh", decision="defer",
                reason="provider-failure",
                evidence={"mints": len(picked),
                          "error": f"{type(error).__name__}: {error}"[:160]})
            return result
        received_at = time.time()
        examined = list(result.examined)
        changed = list(result.changed)
        refreshed: list[str] = []
        for mint in picked:
            tok = self.tokens.get(mint)
            if tok is None:
                continue
            fields = fields_by_mint.get(mint)
            if type(fields) is not dict:
                fields = {}
            observation = MarketObservation.build(
                source="dex-pairs", received_at=received_at, fields=fields)
            if not observation.has_market_anchor:
                continue                             # nothing to apply
            merge = apply_market_observation(
                tok, observation, now=received_at,
                conflicts=self.conflict_sink)
            _sync_seen_from_pair_market(tok, self.price_hist)
            self.note_first_seen(tok)
            self.note_graduation(tok)
            if not merge.market_applied:
                continue                             # refused (downgrade)
            refreshed.append(mint)
            examined.append(mint)
            fingerprint = self._market_fingerprint(tok)
            if self._obs_fp.get(mint) != fingerprint:
                self._obs_fp[mint] = fingerprint
                self._obs_gen[mint] = self._obs_gen.get(mint, 0) + 1
                changed.append(mint)
        self.audit.write(
            "radar", "pair-refresh", decision="refresh", reason="stale-pair",
            evidence={"mints": len(picked), "hits": len(refreshed),
                      "waiting": max(0, len(due) - len(picked))})
        return IncrementalResult(
            attempted=result.attempted,
            attempted_generations=result.attempted_generations,
            examined=tuple(examined),
            changed=tuple(changed),
            acknowledged=result.acknowledged,
            deferred=result.deferred,
            refreshed=tuple(refreshed),
        )

    # ---- category 1B port: source-aware collection (stage 2). Each
    # collector returns normalized rows and RAISES on a parse-failed poll
    # so its clock backs off instead of painting success; token mutation
    # stays with _evaluate_discovery under the merge authority.

    async def _poll_dex_lists(self) -> tuple[PairObservation, ...]:
        """Collect the reconstructible Dex lists without touching tokens."""
        profiles, boosts = await asyncio.gather(
            S.dex_profile_result(), S.dex_boosted_result())
        if not profiles.ok or not boosts.ok:
            raise ValueError("Dex discovery response was not parsed")
        out: list[PairObservation] = [
            PairObservation(mint=mint, sources=frozenset({"profile"}),
                            fields={}, lane="tag", received_at=profiles.received_at)
            for mint in profiles.value or []]
        out.extend(PairObservation(
            mint=mint, sources=frozenset({"boost"}),
            fields={"boosts": amount}, lane="boost", received_at=boosts.received_at)
            for mint, amount in (boosts.value or {}).items())
        return tuple(out)

    async def _poll_gecko_lists(self) -> tuple[PairObservation, ...]:
        """Collect Gecko pair observations without touching tokens."""
        new_pools, trending = await asyncio.gather(
            S.gecko_pools_result("new_pools"),
            S.gecko_pools_result("trending_pools"))
        if not new_pools.ok or not trending.ok:
            raise ValueError("Gecko discovery response was not parsed")
        newp = new_pools.value or {}
        # a mint on BOTH gecko pages resolves by one documented rule: the
        # trending row is merged last and wins; the earlier new-pools
        # sighting keeps the source label (pinned in the claims tests)
        combined = {**newp, **(trending.value or {})}
        return tuple(PairObservation(
            mint=mint,
            sources=frozenset({
                "gecko-new" if mint in newp else "gecko-trend"}),
            fields=dict(fields), lane="gecko",
            received_at=(trending.received_at if mint in (trending.value or {})
                         else new_pools.received_at))
            for mint, fields in combined.items())

    async def _poll_gmgn_lists(self, *, flow: bool,
                               market: bool) -> tuple[PairObservation, ...]:
        """Collect independently due GMGN lanes as normalized rows."""
        gcfg = getattr(self.cfg, "gmgn", None)
        calls = []
        if market:
            calls.append(S.gmgn_market_result(gcfg))
        if flow:
            calls.append(S.gmgn_flow_result(gcfg))
        results = await asyncio.gather(*calls) if calls else ()
        if not all(result.ok for result in results):
            raise ValueError("GMGN discovery response was not parsed")
        field_receipts = {}
        merged = S.merge_gmgn_parts(
            [result.value or {} for result in results],
            part_receipts=[result.received_at for result in results],
            field_receipts=field_receipts)
        return tuple(PairObservation(
            mint=mint,
            sources=frozenset(fields.get("_sources") or {"gmgn"}),
            fields={key: value for key, value in fields.items()
                    if key != "_sources"},
            lane="gmgn",
            received_at=min(result.received_at for result in results
                            if mint in (result.value or {})),
            field_received_at=field_receipts[mint],
        ) for mint, fields in merged.items())

    @staticmethod
    def _merge_gmgn_observations(
            observations) -> tuple[PairObservation, ...]:
        """Re-merge separately collected GMGN lanes so one freshness
        mutation sees the union, exactly like the combined legacy poll."""
        observations = tuple(observations)
        parts = [{observation.mint: {
            "_sources": set(observation.sources), **observation.fields,
        }} for observation in observations]
        field_receipts = {}
        merged = S.merge_gmgn_parts(parts,
            part_receipts=[{observation.mint: {
                key: _field_receipt(key, observation.received_at, observation.field_received_at)
                for key in observation.fields}} for observation in observations],
            field_receipts=field_receipts)
        return tuple(PairObservation(
            mint=mint,
            sources=frozenset(fields.get("_sources") or {"gmgn"}),
            fields={key: value for key, value in fields.items()
                    if key != "_sources"},
            lane="gmgn",
            received_at=min((observation.received_at for observation in observations
                            if observation.mint == mint
                            and observation.received_at is not None), default=None),
            field_received_at=field_receipts[mint],
        ) for mint, fields in merged.items())

    def _evaluate_discovery(
            self, collected,
            found: dict[str, set[str]] | None = None) -> dict[str, set[str]]:
        """Apply collected rows under the scanner's sole mutation
        ownership — every market/freshness write goes through the merge
        authority (1C), exactly as the legacy collection path does."""
        found = found if found is not None else {}
        for item in collected:
            if type(item) is not PairObservation:
                raise TypeError("unknown discovery collection value")
            mint = item.mint
            received_at = item.received_at
            found.setdefault(mint, set()).update(item.sources)
            if item.lane == "tag":
                continue
            if item.lane == "boost":
                if mint in self.tokens:
                    tok = self.tokens[mint]
                    if item.fields['boosts'] >= tok.boosts:
                        write_fields(tok, {'boosts': item.fields['boosts']},
                            source='dex-boosts', received_at=_field_receipt(
                                'boosts', received_at, item.field_received_at),
                            conflicts=self.conflict_sink)
                continue
            if item.lane == "gecko":
                tok = self.tokens.get(mint) or Token(mint=mint)
                apply_market_observation(tok, MarketObservation.build(
                    source=min(item.sources), received_at=received_at if received_at is not None else time.time(),
                    fields=item.fields), conflicts=self.conflict_sink,
                    field_received_at={key: _field_receipt(key, received_at, item.field_received_at)
                                       for key in item.fields})
                self.tokens[mint] = tok
                continue
            if item.lane != "gmgn":
                raise ValueError(
                    f"unknown pair-observation lane: {item.lane}")
            fields = item.fields if isinstance(item.fields, dict) else {}
            tok = self.tokens.get(mint) or Token(mint=mint)
            tok.sources |= set(item.sources)
            sigs = fields.get("gmgn_signal_types") or set()
            if sigs:
                write_union(tok, 'gmgn_signal_types', sigs,
                    source=min(item.sources), received_at=_field_receipt(
                        'gmgn_signal_types', received_at, item.field_received_at))
            all_fields = {
                k: v for k, v in fields.items()
                if k != "gmgn_signal_types"
            }
            # GMGN is a fresh market observation, but not canonical pair
            # authority (same authority split as the legacy path)
            apply_market_observation(
                tok,
                MarketObservation.build(
                    source=min(item.sources), received_at=received_at if received_at is not None else time.time(),
                    fields=all_fields),
                price_hist=self.price_hist,
                conflicts=self.conflict_sink,
                field_received_at={key: _field_receipt(key, received_at, item.field_received_at)
                                   for key in all_fields})
            self.tokens[mint] = tok
            self.audit.write(
                "gmgn", "nomination", mint=mint, decision="nominate",
                reason=",".join(sorted(item.sources)),
                evidence=token_snapshot(tok),
            )
        return found

    def _drain_event_sources(self, found: dict, now: float) -> bool:
        """Drain the one-shot callbacks into the durable inbox BEFORE any
        network await. Returns whether every callback drained cleanly AND
        the batch is durably persisted — a partial drain keeps what it
        got (ownership already transferred) but never paints success."""
        staged: dict[str, dict] = {}
        self._staged_claims = staged
        ok = True

        def add(mint, src):
            found.setdefault(mint, set()).add(src)

        def claim(mint, src):
            if not isinstance(mint, str) or not mint:
                return
            self._claim_into_work(mint, src, now, staged, add)

        callbacks = (
            (self.launch_recheck, "launch-recheck"),
            (self.x_wave, "x-wave"),
            (self.x_first, "x-first"),
            (self.ag_nominate, "ag-alert"),
        )
        for callback, source in callbacks:
            if callback is None:
                continue
            try:
                for mint in callback():
                    claim(mint, source)
            except Exception:
                ok = False
        if self.foreign_births is not None:
            try:
                for mint, venue in self.foreign_births():
                    claim(mint, f"birth:{venue}")
            except Exception:
                ok = False
        # gap-recovery nominations (category 1D) ride the same drain: the
        # SAME durable inbox, their own pumpportal-backfill:* provenance
        if self.recovered_nominations is not None:
            try:
                for mint, src in self.recovered_nominations():
                    claim(mint, src)
            except Exception:
                ok = False
        self._flush_staged_claims(staged, now)
        if self.discovery_work.mutation_locked:
            ok = False          # ownership not durable yet: not a success
        else:
            self._ack_event_sources()
        return ok

    def _ack_event_sources(self) -> None:
        """Release the producers' copies ONLY once the inbox batch is
        durable (1B, 2026-09-10). On a failed inbox write nobody is
        acked: AG keeps its disk cursor before the batch, KOL keeps the
        wave in its snapshot, and a fresh producer replays the work once
        (bounded by their own age guards)."""
        for ack in (self.x_wave_ack, self.ag_ack, self.recovered_ack):
            if ack is None:
                continue
            try:
                ack()
            except Exception:
                pass            # an ack failure only delays the release

    async def _discover_source_aware(self) -> dict[str, set[str]]:
        """Collect only DUE sources on the monotonic clocks, evaluate them
        under one mutation owner, and offer the active inbox alongside."""
        monotonic_now = self._discovery_now()
        due = set(self._source_schedule.due(monotonic_now))
        wall_now = time.time()
        found: dict[str, set[str]] = {}
        self._sync_discovery_work()
        locked = self.discovery_work.mutation_locked
        if not locked:
            self._expire_discovery_work(wall_now)
            self._readmit_parked_work(wall_now)
        for mint, work in self.discovery_work.snapshot().items():
            if work.parked or not work.candidate_sources:
                continue          # parked: owed, not offered; pure
                                  # evidence: provenance, never work
            if work.next_attempt_at > wall_now:
                continue          # #15 (2026-09-21): in backoff — owed,
                                  # retried when due, not every 30 s
            found.setdefault(mint, set()).update(work.candidate_sources)

        if "event-drains" in due:
            self._source_schedule.note_attempt("event-drains", monotonic_now)
            drained_ok = False
            # P3 (2026-09-10): a PERSISTENCE lock (dirty / failed write)
            # no longer skips the drain — the store retains every row in
            # memory (K1), audits each coin, and rewrites all of them on
            # the first good write; skipping left the producers' bounded
            # RAM buffers to overflow in silence. A LOAD lock is different:
            # the store refuses everything, so the producers keep their
            # copies (back-pressure; their overflow is audited per coin).
            if not self.discovery_work.load_locked:
                available = (self.discovery_work.max_items
                             - self.discovery_work.pending_count)
                if available >= min(EVENT_DRAIN_RESERVATION,
                                    self.discovery_work.candidate_reserve):
                    # Ownership transfers are durable before any provider
                    # coroutine reaches its first await; a full inbox
                    # leaves the callbacks unconsumed for a later drain.
                    if locked:
                        self.drained_while_locked_total += 1
                    drained_ok = self._drain_event_sources(found, wall_now)
            if drained_ok:
                self._source_schedule.note_success(
                    "event-drains", self._discovery_now())
            else:
                self._source_schedule.note_failure(
                    "event-drains", self._discovery_now())

        if "full-reexamine" in due:
            self._source_schedule.note_attempt("full-reexamine",
                                               monotonic_now)
            try:
                full = tuple(PairObservation(
                    mint=mint, sources=frozenset({f"v2:{reason}"}),
                    fields={}, lane="tag")
                    for mint, reason in self.v2hot.mints().items())
                self._evaluate_discovery(full, found)
            except Exception:
                self._source_schedule.note_failure(
                    "full-reexamine", self._discovery_now())
            else:
                self._source_schedule.note_success(
                    "full-reexamine", self._discovery_now())

        jobs: list[tuple[tuple[str, ...], object]] = []
        if "dex-lists" in due:
            self._source_schedule.note_attempt("dex-lists", monotonic_now)
            jobs.append((("dex-lists",), self._poll_dex_lists()))
        if "gecko-lists" in due:
            self._source_schedule.note_attempt("gecko-lists", monotonic_now)
            jobs.append((("gecko-lists",), self._poll_gecko_lists()))
        if "gmgn-market" in due:
            self._source_schedule.note_attempt("gmgn-market", monotonic_now)
            jobs.append((("gmgn-market",), self._poll_gmgn_lists(
                flow=False, market=True)))
        if "gmgn-flow" in due:
            self._source_schedule.note_attempt("gmgn-flow", monotonic_now)
            jobs.append((("gmgn-flow",), self._poll_gmgn_lists(
                flow=True, market=False)))

        if not jobs:
            return found

        async def timed(job):
            try:
                result = await job
            except asyncio.CancelledError:
                raise
            except Exception as error:
                return False, error, self._discovery_now()
            return True, result, self._discovery_now()

        try:
            results = await asyncio.gather(
                *(timed(job) for _names, job in jobs))
        except asyncio.CancelledError:
            failed_at = self._discovery_now()
            for names, _job in jobs:
                for name in names:
                    self._source_schedule.note_failure(name, failed_at)
            raise
        gmgn_observations: list[PairObservation] = []
        gmgn_successes: list[tuple[str, float]] = []
        for (names, _job), outcome in zip(jobs, results):
            succeeded, result, completed_at = outcome
            if not succeeded:
                for name in names:
                    self._source_schedule.note_failure(name, completed_at)
                continue
            if names[0].startswith("gmgn-"):
                if not all(type(item) is PairObservation
                           and item.lane == "gmgn" for item in result):
                    for name in names:
                        self._source_schedule.note_failure(name,
                                                           completed_at)
                    continue
                gmgn_observations.extend(result)
                gmgn_successes.extend(
                    (name, completed_at) for name in names)
                continue
            try:
                self._evaluate_discovery(result, found)
            except (TypeError, ValueError, AttributeError):
                for name in names:
                    self._source_schedule.note_failure(name, completed_at)
                continue
            for name in names:
                self._source_schedule.note_success(name, completed_at)
        if gmgn_successes:
            # both GMGN lanes merge before ONE freshness mutation, exactly
            # like the combined legacy poll
            try:
                merged = self._merge_gmgn_observations(gmgn_observations)
                self._evaluate_discovery(merged, found)
            except (TypeError, ValueError, AttributeError):
                failed_at = self._discovery_now()
                for name, _completed_at in gmgn_successes:
                    self._source_schedule.note_failure(name, failed_at)
            else:
                for name, completed_at in gmgn_successes:
                    self._source_schedule.note_success(name, completed_at)
        return found

    async def _discover(self) -> dict[str, set[str]]:
        """mint -> which feeds surfaced it (source overlap is itself a signal)."""
        if self.source_aware:
            return await self._discover_source_aware()
        # pump.fun's HTTP list is Cloudflare-dead (1,909 errors/day, 0 mints
        # measured 07-21) — creates arrive via the PumpPortal WS instead
        async def receive(call):
            value = await call
            return value, time.time()

        profile_result, boost_result, new_result, trend_result, gmgn_result = await asyncio.gather(
            receive(S.dex_profile_mints()), receive(S.dex_boosted_mints()),
            receive(S.gecko_pools("new_pools")), receive(S.gecko_pools("trending_pools")),
            receive(S.gmgn_market_tokens(getattr(self.cfg, "gmgn", None))),
        )
        profiles, _profiles_at = profile_result
        boosts, boosts_at = boost_result
        newp, newp_at = new_result
        trend, trend_at = trend_result
        gmgn, gmgn_at = gmgn_result
        found: dict[str, set[str]] = {}

        def add(mint, src):
            found.setdefault(mint, set()).add(src)

        now = time.time()
        if self.inbox_enabled:
            self._expire_discovery_work(now)
            # parked one-shots re-admit as their source's active count
            # drains (FIX-5): oldest first, each scan, before the merge
            self._readmit_parked_work(now)
            for mint, work in self.discovery_work.snapshot().items():
                if work.parked or not work.candidate_sources:
                    continue          # parked: owed, not offered; pure
                                      # evidence: provenance, never work
                if work.next_attempt_at > now:
                    continue          # #15: in backoff, not due yet
                found.setdefault(mint, set()).update(work.candidate_sources)
            staged: dict[str, dict] = {}
            self._staged_claims = staged
        else:
            for mint, claim in list(self._discovery_claims.items()):
                if now - claim["claimed_at"] <= PRUNE_AFTER_S:
                    continue
                self._drop_claim(mint)
                self.audit.write(
                    "radar", "discovery-claim", mint=mint,
                    decision="expire", reason="nomination-aged-out",
                    evidence={"sources": sorted(claim["sources"]),
                              "age_s": round(now - claim["claimed_at"], 1)},
                )

            # parked one-shots re-admit as their source's active count
            # drains (FIX-5): oldest first, each scan, before the merge
            # below — and with enforcement off there is no cap, so
            # everything activates
            for at_mint in sorted(
                    (claim["claimed_at"], mint) for mint, claim
                    in self._discovery_claims.items()
                    if claim.get("deferred")):
                mint = at_mint[1]
                claim = self._discovery_claims[mint]
                if (self.fairness_enabled and self.source_claim_max
                        and not any(
                            self._claims_by_source.get(source, 0)
                            < self.source_claim_max
                            for source in claim["sources"])):
                    continue                  # still parked under pressure
                claim.pop("deferred", None)
                for source in claim["sources"]:
                    self._claims_by_source[source] = \
                        self._claims_by_source.get(source, 0) + 1
                self._claims_dirty = True
                self.audit.write(
                    "radar", "discovery-claim", mint=mint,
                    decision="admit", reason="source-cap-drained",
                    evidence={"sources": sorted(claim["sources"]),
                              "parked_s": round(
                                  now - claim["claimed_at"], 1)},
                )

            for mint, claim in self._discovery_claims.items():
                if claim.get("deferred"):
                    continue                  # parked: owed, not offered
                found.setdefault(mint, set()).update(claim["sources"])

        def claim(mint, src):
            # Provider callbacks are external-input boundaries. Empty/non-text
            # mints are terminally invalid, not retryable Dex requests.
            if not isinstance(mint, str) or not mint:
                return
            if self.inbox_enabled:
                self._claim_into_work(mint, src, now, staged, add)
                return
            pending = self._discovery_claims.get(mint)
            if pending is None:
                verdict = self._admit_new_claim(mint, src, now)
                if verdict == "refuse":
                    return
                pending = {"sources": set(), "claimed_at": now}
                if verdict == "defer":
                    pending["deferred"] = True
                self._discovery_claims[mint] = pending
                self._claims_dirty = True
            before = len(pending["sources"])
            pending["sources"].add(src)
            if len(pending["sources"]) != before:
                self._claims_dirty = True
                if not pending.get("deferred"):
                    self._claims_by_source[src] = \
                        self._claims_by_source.get(src, 0) + 1
            if pending.get("deferred"):
                return             # parked (FIX-5): owed, not offered yet
            add(mint, src)

        for m in profiles:
            add(m, "profile")
        for m, amt in boosts.items():
            add(m, "boost")
            if m in self.tokens and amt >= self.tokens[m].boosts:
                write_fields(self.tokens[m], {'boosts': amt}, source='dex-boosts',
                    received_at=boosts_at, conflicts=self.conflict_sink)
        for m, fields in {**newp, **trend}.items():
            # a mint on BOTH gecko pages resolves by one documented rule:
            # the trending row is merged last and wins; the earlier new-pools
            # sighting keeps the source label (pinned in the claims tests)
            add(m, "gecko-new" if m in newp else "gecko-trend")
            tok = self.tokens.get(m) or Token(mint=m)
            apply_market_observation(tok, MarketObservation.build(
                source="gecko-new" if m in newp else "gecko-trend",
                received_at=trend_at if m in trend else newp_at, fields=fields),
                conflicts=self.conflict_sink)
            self.tokens[m] = tok
        # seam #2: Token Book ignitions (CTO/KOL/FDV/overlap re-promotions)
        # re-enter discovery; the normal radar-gate/safety pipeline judges them
        for m, why in self.v2hot.mints().items():
            add(m, f"v2:{why}")
        # launch lane hand-back: births that showed life get ONE more look
        # after the 10-min watch window (the "ignites in dead air" class)
        if self.launch_recheck is not None:
            try:
                for m in self.launch_recheck():
                    claim(m, "launch-recheck")
            except Exception:
                pass
        # X firehose: a coin named by 2+ distinct tracked handles inside 30
        # minutes enters discovery (was 90k rows/day feeding nothing)
        if self.x_wave is not None:
            try:
                for m in self.x_wave():
                    claim(m, "x-wave")
            except Exception:
                pass
        # exp 5 x-first: a single fresh KOL call, zero tracked-wallet
        # prints, coin unknown to the radar -> ONE forced full look; every
        # gate judges normally (record-only beyond the look itself)
        if self.x_first is not None:
            try:
                for m in self.x_first():
                    claim(m, "x-first")
            except Exception:
                pass
        # AG curated alerts (Tier 1 "eyes"): the pick enters discovery and
        # every existing gate judges it — nomination is not permission
        if self.ag_nominate is not None:
            try:
                for m in self.ag_nominate():
                    claim(m, "ag-alert")
            except Exception:
                pass
        # foreign-launchpad births (bonk/moonshot/... ride PumpPortal's
        # free stream): radar-visible from birth, judged by the same gates.
        # The pump-only launch lane never touches them.
        if self.foreign_births is not None:
            try:
                for m, venue in self.foreign_births():
                    claim(m, f"birth:{venue}")
            except Exception:
                pass
        # gap-recovery nominations (category 1D): births/migrations replayed
        # from bounded program history after a feed outage enter the SAME
        # durable inbox with their own provenance (pumpportal-backfill:*) —
        # nomination is not permission, every gate still judges them.
        if self.recovered_nominations is not None:
            try:
                for m, src in self.recovered_nominations():
                    claim(m, src)
            except Exception:
                pass
        # Claims are durable before any later provider parsing or pair fetch
        # can fail/cancel the scan.
        if self.inbox_enabled:
            self._flush_staged_claims(staged, now)
            if not self.discovery_work.mutation_locked:
                self._ack_event_sources()
        else:
            self._save_discovery_claims()
            if not self._claims_dirty:
                self._ack_event_sources()
        for m, fields in gmgn.items():
            if not isinstance(fields, dict):
                fields = {}          # a malformed provider row degrades to
                                     # provenance only — it must not abort
                                     # the whole scan (dex-path rule)
            srcs = set(fields.get("_sources") or {"gmgn"})
            for src in srcs:
                add(m, src)
            tok = self.tokens.get(m) or Token(mint=m)
            tok.sources |= srcs
            sigs = fields.get("gmgn_signal_types") or set()
            if sigs:
                write_union(tok, 'gmgn_signal_types', sigs,
                    source=min(srcs), received_at=gmgn_at)
            all_fields = {
                k: v for k, v in fields.items()
                if k not in ("_sources", "gmgn_signal_types")
            }
            # GMGN is a fresh market observation, but not canonical pair
            # authority: the merge authority refreshes seen_at on an anchored
            # apply yet never grants pair trust, so the Dex batch below can
            # still replace its stale/wrong pool without downgrade
            # protection.
            apply_market_observation(
                tok,
                MarketObservation.build(
                    source=min(srcs), received_at=gmgn_at,
                    fields=all_fields),
                price_hist=self.price_hist,
                conflicts=self.conflict_sink)
            self.tokens[m] = tok
            self.audit.write(
                "gmgn", "nomination",
                mint=m,
                decision="nominate",
                reason=",".join(sorted(srcs)),
                evidence=token_snapshot(tok),
            )
        return found

    def _radar_ok(self, tok: Token, now: float | None = None) -> bool:
        passed, _reasons = radar_gate(tok, self.cfg, now)
        return passed

    @staticmethod
    def _market_fingerprint(tok: Token) -> tuple:
        """EVERYTHING the ranked strategy lanes read, timestamps excluded:
        an identical provider re-serve fingerprints identically; a real
        market move, verdict/phase flip, enrichment finding or flow
        trigger does not.

        F1 TRAP (validator 2026-08-29): this tuple is the strategy
        dedupe's ENTIRE eyesight. The original version omitted
        enrichment-derived fields, so an identical re-serve plus
        tape_organic None->71 left changed_mints empty and the dedupe
        skipped the token the very scan its fresh-green gate
        (score.organic_unknown_passes false) opened. Any NEW field a
        strategy lane starts reading MUST be added here, or the dedupe
        goes blind to its changes.

        The field list is the audited read-set of trader.py's five lanes
        plus scan_cycle's triggers (audit 2026-08-29):
        - market truth (all lanes, sizing, radar triggers): pair_address,
          dex, price_usd, liquidity_usd, market_cap_usd, fdv, vol_m5,
          vol_h1, buys_m5, sells_m5, chg_m5/h1/h24;
        - verdicts and structure: verdict (every lane), phase
          (accum/re-look veto + scan_cycle trigger), shakeout
          (fresh-green dip veto), confluence (accum/re-look stack; set by
          app-side annotate, so a flip lands one scan later), symbol
          (fresh-green ticker cooldown), graduated_at (fresh-green
          graduation-age mode);
        - enrichment findings: tape_organic (fresh-green unknown gate +
          smart-inflow/whale-fomo/re-look organics), roundtrip_pct
          (every lane's honeypot bar), safety (require_safety),
          mint_renounced/freeze_renounced (re-look/accum authority bar);
        - flow: inflow_proven ITEMS — identities and usd values, the
          entry reason names the wallets and the alert sums the money —
          inflow_promising (inflow-lite quorum), large_buyers,
          whale_net_sol, flow_breadth, whale_buy (whale-fomo + triggers).

        Deliberately excluded: score/momentum/trend (velocity decays
        move them every scan by construction; their gate-bearing inputs
        are all fingerprinted above) and trader-side state such as
        insiderflow/regime/cooldowns (consulted at evaluation time, not
        token observations). Age crossing a maximum by wall clock alone
        is also not a change — time-only aging can only ADD a refusal.
        """
        return (
            tok.pair_address, tok.dex, tok.price_usd, tok.liquidity_usd,
            tok.market_cap_usd, tok.fdv, tok.vol_m5, tok.vol_h1,
            tok.buys_m5, tok.sells_m5, tok.chg_m5, tok.chg_h1, tok.chg_h24,
            tok.verdict, tok.phase, tok.shakeout, tok.confluence,
            tok.symbol, tok.graduated_at,
            tok.tape_organic, tok.roundtrip_pct, tok.safety,
            tok.mint_renounced, tok.freeze_renounced,
            tuple(sorted(tok.inflow_proven.items())), tok.inflow_promising,
            tok.large_buyers, tok.whale_net_sol, tok.flow_breadth,
            tok.whale_buy,
        )

    def observation_generation(self, mint: str) -> int:
        return self._obs_gen.get(mint, 0)

    def _reexamine_candidates(self, now: float) -> list:
        """Rejected mints that now show a big day-move earn one forced full
        enrichment (per TTL) — the pre-enrichment reject was made on a stale
        snapshot; a +500% coin's real fields likely pass the gate honestly
        once refreshed. Small movers stay rejected."""
        pct = float(getattr(self.cfg.radar, "re_examine_day_pct", 0) or 0)
        if pct <= 0:
            return []
        ttl = float(getattr(self.cfg.radar, "re_examine_ttl_h", 6)) * 3600
        out = []
        for tok in self.tokens.values():
            if self._radar_ok(tok, now):
                continue                       # already a candidate
            if (tok.chg_h24 or 0) < pct:
                continue                       # not a big enough day-move
            if now - self._reexamined.get(tok.mint, 0.0) < ttl:
                continue                       # re-looked recently — no thrash
            self._reexamined[tok.mint] = now
            self._reex_dirty = True
            self.audit.write("radar", "re-examine", mint=tok.mint,
                             decision="re-examine", reason="big-day-move",
                             evidence={"chg_h24": tok.chg_h24,
                                       "token": token_snapshot(tok)})
            out.append(tok)
        return out

    def _save_reexamine(self):
        """Atomic tmp+rename; prunes >48h so the file stays tiny."""
        if not self._reex_dirty:
            return
        self._reex_dirty = False
        cutoff = time.time() - REEXAMINE_KEEP_S
        self._reexamined = {m: t for m, t in self._reexamined.items()
                            if t > cutoff}
        try:
            os.makedirs(os.path.dirname(self._reex_path) or ".",
                        exist_ok=True)
            tmp = self._reex_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._reexamined, f)
            os.replace(tmp, self._reex_path)
        except OSError:
            pass                # never blocks a scan

    def note_first_seen(self, tok: Token):
        """Anchor the first price ever seen for a mint and stamp it on the
        token before scoring (safety.score reads tok.first_seen_price)."""
        if tok.price_usd and tok.mint not in self.first_seen_price:
            self.first_seen_price[tok.mint] = tok.price_usd
            self._first_seen_dirty = True
        tok.first_seen_price = self.first_seen_price.get(tok.mint)

    def note_graduation(self, tok: Token):
        """Reconcile the token's graduation stamp with the persisted store.

        Three directions, first match wins:
        - token carries a live-observed flip -> bank it (restart insurance);
        - store knows a stamp the fresh token object lost -> restore it
          (the flip is unobservable after a restart: prev_dex starts empty);
        - first sight is already a YOUNG graduated pool -> the pool's own
          created stamp IS the graduation (covers coins that graduated while
          the daemon was down). Old pools keep birth-age semantics — a fresh
          parasite pool on a month-old coin must never re-arm the gate.
        """
        stamp = self.graduations.get(tok.mint, 0.0)
        if tok.graduated_at:
            if not stamp:
                self.graduations[tok.mint] = tok.graduated_at
                self._grad_dirty = True
            return
        if stamp:
            tok.graduated_at = stamp
            return
        if tok.dex and not is_curve_dex(tok.dex) and tok.pair_created_ms:
            now = time.time()
            created = tok.pair_created_ms / 1000
            if 0 < now - created < GRAD_FIRST_SIGHT_MAX_S:
                write_fields(tok, {'graduated_at': created},
                             source='local', received_at=now, now=now)
                self.graduations[tok.mint] = created
                self._grad_dirty = True

    def _save_graduations(self):
        """Atomic tmp+rename; prunes >48h stamps so the file stays tiny."""
        if not self._grad_dirty:
            return
        self._grad_dirty = False
        cutoff = time.time() - GRAD_KEEP_S
        self.graduations = {m: t for m, t in self.graduations.items()
                            if t > cutoff}
        try:
            os.makedirs(os.path.dirname(self._grad_path) or ".",
                        exist_ok=True)
            tmp = self._grad_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.graduations, f)
            os.replace(tmp, self._grad_path)
        except OSError:
            pass                # stamp persistence never blocks a scan

    def _save_first_seen(self):
        """Atomic tmp+rename, same rule as trader state: a crash mid-write
        must never leave a half-JSON anchor file behind."""
        if not self._first_seen_dirty or self.read_only:
            return
        self._first_seen_dirty = False
        try:
            os.makedirs(os.path.dirname(self._first_seen_path) or ".",
                        exist_ok=True)
            tmp = self._first_seen_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.first_seen_price, f)
            os.replace(tmp, self._first_seen_path)
        except OSError:
            pass                # anchor persistence never blocks a scan

    def _ack_discovery_claim(self, mint: str, *, examined_at: float | None,
                             now: float, result: MergeResult | None = None
                             ) -> bool:
        """Acknowledge one durable nomination after a genuine examination.

        Compare-before-transition (category 1C): the caller passes the
        claim generation (its ``claimed_at``) captured when the examination
        BEGAN. If a newer nomination replaced the row while the provider
        request was in flight, the newer row is retained — this examination
        answered only the older claim. The audit receipt carries what the
        examination concluded, a rejected pair downgrade included.
        """
        claim = self._discovery_claims.get(mint)
        if claim is None:
            return False
        if examined_at is None or claim["claimed_at"] > examined_at:
            self.audit.write(
                "radar", "discovery-claim", mint=mint,
                decision="retain", reason="newer-nomination",
                evidence={"sources": sorted(claim["sources"]),
                          "claimed_at": claim["claimed_at"],
                          "examined_at": examined_at},
            )
            return False
        self._drop_claim(mint)
        self.fairness_ledger.count(
            fairness.classify_lane(
                claim["sources"],
                claim_age_s=now - claim["claimed_at"],
                retry_after_s=self.retry_after_s), "acknowledged")
        evidence = {"sources": sorted(claim["sources"]),
                    "age_s": round(now - claim["claimed_at"], 1),
                    "market_applied": (bool(result.market_applied)
                                       if result is not None else True)}
        if result is not None and result.rejected_reason:
            evidence["rejected"] = result.rejected_reason
        self.audit.write(
            "radar", "discovery-claim", mint=mint,
            decision="ack", reason="market-row", evidence=evidence,
        )
        return True

    def _pair_work_rows(self, found: dict, now: float) -> list:
        """One schedulable row per found mint: lane from actual state plus
        normalized source kinds, age from the durable claim (or first
        sighting), rotation via least-recently-served order so a bounded
        batch cannot pin the same lane head forever."""
        rows = []
        for mint, srcs in found.items():
            held = False
            if self.held_check is not None:
                try:
                    held = bool(self.held_check(mint))
                except Exception:
                    held = False
            claim = self._registry_claim_row(mint)
            claim_age = (now - claim[1]) if claim else None
            if claim is not None:
                first = float(claim[1])
            else:
                tok = self.tokens.get(mint)
                first = float(tok.first_seen) if tok is not None else now
            rows.append(fairness.DiscoveryWorkRow(
                mint=mint,
                lane=fairness.classify_lane(
                    srcs, held=held, claim_age_s=claim_age,
                    retry_after_s=self.retry_after_s),
                first_received_at=first,
                reconstructible=fairness.is_reconstructible(srcs),
                order_key=(self._pair_served_at.get(mint, 0.0), first),
            ))
        return rows

    def _fair_enrichment_seats(self, candidates: list, reexamine: list,
                               now: float, receipts: dict) -> list:
        """Allocate the EXISTING enrich_top_n seats across eligible lanes.

        Eligibility precedes selection: only radar-passing candidates (or
        this scan's re-examinations) may take a seat — a durable claim
        with no market facts cannot buy examination it has no evidence
        for, and a seat is examination, never approval. Background rows
        keep ordinary radar order inside their lane (score rank as the
        selector's order_key); service lanes serve oldest-first. Each
        selected token gets an audit-only EnrichmentReceipt; the enricher
        never learns source weights."""
        seats = max(0, int(self.cfg.enrich_top_n))
        if seats <= 0:
            return []
        rows: list = []
        by_mint: dict[str, Token] = {}
        reexamine_mints = {t.mint for t in reexamine}
        pool = list(candidates)
        pool += [t for t in reexamine
                 if t.mint not in {c.mint for c in candidates}]
        for rank, tok in enumerate(pool):
            held = False
            if self.held_check is not None:
                try:
                    held = bool(self.held_check(tok.mint))
                except Exception:
                    held = False
            claim = self._registry_claim_row(tok.mint)
            claim_age = (now - claim[1]) if claim else None
            lane = fairness.classify_lane(
                tok.sources, held=held,
                reexamine=tok.mint in reexamine_mints,
                claim_age_s=claim_age, retry_after_s=self.retry_after_s)
            first = (float(claim[1]) if claim
                     else float(tok.first_seen))
            rows.append(fairness.DiscoveryWorkRow(
                mint=tok.mint, lane=lane, first_received_at=first,
                reconstructible=fairness.is_reconstructible(tok.sources),
                order_key=((rank,) if lane is fairness.DiscoveryLane
                           .BACKGROUND else ()),
            ))
            by_mint[tok.mint] = tok
        picked = self.fair_enrich_selector.select(rows, seats, now)
        top: list[Token] = []
        seat_lanes: dict[str, int] = {}
        for row in picked:
            tok = by_mint[row.mint]
            if tok.mint in reexamine_mints and tok not in candidates:
                safety.score(tok, self.cfg)   # score before enrichment
            served = (row.served_lane or row.lane).value
            receipts[tok.mint] = fairness.EnrichmentReceipt(
                lane=served, selected_at=now,
                budget_epoch=self.scans + 1,
                origin_lane=row.lane.value)   # FIX-6: both attributions
            seat_lanes[served] = seat_lanes.get(served, 0) + 1
            top.append(tok)
        self.last_enrich_seats = dict(seat_lanes)
        if top:
            self.audit.write(
                "radar", "enrich-seats", decision="select",
                reason="fairness",
                evidence={"epoch": self.scans + 1, "seats": seats,
                          "used": len(top), "lanes": seat_lanes},
            )
        return top

    def _lane_backlog_stats(self, pair_rows: list, now: float) -> dict:
        """Per-lane queued/due/oldest-wait truth for this scan's work."""
        stats = {lane: {"queued": 0, "due": 0, "oldest_wait_s": None}
                 for lane in fairness.LANE_ORDER}
        for row in pair_rows:
            entry = stats[row.lane]
            entry["queued"] += 1
            if row.next_attempt_at <= now:
                entry["due"] += 1
            wait = max(0.0, now - max(row.first_received_at,
                                      self._pair_served_at.get(row.mint,
                                                               0.0)))
            if entry["oldest_wait_s"] is None \
                    or wait > entry["oldest_wait_s"]:
                entry["oldest_wait_s"] = round(wait, 1)
        return stats

    def _save_fairness_snapshot(self, now: float) -> None:
        """Land the lane truth in a file the passive pulse can read —
        shadow mode included, so 24h of projections exist BEFORE anyone
        flips the one enforcement flag. Atomic tmp+rename; a failed write
        never blocks a scan."""
        if self.read_only:
            return                  # F3.1: the daemon's file, not a viewer's
        interval = float(getattr(self.cfg, "scan_interval_s", 45) or 45)
        slack = max(1, int(getattr(getattr(self.cfg, "discovery", None),
                                   "pulse_slack_scans", 10) or 10))
        lanes = {}
        backlog = getattr(self, "_pair_lane_stats", None) or {}
        for lane in fairness.LANE_ORDER:
            counters = self.fairness_ledger.counters[lane]
            p50, p95 = self.fairness_ledger.delay_percentiles(lane)
            entry = dict(backlog.get(lane) or {
                "queued": 0, "due": 0, "oldest_wait_s": None})
            entry.update({
                "selected": counters["selected"],
                "acknowledged": counters["acknowledged"],
                "deferred": counters["deferred"],
                "refused": counters["refused"],
                "shed": counters["shed"],
                "promoted_in": counters["promoted_in"],
                "promoted_out": counters["promoted_out"],
                "delay_p50_s": p50,
                "delay_p95_s": p95,
                "service_bound_s": round(
                    self.fair_selector.service_bound_s(
                        lane, interval, slack), 1),
            })
            lanes[lane.value] = entry
        payload = {
            "v": 1,
            "generated_at": now,
            "enforced": self.fairness_enabled,
            "scan_interval_s": interval,
            "pair_batch": self.pair_batch,
            "seats": int(getattr(self.cfg, "enrich_top_n", 0) or 0),
            "seat_lanes": dict(self.last_enrich_seats),
            "changed": len(self.changed_mints),
            "lanes": lanes,
        }
        path = os.path.join(getattr(self.cfg, "data_dir", "data"),
                            "discovery-fairness.json")
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, separators=(",", ":"))
            os.replace(tmp, path)
        except OSError:
            pass                # telemetry never blocks a scan

    async def scan(self) -> list[Token]:
        t0 = time.time()
        found = await self._discover()

        # the claim generations this scan is about to examine: an ack later
        # must only consume the row it actually looked at (a nomination that
        # lands while the pair request is in flight stays owed)
        if self.inbox_enabled:
            examined_works = self.discovery_work.snapshot()
            examined_claims: dict[str, float] = {}
            staged_acks: dict[str, tuple] = {}
            staged_defers: dict[str, tuple] = {}
        else:
            examined_claims = {
                mint: claim["claimed_at"]
                for mint, claim in self._discovery_claims.items()}

        # category 1E: the fairness selector allocates the pair-resolution
        # batch across lanes. Enforcement off = legacy (everything found is
        # examined) while the selection is still computed as the shadow
        # projection; enforcement on serves the selected batch and DEFERS
        # the rest — deferral is bookkept, never a drop: list rows
        # re-nominate next poll and durable claims stay owed.
        sel_now = time.time()
        resolve = list(found)
        pair_rows = self._pair_work_rows(found, sel_now)
        self._pair_lane_stats = self._lane_backlog_stats(pair_rows, sel_now)

        def _wait(row):
            # service latency truth: time since last actually served (or
            # since first sighting, never negative)
            return max(0.0, sel_now - max(row.first_received_at,
                                          self._pair_served_at.get(
                                              row.mint, 0.0)))

        picked = self.fair_selector.select(pair_rows, self.pair_batch,
                                           sel_now)
        if self.fairness_enabled:
            # FIX-6 dual attribution: service lands on the lane that
            # actually SERVED the row; the origin stays visible through
            # promoted_out/promoted_in. Backlog (queued/oldest) and
            # deferral remain origin-attributed — they happened there.
            for row in picked:
                served = row.served_lane or row.lane
                self.fairness_ledger.count(served, "selected")
                self.fairness_ledger.note_delay(served, _wait(row))
                if served is not row.lane:
                    self.fairness_ledger.count(row.lane, "promoted_out")
                    self.fairness_ledger.count(served, "promoted_in")
            if len(resolve) > len(picked):
                keep = {row.mint for row in picked}
                for row in pair_rows:
                    if row.mint not in keep:
                        self.fairness_ledger.count(row.lane, "deferred")
                resolve = [row.mint for row in picked]
        for mint in resolve:
            self._pair_served_at[mint] = sel_now

        # DexScreener pair data for the mints served this round
        defer_reason = "empty-market-row"
        try:
            fields_by_mint = await asyncio.wait_for(
                S.dex_token_pairs(resolve),
                timeout=PAIR_RESOLUTION_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            fields_by_mint = {}
            defer_reason = "timeout"
            self.audit.write(
                "radar", "pair-resolution", decision="defer",
                reason="timeout",
                evidence={"timeout_s": PAIR_RESOLUTION_TIMEOUT_S,
                          "mints": len(resolve),
                          "pending_claims": self._registry_pending()},
            )
        now = time.time()
        served = set(resolve)
        for mint, srcs in found.items():
            tok = self.tokens.get(mint) or Token(mint=mint)
            tok.sources |= srcs
            fields = fields_by_mint.get(mint) or {}
            observation = MarketObservation.build(
                source="dex-pairs", received_at=now, fields=fields)
            result = apply_market_observation(tok, observation, now=now,
                                              conflicts=self.conflict_sink)
            _sync_seen_from_pair_market(tok, self.price_hist)
            if observation.has_market_anchor:
                if self.inbox_enabled:
                    self._stage_work_ack(mint, examined_works.get(mint),
                                         staged_acks, result)
                else:
                    self._ack_discovery_claim(
                        mint, examined_at=examined_claims.get(mint),
                        now=now, result=result)
            elif self.inbox_enabled and mint in served:
                # #15 (2026-09-21): an inbox row this epoch asked about
                # and got no usable market row for stays owed — under the
                # SAME bounded backoff the incremental path applies, so
                # the next full epoch does not ask again 30 s later. A
                # row the selector did not serve is untouched.
                self._stage_work_defer(mint, examined_works.get(mint),
                                       staged_defers, defer_reason)
            self.note_first_seen(tok)
            self.note_graduation(tok)
            self.tokens[mint] = tok

        if self.inbox_enabled:
            self._settle_work_acks(staged_acks, now, staged_defers)
        else:
            self._save_discovery_claims()

        # rank on what we have, then deep-check the most interesting
        candidates = [t for t in self.tokens.values()
                      if self._radar_ok(t, now)]
        for tok in candidates:
            safety.score(tok, self.cfg)
        candidates.sort(key=lambda t: t.score, reverse=True)
        # a drive-by-rejected mint that has since MOVED gets force-enriched so
        # its verdict is recomputed on fresh data, not the stale reject
        reexamine = self._reexamine_candidates(now)
        receipts: dict[str, fairness.EnrichmentReceipt] = {}
        if self.fairness_enabled:
            # category 1E: the SAME enrich_top_n seats, allocated across
            # eligible lanes. Eligibility stays ordinary radar facts —
            # selection changes who is examined, never what gates apply —
            # and reexamine extras now compete for the existing seats
            # instead of stretching past them (spend can only shrink).
            top = self._fair_enrichment_seats(candidates, reexamine, now,
                                              receipts)
        else:
            top = candidates[: self.cfg.enrich_top_n]
            if reexamine:
                seen = {t.mint for t in top}
                for tok in reexamine:
                    if tok.mint not in seen:
                        top.append(tok)
                        safety.score(tok, self.cfg)  # score before enrich
        # streamed-tape wants: the launch lane's tape sync subscribes these
        # (radar leaders are the near-entry tier, spec §8); gecko pulls are
        # capped to the first few so the 0.45rps pacer can't serialize the
        # stage anymore (audit B1)
        # hot leaders are the heaviest streams on the chain — cap the count
        # (2026-07-07 burn incident: 74MB/min with the full top-10 streaming)
        leader_cap = int(getattr(self.cfg.radar, "tape_stream_subs", 5))
        self.tape_wants = [t.mint for t in top if t.mint][:leader_cap]
        if self.category2_offloaded and self.category2 is not None:
            # 2C seam: the SAME selected seats go to the category 2
            # runtime and this scan proceeds on the state it already has
            # — the discovery clock stops paying enrichment latency. The
            # runtime enriches under the same per-cycle deep/tape quotas
            # this block enforced per scan and re-scores each token when
            # its evidence lands, so verdicts refresh progressively
            # across cycles instead of stalling the scan.
            for t in top:
                self.category2.submit(t.mint, receipt=receipts.get(t.mint))
        else:
            if self.enricher.tape_window is not None:
                cap = int(getattr(self.cfg.radar,
                                  "gecko_tape_max_per_scan", 4))
                self.enricher.gecko_tape_allowed = {
                    t.mint for t in top[:cap]}
            if top:
                deep_limit = getattr(self.cfg.gmgn, "deep_max_per_scan",
                                     None)
                if deep_limit is None:
                    self.enricher.gmgn_deep_allowed = None
                else:
                    deep_n = max(0, int(deep_limit))
                    self.enricher.gmgn_deep_allowed = {
                        t.mint for t in top[:deep_n]
                    }
                try:
                    # the receipt kwarg rides only where a seat was
                    # actually allocated — the legacy path keeps its
                    # exact call shape
                    await asyncio.gather(
                        *((self.enricher.enrich(t,
                                                receipt=receipts[t.mint])
                           if t.mint in receipts
                           else self.enricher.enrich(t))
                          for t in top))
                finally:
                    self.enricher.gmgn_deep_allowed = None
                for tok in top:
                    safety.score(tok, self.cfg)

        # winner narratives feed the meta radar; candidates get tagged
        for tok in self.tokens.values():
            if (tok.liquidity_usd >= 15_000
                    and (tok.chg_h1 >= 40 or tok.chg_h24 >= 80)):
                self.meta.note_winner(tok)
        for tok in candidates:
            ph = self.price_hist.get(tok.mint, ())
            write_fields(tok, {'shakeout': shakeout_state(price_values(ph)),
                               'meta_heat': self.meta.heat(tok)},
                         source='local', received_at=time.time())

        # score velocity: reward tokens whose composite is climbing scan-over-scan
        for tok in candidates:
            hist = self.history.setdefault(tok.mint, deque(maxlen=30))
            hist.append(tok.score)
            base = hist[-4] if len(hist) >= 4 else hist[0]
            write_fields(tok, {'trend': round(tok.score - base, 1)},
                         source='local', received_at=time.time())
            if tok.trend > 0:
                write_fields(tok, {'momentum': min(100.0, tok.momentum + min(5.0, tok.trend))},
                             source='local', received_at=time.time())
                safety.combine(tok)
            write_fields(tok, {'spark': sparkline(hist)},
                         source='local', received_at=time.time())
        candidates.sort(key=lambda t: t.score, reverse=True)
        ranks = {t.mint: i + 1 for i, t in enumerate(candidates)}

        # observation generations (1E task 5), fingerprinted on the FINAL
        # per-scan state so enrichment/verdict/flow changes all count once
        changed: set[str] = set()
        for tok in candidates:
            fingerprint = self._market_fingerprint(tok)
            if self._obs_fp.get(tok.mint) != fingerprint:
                self._obs_fp[tok.mint] = fingerprint
                self._obs_gen[tok.mint] = \
                    self._obs_gen.get(tok.mint, 0) + 1
                changed.add(tok.mint)
        self.changed_mints = frozenset(changed)

        if self.evidence_shadow and self.category2 is not None:
            # 2G SHADOW seam (phase D): capture THIS cycle's outputs —
            # score/verdict/rank/reasons/generation, scalars only — and
            # ENQUEUE them. Bounded work: one pure capture per ranked
            # token plus one event set; no I/O, no awaits. Assembly,
            # parity metering and the capped artifact all run on the
            # category 2 runtime's own task, and a late runtime replaces-
            # and-counts the batch instead of queueing (the scan never
            # waits either way). The records are consumed by NOTHING —
            # category 3 wiring (evidence_serving) is a later phase,
            # after live soak. Crash-isolated: a shadow bug may cost
            # shadow records only, never a scan.
            try:
                self.category2.shadow_enqueue(tuple(
                    (t.mint, t.score, t.verdict, ranks[t.mint],
                     cycle_decision(t, self.cfg)[1],
                     self._obs_gen.get(t.mint, 0))
                    for t in candidates))
            except Exception:
                pass

        audited = set()
        for tok in candidates:
            decision, cycle_reasons = cycle_decision(tok, self.cfg)
            reason = ",".join(cycle_reasons)
            audited.add(tok.mint)
            self.audit.write(
                "radar", "candidate",
                scan=self.scans + 1,
                mint=tok.mint,
                decision=decision,
                reason=reason,
                rank=ranks.get(tok.mint),
                evidence=token_snapshot(tok),
            )

        for mint, tok in self.tokens.items():
            if mint in audited or mint in found:
                continue
            _passed_gate, gate_reasons = radar_gate(tok, self.cfg, now)
            if gate_reasons != ["stale-market"]:
                self._stale_audited.discard(mint)   # re-arm on recovery
                continue
            if mint in self._stale_audited:
                continue        # audit the TRANSITION once, not every scan —
                                # this line alone was ~1,900 rows/token/day
                                # (~80% of all db writes; audit 2026-07-07 B4)
            self._stale_audited.add(mint)
            audited.add(mint)
            self.audit.write(
                "radar", "candidate",
                scan=self.scans + 1,
                mint=mint,
                decision="reject",
                reason="stale-market",
                rank=None,
                evidence=token_snapshot(tok),
            )

        for mint in found:
            if mint in audited:
                continue
            tok = self.tokens.get(mint)
            if tok is None:
                continue
            passed_gate, gate_reasons = radar_gate(tok, self.cfg, now)
            if not passed_gate:
                safety.score(tok, self.cfg)
                decision = "reject"
                reason = ",".join(gate_reasons)
            else:
                decision = "watch"
                reason = "not-ranked"
            self.audit.write(
                "radar", "candidate",
                scan=self.scans + 1,
                mint=mint,
                decision=decision,
                reason=reason,
                rank=ranks.get(mint),
                evidence=token_snapshot(tok),
            )

        # forget stale tokens so a long-running watch doesn't grow forever —
        # and every cache keyed by mint prunes WITH the token registry
        cutoff = time.time() - PRUNE_AFTER_S
        for mint in [m for m, t in self.tokens.items() if t.first_seen < cutoff]:
            del self.tokens[mint]
            self.price_hist.pop(mint, None)
        alive = set(self.tokens)
        for mint in [m for m in self.history if m not in alive]:
            del self.history[mint]
        for mint in [m for m in self.price_hist if m not in alive]:
            del self.price_hist[mint]
        self._stale_audited &= alive
        for mint in [m for m in self._pair_served_at
                     if m not in alive
                     and self._registry_claim_row(m) is None]:
            del self._pair_served_at[mint]
        for cache in (self._obs_gen, self._obs_fp):
            for mint in [m for m in cache if m not in alive]:
                del cache[mint]
        for mint in [m for m in self.first_seen_price if m not in alive]:
            del self.first_seen_price[mint]    # anchors prune WITH the registry
            self._first_seen_dirty = True
        self._save_first_seen()
        # graduation stamps deliberately do NOT prune with the registry: a
        # coin idle-pruned at 24h then rediscovered must keep its stamp.
        # They age out on their own 48h clock at save time.
        self._save_graduations()
        self._save_reexamine()
        self.enricher.prune(alive)
        self._save_fairness_snapshot(now)

        self.scans += 1
        self.last_scan_s = time.time() - t0
        return candidates

    async def deep_check(self, mint: str) -> Token:
        """Full workup of a single mint for the `check` command."""
        fields = await S.dex_token_pairs([mint])
        tok = self.tokens.get(mint) or Token(mint=mint)
        pair_fields = fields.get(mint) or {}
        result = apply_market_observation(tok, MarketObservation.build(
            source="dex-pairs", received_at=time.time(),
            fields=pair_fields), conflicts=self.conflict_sink)
        if result.observed_at is not None:
            # market fields just refreshed from a live pair fetch — sync the
            # freshness gate exactly like the scan loop does. resolve_token's
            # gate (era-2 repair) reads seen_at; without this every resolve
            # of a held mint would deep_check again 120s later even though
            # this fetch just answered. (No price-history sample here — the
            # scan loop owns sampling cadence.)
            _sync_seen_from_pair_market(tok)
        tok.sources.add("manual")
        self.note_first_seen(tok)
        self.tokens[mint] = tok
        await self.enricher.enrich(tok)
        safety.score(tok, self.cfg)
        return tok
