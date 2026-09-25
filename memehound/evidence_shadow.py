"""Category 2G SHADOW assembly — phase D, behind category2.evidence_shadow.

The staged-cutover half of 2G (build-order counterweight #5): after each
completed scan cycle the scanner's post-rank hook hands this module the
cycle's OUTPUTS (mint, score, verdict, rank, reasons, generation — scalars
captured at the seam, so they are the scan's own numbers, not a later
recomputation), and one ``EvidenceRecord`` per ranked token is assembled
BESIDE the old path from state that already exists on the token. The app
now stages this batch until its pre-strategy Category2 social preparation
finishes; a detached full-field snapshot travels with the scalar capture.
Standalone scanner users retain the original enqueue-only path. The record
is still not consumed by strategies; Category3 cutover remains separate.

Laws this module enforces at its boundary:

- ENQUEUE-ONLY on the scan side: ``enqueue`` stores one pending batch and
  sets a wake event — no I/O, no awaits, no token walks. Assembly, parity
  metering and artifact writes all run on the category 2 runtime's own
  task (2J: never on the discovery clock).
- LATE CYCLES ARE SKIPPED-AND-COUNTED: a batch still pending when the
  next scan lands is replaced by the newer one (``cycles_skipped``).
  Keeping the stale batch would manufacture parity mismatches; queueing
  both would be unbounded. Newest wins, the skip is testimony.
- BOUNDED ARTIFACT: records append to ``data/evidence-shadow.jsonl``
  through Phase A's capped ledger (byte cap + single ``.1`` rotation —
  two disk crises this summer; the cap is law). In memory only the
  latest record per mint survives, pruned with the token registry.
- PARITY METER: at assembly time the captured cycle outputs are compared
  against the token's CURRENT score/verdict and the scanner's current
  generation; drift increments ``mismatch`` counters. The record always
  carries the captured (scan's) values — the meter measures how far the
  beside-path drifts, which is the cutover decision's evidence.
- HONEST DEBT (2H): source/provider_ts/receipt_ts stamps ride only where
  the underlying state HAS them (the fomo_* stamps Phase C started; the
  B1 gmgn src/age stamps; tape_src; Phase E's five linkage stamps —
  market_src, top10_src, mint_config_at, rug_score_at, roundtrip_at —
  written at their value write sites). Absent stamps are never
  fabricated — a value that arrived without its stamp is counted in
  ``stamps_missing`` and listed on the record, the debt ledger for the
  cutover decision.
- CRASH ISOLATION (2J): a poisoned token, a corrupt artifact path or a
  malformed capture row is counted and skipped; nothing raises into the
  runtime loop, and nothing here can reach discovery or trading at all.
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import time
from collections import deque
from dataclasses import dataclass

from .discovery_contract import ConflictLedger
from .evidence_record import EvidenceRecord
from .field_provenance import snapshot_fields, age_snapshot

log = logging.getLogger(__name__)

EVIDENCE_SHADOW_FILE = "evidence-shadow.jsonl"
DEFAULT_SHADOW_MAX_BYTES = 4_000_000
DEFAULT_SHADOW_ROTATIONS = 12


# canonical market fields carried verbatim on the record's market block —
# the 2A matrix's pair-market set, read from the token, never renamed
_MARKET_FIELDS = (
    "price_usd", "liquidity_usd", "fdv", "market_cap_usd",
    "vol_m5", "vol_h1", "vol_h24",
    "buys_m5", "sells_m5", "buys_h1", "sells_h1",
    "chg_m5", "chg_m30", "chg_h1", "chg_h24",
    "pair_created_ms", "pair_address", "dex",
)
# the subset whose truthy presence means "this record carries market
# readings" — the granularity of the src:market debt line below
_MARKET_VALUE_FIELDS = ("price_usd", "liquidity_usd", "fdv",
                        "market_cap_usd", "vol_m5", "vol_h1", "vol_h24")
_SECURITY_FIELDS = (
    "mint_renounced", "freeze_renounced", "mint_config_at",
    "token2022", "t22_traps",
    "xfer_fee_bps", "supply", "decimals", "top10_pct", "top10_src",
    "rug_score", "rug_score_at", "rug_risks",
    "gmgn_rug_ratio", "gmgn_rug_src", "gmgn_rug_age_h",
    "gmgn_is_honeypot", "gmgn_is_wash_trading", "gmgn_top10_holder_rate",
    "gmgn_bundler_rate", "gmgn_insider_rate", "gmgn_sniper_count",
    "gmgn_risk_src", "gmgn_risk_age_h", "gmgn_creator_token_status",
)
# the B1 verdict-veto family: value present + empty gmgn_risk_src means
# evidence without a who/when stamp — counted debt, never a fake stamp
_GMGN_VETO_FIELDS = ("gmgn_is_honeypot", "gmgn_is_wash_trading",
                     "gmgn_top10_holder_rate", "gmgn_bundler_rate",
                     "gmgn_insider_rate")
_FLOW_FIELDS = (
    "tape_organic", "tape_src", "phase", "shakeout",
    "whale_buy", "whale_net_sol", "dolphin_net_sol",
    "large_buyers", "flow_breadth",
)
# social/KOL context is READ from stamps that already landed on the token
# (confluence annotate, gmgn lanes, discovery source labels). The x-first
# and ag-alert drains (kolbook.x_first_mints, agbook.mints) are DESTRUCTIVE
# pops owned by the scanner — the shadow must never call them, so those
# contexts ride as their source-label stamps.
_SOCIAL_FIELDS = (
    "confluence", "confl", "meta_heat", "socials", "websites", "boosts",
    "in_roster", "in_watch", "inflow_promising", "inflow_dumb",
    "gmgn_rank", "gmgn_hot_level", "gmgn_visiting_count",
    "gmgn_smart_degen_count", "gmgn_renowned_count",
    "gmgn_smart_buyers", "gmgn_kol_buyers",
    "gmgn_smart_buy_count", "gmgn_kol_buy_count",
    "gmgn_smart_buy_usd", "gmgn_kol_buy_usd", "gmgn_signal_count",
    "kol_in", "insider_in",             # part 2b: KOL / insider presence
)
# 2H fomo stamps exactly as Phase C's attacher writes them; the record
# carries whichever exist, under short names (source/generation/...)
_FOMO_STAMPS = (
    ("source", "fomo_source"),
    ("generation", "fomo_generation"),
    ("received_at", "fomo_received_at"),
    ("source_at", "fomo_source_at"),
    ("price_usd", "fomo_price_usd"),
    ("market_cap_usd", "fomo_market_cap_usd"),
    ("liquidity_usd", "fomo_liquidity_usd"),
    ("block_number", "fomo_block_number"),
)
# the fomo values that carry their own per-field lineage in the block
_FOMO_VALUE_FIELDS = frozenset({"fomo_price_usd", "fomo_market_cap_usd",
                                "fomo_liquidity_usd"})

_SNAPSHOT_FIELDS = tuple(dict.fromkeys(
    _MARKET_FIELDS + _SECURITY_FIELDS + _FLOW_FIELDS
    + tuple(attr for _, attr in _FOMO_STAMPS)
    + ("seen_at", "_pair_market_seen_at", "sources", "graduated_at",
       "first_seen", "first_seen_price", "market_src", "roundtrip_pct",
       "roundtrip_at")))


@dataclass(frozen=True)
class _Batch:
    """One scan cycle's captured outputs, waiting for assembly."""

    seq: int
    captured_at: float
    entries: tuple


def _num(value) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0


# Cold review 2026-09-10 (F5): retention was rate-dependent and
# un-floored — 13 x 4 MB gave 30.6 min at 27 KB/s but 18 min at 47 KB/s,
# and the knob admitted 1. The rotations knob is floored at 4, and
# evidence_shadow_min_minutes (default 20) raises the EFFECTIVE rotations
# when the measured write rate would keep less than that, bounded at 48
# (49 x 4 MB = 196 MB worst case). Health publishes oldest_record_age_s
# so the kept window is a number, not an estimate.
MIN_SHADOW_ROTATIONS = 4
MAX_SHADOW_ROTATIONS = 48
DEFAULT_SHADOW_MIN_MINUTES = 20.0
# the boot-average rate needs this much history before health shows it
RATE_WARMUP_S = 60.0
# Cold re-attack 2026-09-10 (S3): the boot average lagged a rate spike
# (2.2x after an hour kept 14.4 min of a 20-min floor). The adjuster now
# takes the LARGEST of three needs: the bytes actually written in the
# last retention window (+ one cycle of slack — exact, no extrapolation,
# so a restart burst is covered from its first cycle without
# provisioning the maximum), a recent-window rate, and the boot average.
# Both rate projections wait for RATE_PROJECTION_MIN_SPAN_S of history so
# one lumpy first cycle cannot over-provision disk forever (rotations
# never lower).
RATE_RECENT_WINDOW_S = 600.0
RATE_PROJECTION_MIN_SPAN_S = 300.0
RATE_SAMPLE_CAP = 4096


class EvidenceShadow:
    """Beside-the-path assembler of the 2G record, wired to nothing."""

    def __init__(self, cfg, scanner, *, err_fn=None, routes_fn=None):
        self.cfg = cfg
        self.scanner = scanner
        self.routes_fn = routes_fn
        self.context_capture_errors = 0
        self.context_stale = 0
        self.context_records = 0
        self.frozen_records = 0
        self.route_records = 0
        c2cfg = getattr(cfg, "category2", None)
        max_bytes = int(
            getattr(c2cfg, "evidence_shadow_max_bytes",
                    DEFAULT_SHADOW_MAX_BYTES) or DEFAULT_SHADOW_MAX_BYTES)
        # Round-2 repair 2026-09-09: one rotation kept ~90 s-2 min of
        # records at the live rate (~20 KB/record x ~2/s). N rotations
        # bound disk at (N+1) x max_bytes — 13 x 4 MB = 52 MB by default,
        # ~22 min of trace — instead of an hourly gzip archive whose size
        # would follow the record rate (~420 MB for 48 h at 16x gzip).
        rotations = int(
            getattr(c2cfg, "evidence_shadow_rotations",
                    DEFAULT_SHADOW_ROTATIONS) or DEFAULT_SHADOW_ROTATIONS)
        self.configured_rotations = rotations
        # S3: the floor knob is validated here too (config.load rejects
        # it, a hand-built cfg does not): anything below one minute or
        # non-finite falls back to the default instead of disabling
        min_minutes = getattr(c2cfg, "evidence_shadow_min_minutes",
                              DEFAULT_SHADOW_MIN_MINUTES)
        if (isinstance(min_minutes, bool)
                or not isinstance(min_minutes, (int, float))
                or not math.isfinite(min_minutes) or min_minutes < 1):
            min_minutes = DEFAULT_SHADOW_MIN_MINUTES
        self.retention_min_s = 60.0 * float(min_minutes)
        # (monotonic time, cumulative artifact bytes) per assembled cycle
        self._rate_samples: deque = deque(maxlen=RATE_SAMPLE_CAP)
        data_dir = getattr(cfg, "data_dir", "data")
        self._artifact_path = os.path.join(data_dir, EVIDENCE_SHADOW_FILE)
        self.ledger = ConflictLedger(
            self._artifact_path, max_bytes=max_bytes,
            rotations=min(MAX_SHADOW_ROTATIONS,
                          max(MIN_SHADOW_ROTATIONS, rotations)))
        # Cat-2 finding 7 (record Y): the effective count a previous
        # process had grown to is on disk as its generations. Derive it
        # (never below the configured floor, never above the cap) so a
        # restart shifts and counts every generation it inherits; files
        # beyond the cap are removed, so what health counts is what du
        # sees.
        inherited = max((n for n in self._generations_on_disk()
                         if n <= MAX_SHADOW_ROTATIONS), default=0)
        self.ledger.rotations = max(self.ledger.rotations, inherited)
        # Cat-2 recheck 2026-09-24 (record AD, C2-H4): the error
        # formatter and the error state exist BEFORE any fallible
        # cleanup — a delete that fails is counted and logged, never an
        # exception out of the constructor (the runtime builds this
        # unguarded), and nothing below erases what it recorded.
        self._err = err_fn or (
            lambda exc: f"{type(exc).__name__}: {exc}"[:200])
        self.last_error = ""
        self.artifact_errors = 0
        self.artifact_files_cleaned = self._clean_beyond(self.ledger.rotations)
        self.artifact_bytes_written = 0
        self.rate_started_at = time.time()
        # Cat-2 recheck 2026-09-24 (record AD, C2-H2): the generations a
        # restart inherits are RECENT evidence, not only a file count.
        # Each is carried as (newest_bound, bytes) and its bytes stay in
        # the retention window until that bound ages past the floor, so
        # post-restart writes reserve room for what they inherited
        # instead of rotating it away while the new window rebuilds.
        self._inherited: list = self._inherited_window(self.rate_started_at)
        self._oldest_first_at: dict[int, float | None] = {}   # inode ->
        # the runtime's shadow loop sleeps on this; enqueue() sets it so
        # assembly starts within one scheduler turn of the scan's seam
        self.wake = asyncio.Event()
        self._pending: _Batch | None = None
        self._seq = 0
        self.latest: dict[str, EvidenceRecord] = {}
        self.cycles_enqueued = 0
        self.cycles_skipped = 0
        self.cycles_assembled = 0
        self.records_built = 0
        self.build_failures = 0
        self.expired = 0
        self.artifact_refused = 0
        self.stamps_missing = 0
        self.mismatch = {"score": 0, "verdict": 0, "generation": 0}
        self.last_cycle_ms: float | None = None

    # ------------------------------------------------------- scan-side hook

    @staticmethod
    def _social_snapshot(tok):
        social = {name: getattr(tok, name, None) for name in _SOCIAL_FIELDS}
        social["smart_buyers"] = len(getattr(tok, "smart_buyers", None) or ())
        social["inflow_proven"] = len(getattr(tok, "inflow_proven", None) or ())
        sources = set(getattr(tok, "sources", None) or ())
        social["x_first"] = "x-first" in sources
        social["ag_alert"] = "ag-alert" in sources
        return copy.deepcopy(social)

    def capture_context(self, entries):
        """Freeze record inputs in one no-await pre-strategy capture.

        Provider observations retain their own ages; this is a coherent
        snapshot of local state, not a claim of simultaneous provider updates.
        """
        now = time.time()
        captured = []
        for entry in entries:
            tok = self.scanner.tokens.get(entry[0])
            if tok is None:
                continue
            try:
                generation = getattr(self.scanner, "observation_generation", None)
                if (_num(tok.score) != _num(entry[1])
                        or str(tok.verdict) != str(entry[2])
                        or (callable(generation)
                            and int(generation(tok.mint)) != int(entry[5]))):
                    self.context_stale += 1
                    continue
                routes = self.routes_fn(tok.mint, now) if self.routes_fn else {}
                context = dict(social=self._social_snapshot(tok),
                               routes=copy.deepcopy(routes), prepared_at=now,
                               fields=copy.deepcopy({
                                   name: getattr(tok, name, None)
                                   for name in _SNAPSHOT_FIELDS}),
                               provenance=snapshot_fields(tok, set(
                                   _SNAPSHOT_FIELDS + _SOCIAL_FIELDS
                                   + ('score', 'verdict', 'safety', 'momentum'))
                                   | set(getattr(tok, '_field_provenance', {})), now=now),
                               conflicts=self._conflict_snapshot(tok.mint))
                captured.append(tuple(entry[:6]) + (context,))
            except Exception as exc:
                self.context_capture_errors += 1
                self.last_error = self._err(exc)
        return tuple(captured)

    def _conflict_snapshot(self, mint):
        ring = getattr(self.scanner, "conflict_ring", None)
        if ring is None:
            return ()
        return copy.deepcopy(tuple(
            conflict.to_dict() if hasattr(conflict, "to_dict") else conflict
            for conflict in ring.conflicts(mint)))

    def enqueue(self, entries) -> str:
        """Bounded scan-side work: ONE tuple store + one event set. The
        entries are pre-captured scalars; no token, file or provider is
        touched here — that is the whole overhead contract of the hook."""
        batch = _Batch(seq=self._seq + 1, captured_at=time.time(),
                       entries=tuple(entries))
        self._seq = batch.seq
        replaced = self._pending is not None
        if replaced:
            # the runtime is late: the unassembled older cycle is dropped
            # and counted — newest wins, backlog never grows
            self.cycles_skipped += 1
        self._pending = batch
        self.cycles_enqueued += 1
        self.wake.set()
        return "replaced" if replaced else "enqueued"

    # ------------------------------------------------------- runtime side

    def assemble_pending(self, *, now: float | None = None) -> int:
        batch, self._pending = self._pending, None
        self.wake.clear()
        if batch is None:
            return 0
        now = time.time() if now is None else float(now)
        started = time.monotonic()
        tokens = getattr(self.scanner, "tokens", None) or {}
        built = 0
        for entry in batch.entries:
            try:
                mint = str(entry[0])
                tok = tokens.get(mint)
                if tok is None:
                    self.expired += 1   # pruned while queued: nothing to do
                    continue
                record = self._build_record(tok, entry, now,
                                            captured_at=batch.captured_at)
                self._meter_parity(tok, mint, entry)
                self.latest[mint] = record
                self._append_artifact(record, batch, now)
                self.records_built += 1
                built += 1
            except Exception as exc:
                self.build_failures += 1
                self.last_error = self._err(exc)
        # latest-per-mint memory stays bounded by the token registry
        for mint in [m for m in self.latest if m not in tokens]:
            del self.latest[mint]
        self._adjust_retention(now)
        self.cycles_assembled += 1
        self.last_cycle_ms = round(
            (time.monotonic() - started) * 1000.0, 3)
        return built

    def _meter_parity(self, tok, mint: str, entry) -> None:
        """The cutover's parity meter: captured cycle outputs vs the live
        state at assembly time. Drift is counted, never corrected — the
        record keeps the scan's own numbers."""
        if _num(getattr(tok, "score", None)) != _num(entry[1]):
            self.mismatch["score"] += 1
        if str(getattr(tok, "verdict", "")) != str(entry[2]):
            self.mismatch["verdict"] += 1
        live_generation = getattr(self.scanner, "observation_generation",
                                  None)
        if callable(live_generation) \
                and int(live_generation(mint)) != int(entry[5]):
            self.mismatch["generation"] += 1

    def _append_artifact(self, record: EvidenceRecord, batch: _Batch,
                         now: float) -> None:
        row = {"cycle": batch.seq, "assembled_at": now,
               **record.to_dict()}
        try:
            incoming_bytes = len((json.dumps(
                row, default=str, separators=(",", ":")) + "\n").encode("utf-8"))
            if incoming_bytes <= self.ledger._max_bytes:
                # Reserve before append can rotate away earlier evidence.
                # Rate samples still represent complete cycles, not rows.
                self._adjust_retention(now, incoming_bytes=incoming_bytes,
                                       record_sample=False)
            rotate_errors = self.ledger.rotate_errors
            if not self.ledger.append(row):
                if self.ledger.rotate_errors > rotate_errors:
                    self.artifact_errors += 1   # a failed shift; row refused
                    self.last_error = self.ledger.last_rotate_error
                else:
                    self.artifact_refused += 1  # one record larger than the cap
            else:
                self.artifact_bytes_written += self.ledger.last_line_bytes
        except Exception as exc:
            # a squatted/corrupt/unwritable artifact path is testimony,
            # never an exception into the runtime loop
            self.artifact_errors += 1
            self.last_error = self._err(exc)

    # ------------------------------------------------------- record build

    def _build_record(self, tok, entry, now: float, *,
                      captured_at: float | None = None) -> EvidenceRecord:
        _mint, score, verdict, rank, reasons, generation = entry[:6]
        missing: list[str] = []
        context = entry[6] if len(entry) > 6 else None
        frozen = context is not None and "fields" in context
        get = (context["fields"].get if frozen else
               lambda name, default=None: getattr(tok, name, default))

        market = {name: get(name) for name in _MARKET_FIELDS}
        seen_at = _num(get("seen_at"))
        pair_seen = _num(get("_pair_market_seen_at"))
        market["seen_at"] = seen_at
        market["pair_market_seen_at"] = pair_seen
        market["pair_trusted"] = bool(pair_seen)
        market["sources"] = sorted(str(s) for s in (get("sources") or ()))
        market["graduated_at"] = _num(get("graduated_at"))
        market["first_seen"] = _num(get("first_seen"))
        market["first_seen_price"] = get("first_seen_price")
        market_src = str(get("market_src") or "")
        if market_src:
            market["src"] = market_src
        has_market_reading = any(_num(market.get(name)) > 0
                                 for name in _MARKET_VALUE_FIELDS)
        if has_market_reading:
            # 2H src:market — one whole-snapshot stamp from the merge
            # authority (per-field provenance stays a 2B-integration
            # item). Readings that arrived without it are counted debt.
            if not market_src:
                missing.append("src:market")
            if not seen_at and not pair_seen:
                missing.append("receipt:market")

        # Cold review 2026-09-10 (F2): the block used to pair every
        # fomo_* value with the LAST row's source/received_at/source_at
        # while market_cap_usd/liquidity_usd came from an older trending
        # row. Now each value carries its OWN lineage (provider, receipt,
        # provider time, state) read from the field book; the block-level
        # source/generation/received_at/source_at/block_number describe
        # the latest attach only, never a value.
        lineage = (age_snapshot(context['provenance'], now=now) if frozen
                   else snapshot_fields(tok, now=now))
        fomo = {}
        for short, attr in _FOMO_STAMPS:
            value = get(attr)
            if value is None:
                continue
            if attr in _FOMO_VALUE_FIELDS:
                row = lineage.get(attr) or {}
                own = row if row.get("value") == value else {}
                fomo[short] = {"value": value,
                               "source": own.get("provider"),
                               "received_at": own.get("receipt_ts"),
                               "source_at": own.get("provider_ts"),
                               "state": own.get("state", "unknown")}
            elif attr == "fomo_block_number":
                # Cold re-attack 2026-09-10 (S7): the token keeps the
                # block of the LAST ws row; only ws rows write it, so it
                # rode beside every later trending/ranked attach. It is
                # per-row: the block-level stamp names it only when the
                # latest attach wrote it (same receipt), and it pairs
                # with the price that ws row carried.
                block_row = lineage.get(attr) or {}
                if block_row.get("value") != value:
                    continue
                block_receipt = block_row.get("receipt_ts")
                if block_receipt is None:
                    continue
                price_row = fomo.get("price_usd")
                if (price_row is not None
                        and price_row.get("received_at") == block_receipt
                        and price_row.get("source_at")
                        == block_row.get("provider_ts")):
                    price_row["block_number"] = value
                if block_receipt == get("fomo_received_at"):
                    fomo[short] = value
            else:
                fomo[short] = value
        if fomo:
            market["fomo"] = fomo
            if "source_at" not in fomo:
                missing.append("provider_ts:fomo")

        security = {name: get(name) for name in _SECURITY_FIELDS}
        # 2H closure: the write sites stamp now (safety.py enrich). A
        # value present WITHOUT its stamp — an older process, a path
        # that skipped the site — is still counted, never back-filled.
        if security.get("top10_pct") is not None \
                and not security.get("top10_src"):
            missing.append("src:top10_pct")
        if security.get("rug_score") is not None \
                and security.get("rug_score_at") is None:
            missing.append("ts:rug_score")
        if any(security.get(name) is not None
               for name in _GMGN_VETO_FIELDS) \
                and not security.get("gmgn_risk_src"):
            missing.append("src:gmgn_risk")
        if any(security.get(name) is not None
               for name in ("mint_renounced", "freeze_renounced",
                            "token2022")) \
                and security.get("mint_config_at") is None:
            missing.append("ts:mint_config")

        sellability = {"roundtrip_pct": get("roundtrip_pct"),
                       "roundtrip_at": get("roundtrip_at")}
        if sellability["roundtrip_pct"] is not None \
                and sellability["roundtrip_at"] is None:
            missing.append("ts:roundtrip_pct")
        if context is not None:
            sellability["routes"] = copy.deepcopy(context["routes"])
            self.context_records += 1
            self.route_records += bool(context["routes"])
            self.frozen_records += frozen

        flow = {name: get(name) for name in _FLOW_FIELDS}
        if flow.get("tape_organic") is not None \
                and not flow.get("tape_src"):
            missing.append("src:tape_organic")

        social = (copy.deepcopy(context["social"]) if context is not None
                  else self._social_snapshot(tok))

        # The scanner's merge-conflict sink supplies retained disagreements.
        conflicts = (copy.deepcopy(context["conflicts"]) if frozen
                     else self._conflict_snapshot(str(_mint)))

        freshness = {
            "assembled_at": now,
            "snapshot_scope": ("prepared_full_record" if frozen
                               else "assembly_live_diagnostic"),
            "context_prepared_at": context["prepared_at"] if context is not None else None,
            "capture_age_s": (round(now - captured_at, 3)
                              if captured_at is not None else None),
            "seen_age_s": round(now - seen_at, 3) if seen_at else None,
            "pair_market_age_s": (round(now - pair_seen, 3)
                                  if pair_seen else None),
            "first_seen_age_s": (round(now - market["first_seen"], 3)
                                 if market["first_seen"] else None),
            "gmgn_rug_age_h": get("gmgn_rug_age_h"),
            "gmgn_risk_age_h": get("gmgn_risk_age_h"),
            "stamps_missing": sorted(missing),
        }
        received = fomo.get("received_at")
        if received is not None:
            freshness["fomo_received_age_s"] = round(now - _num(received),
                                                     3)
        self.stamps_missing += len(missing)
        return EvidenceRecord(
            mint=str(_mint),
            market=market,
            security=security,
            sellability=sellability,
            flow=flow,
            social=social,
            conflicts=conflicts,
            freshness=freshness,
            score=_num(score),
            verdict=str(verdict),
            rank=int(rank),
            reasons=tuple(str(reason) for reason in (reasons or ())),
            generation=int(generation),
            provenance=lineage,
        )

    # ------------------------------------------------------------- health

    def _generations_on_disk(self) -> list:
        """Generation numbers (``.1`` .. ``.N``) present beside the
        artifact, ascending — the disk is the record of what is kept."""
        directory = os.path.dirname(self._artifact_path) or "."
        prefix = os.path.basename(self._artifact_path) + "."
        found = []
        try:
            names = os.listdir(directory)
        except OSError:
            return found
        for name in names:
            tail = name[len(prefix):] if name.startswith(prefix) else ""
            if tail.isdigit() and tail == str(int(tail)) and int(tail) >= 1:
                found.append(int(tail))
        return sorted(found)

    def _clean_beyond(self, rotations: int) -> int:
        """Delete generations past ``rotations`` (a previous process's
        deeper window, or anything above the cap); returns the count."""
        removed = 0
        for n in self._generations_on_disk():
            if n > rotations:
                path = f"{self._artifact_path}.{n}"
                try:
                    os.remove(path)
                    removed += 1
                except OSError as exc:
                    # counted testimony (health: artifact_errors,
                    # artifact_files_beyond, last_error), never a raise
                    self.artifact_errors += 1
                    self.last_error = self._err(exc)
                    log.warning("evidence shadow: could not remove %s: %s",
                                path, self.last_error)
        return removed

    def _inherited_window(self, now: float) -> list:
        """(newest_bound, bytes) per generation on disk at startup, newest
        first. A generation's records are no newer than the FIRST stamp of
        the next-newer generation (the base file: boot time), so that
        stamp is an upper bound on its youngest record — conservative:
        a generation counts in the retention window until it is certain
        to be older than the floor. One bounded first-line read per
        file, never more than the cap."""
        entries = []
        bound = float(now)
        for suffix in self._artifact_suffixes():
            path = self._artifact_path + suffix
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if size > 0:
                entries.append((bound, int(size)))
            first = self._first_assembled_at(path)
            if first is not None:
                bound = min(bound, first)
        return entries

    def _inherited_bytes_in_window(self, window_start: float) -> int:
        """The inherited generations that may still lie inside the window,
        at the model's worst case: one full segment each — a generation
        holds a whole slot however tightly it was packed, so the slots
        the previous process had reserved are reserved again exactly.
        Entries certain to be older are dropped for good (the floor only
        moves forward)."""
        self._inherited = [(bound, size) for bound, size in self._inherited
                           if bound >= window_start]
        return len(self._inherited) * self.ledger._max_bytes

    def _artifact_suffixes(self) -> tuple:
        return ("",) + tuple(f".{n}" for n in self._generations_on_disk())

    def _artifact_files(self) -> list:
        sizes = []
        for suffix in self._artifact_suffixes():
            try:
                sizes.append(os.path.getsize(self._artifact_path + suffix))
            except OSError:
                pass
        return sizes

    def _artifact_bytes(self) -> int:
        return sum(self._artifact_files())

    def artifact_rate_bps(self, now: float) -> float | None:
        """Measured artifact write rate since boot; None inside warm-up."""
        elapsed = now - self.rate_started_at
        if elapsed < RATE_WARMUP_S or self.artifact_bytes_written <= 0:
            return None
        return self.artifact_bytes_written / elapsed

    def artifact_rate_recent_bps(self, now: float) -> float | None:
        """Write rate over the last RATE_RECENT_WINDOW_S of samples; None
        until RATE_PROJECTION_MIN_SPAN_S of history sits in the window."""
        window_start = now - RATE_RECENT_WINDOW_S
        anchor = (self.rate_started_at, 0)
        for stamp, total in self._rate_samples:
            if stamp >= window_start:
                break
            anchor = (stamp, total)
        span = now - anchor[0]
        if span < RATE_PROJECTION_MIN_SPAN_S:
            return None
        return max(0, self.artifact_bytes_written - anchor[1]) / span

    def _bytes_in_retention_window(self, now: float) -> int:
        """Bytes written inside the last retention_min_s, plus the last
        cycle's bytes (a file can fill and drop the oldest any time
        before the next adjustment), plus the inherited generations that
        may still lie inside the window (record AD)."""
        window_start = now - self.retention_min_s
        anchor = (self.rate_started_at, 0)
        for stamp, total in self._rate_samples:
            if stamp >= window_start:
                break
            anchor = (stamp, total)
        if anchor[0] < self.rate_started_at:
            anchor = (self.rate_started_at, 0)
        in_window = max(0, self.artifact_bytes_written - anchor[1])
        last = self._rate_samples[-1][1] if self._rate_samples else 0
        last_cycle = max(0, self.artifact_bytes_written - last)
        return (in_window + last_cycle
                + self._inherited_bytes_in_window(window_start))

    def _adjust_retention(self, now: float, *, incoming_bytes: int = 0,
                          record_sample: bool = True) -> None:
        """Raise the effective rotations so the kept window is at least
        retention_min_s; never lowers, capped. Retained bytes are modelled
        at their worst (rotations x max_bytes, right after a rotation)."""
        if self.retention_min_s <= 0:
            return
        needed = self._bytes_in_retention_window(now) + incoming_bytes
        for rate in (self.artifact_rate_recent_bps(now),
                     self.artifact_rate_bps(now)
                     if now - self.rate_started_at >= RATE_PROJECTION_MIN_SPAN_S
                     else None):
            if rate is not None:
                needed = max(needed, rate * self.retention_min_s)
        if record_sample:
            self._rate_samples.append((now, self.artifact_bytes_written))
        files_needed = math.ceil(needed / float(self.ledger._max_bytes))
        wanted = min(MAX_SHADOW_ROTATIONS, max(0, files_needed))
        if wanted > self.ledger.rotations:
            self.ledger.rotations = wanted

    def oldest_record_age_s(self, now: float) -> float | None:
        """Age of the first record in the oldest generation on disk. The
        first line of a generation never changes once written, so it is
        read once per inode and cached; bounded by the file count."""
        for suffix in reversed(self._artifact_suffixes()):
            path = self._artifact_path + suffix
            try:
                inode = os.stat(path).st_ino
            except OSError:
                continue
            if inode not in self._oldest_first_at:
                self._oldest_first_at[inode] = self._first_assembled_at(path)
            first = self._oldest_first_at[inode]
            if first is None:
                continue
            for stale in [i for i in self._oldest_first_at if i != inode]:
                del self._oldest_first_at[stale]
            return max(0.0, now - first)
        return None

    @staticmethod
    def _first_assembled_at(path) -> float | None:
        try:
            with open(path, "rb") as fh:
                line = fh.readline(65_536)
            row = json.loads(line)
            stamp = row.get("assembled_at")
        except (OSError, ValueError, AttributeError):
            return None
        return (float(stamp) if isinstance(stamp, (int, float))
                and not isinstance(stamp, bool) else None)

    def health_fragment(self, *, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        return {
            "cycles_enqueued": self.cycles_enqueued,
            "cycles_assembled": self.cycles_assembled,
            "cycles_skipped": self.cycles_skipped,
            "records_built": self.records_built,
            "build_failures": self.build_failures,
            "context_capture_errors": self.context_capture_errors,
            "context_stale": self.context_stale,
            "context_records": self.context_records,
            "frozen_records": self.frozen_records,
            "route_records": self.route_records,
            "expired": self.expired,
            "mismatch": dict(self.mismatch),
            "stamps_missing": self.stamps_missing,
            "last_cycle_ms": self.last_cycle_ms,
            "artifact_bytes": self._artifact_bytes(),
            "artifact_files": len(self._artifact_files()),
            "artifact_files_beyond": sum(
                1 for n in self._generations_on_disk()
                if n > self.ledger.rotations),
            "artifact_files_cleaned": self.artifact_files_cleaned,
            "artifact_rotate_errors": self.ledger.rotate_errors,
            "artifact_rotations": self.ledger.rotations,
            "configured_rotations": self.configured_rotations,
            "effective_rotations": self.ledger.rotations,
            "retention_floor_min": self.retention_min_s / 60.0,
            "artifact_rate_bps": self.artifact_rate_bps(now),
            "artifact_rate_recent_bps": self.artifact_rate_recent_bps(now),
            "oldest_record_age_s": self.oldest_record_age_s(now),
            "artifact_refused": self.artifact_refused,
            "artifact_errors": self.artifact_errors,
            "latest_mints": len(self.latest),
            "last_error": self.last_error,
        }

    def note_crash(self, exc: BaseException) -> None:
        """Loop-level guard hook: count without raising (2J)."""
        self.build_failures += 1
        self.last_error = self._err(exc)


__all__ = [
    "DEFAULT_SHADOW_MAX_BYTES",
    "DEFAULT_SHADOW_MIN_MINUTES",
    "DEFAULT_SHADOW_ROTATIONS",
    "MAX_SHADOW_ROTATIONS",
    "MIN_SHADOW_ROTATIONS",
    "EVIDENCE_SHADOW_FILE",
    "EvidenceShadow",
]
