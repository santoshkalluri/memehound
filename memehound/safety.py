"""Enrichment + the fusion scorer: safety and momentum on independent axes.

Safety = "can this rug me" (authorities, holders, rugcheck, sellability).
Momentum = "is this moving" (volume acceleration, buy pressure, freshness,
source overlap, smart-money inflow). A token needs BOTH to go green.
"""
from __future__ import annotations

import asyncio
import os
import time

from . import gmgn_cache, marketstructure, sources as S, tape
from .audit import NullAudit
from .discovery_contract import PAIR_MARKET_FIELDS, MarketObservation
from .field_provenance import write_fields, write_union, zero_is_reading
from .jupiter_priority import FREE_CANDIDATES
from .models import Token
from .rpc import Rpc


def _rug_cache_fallback(tok, cfg, may_fetch_gmgn: bool, gmgn) -> None:
    """GMGN outage insurance (gmgn_cache): when no LIVE rug_ratio arrived for
    a token the deep fetch was allowed to cover, a fresh refusal-grade cached
    verdict — this mint's own, or its creator's worst — still refuses.

    Cache can only ever REFUSE: lookup_bad serves nothing below the red bar,
    nothing stale, so a coin without a dirty cached creator stays exactly as
    UNKNOWN as today. The stamp (gmgn_rug_src/gmgn_rug_age_h) rides into the
    evidence sheet so a cache refusal is never mistaken for a live reading.
    """
    if tok.gmgn_rug_ratio is not None:      # live (or a prior cache fill)
        return
    if not may_fetch_gmgn:                  # deep fetch not attempted here
        return
    if not getattr(getattr(cfg, "gmgn", object()), "enabled", False):
        return                              # feed off: keep legacy behavior
    now = time.time()
    hit = gmgn_cache.lookup_bad(tok.mint, now=now)
    if hit is not None:
        ratio, age_h = hit
        write_fields(tok, {"gmgn_rug_ratio": ratio, "gmgn_rug_src": "cache",
                          "gmgn_rug_age_h": round(age_h, 1)},
                     source="gmgn-cache", received_at=now - age_h * 3600,
                     now=now, allow_zero=("gmgn_rug_age_h",))
        return
    # AG drain history (paid feed, harvested by agbook): the independent
    # second source of the SAME creator-rug idea, gap-fill only — it can
    # never overwrite a live or gmgn-cached verdict (both returned above),
    # and it refuses on its own conservative bar inside lookup_bad_ag.
    # The src stamp keeps every such refusal diagnosable on the evidence
    # sheet, never mistakable for a GMGN reading.
    ag = gmgn_cache.lookup_bad_ag(tok.mint, now=now)
    if ag is None:
        return
    frac, n_launches, age_h = ag
    write_fields(tok, {"gmgn_rug_ratio": frac,
                      "gmgn_rug_src": f"cache-ag-drain:n{n_launches}",
                      "gmgn_rug_age_h": round(age_h, 1)},
                 source="social:ag-drain", received_at=now - age_h * 3600,
                 now=now, allow_zero=("gmgn_rug_age_h",))

RUG_TTL = 600
TRIP_TTL = 300
HOLDER_TTL = 600
TAPE_TTL = 240
W_SAFETY, W_MOMENTUM = 0.55, 0.45
PAIR_MARKET_FRESH_TTL = 180
# The canonical market vocabulary is the contract's, not a private copy —
# a drifting duplicate here is how the enricher's merge quietly forked from
# the scanner's (1C validator WARN-1).
GMGN_MARKET_FIELDS = PAIR_MARKET_FIELDS

# Identity/supporting metadata a deep row may FILL but never use to
# displace a canonical-pair-source value (2A matrix rows symbol/name/
# socials/websites: dexscreener primary, gmgn last fallback, no expiry —
# checked locally against the canonical trust stamp before the field writer).
_GMGN_DEEP_IDENTITY = frozenset({"symbol", "name", "socials", "websites"})
# Hard verdict vetoes score() consumes — these land with src/age stamps.
_GMGN_DEEP_VETO = frozenset({
    "gmgn_is_honeypot", "gmgn_is_wash_trading", "gmgn_top10_holder_rate",
    "gmgn_bundler_rate", "gmgn_insider_rate",
})
# Every key gmgn_token_deep actually produces (sources._apply_info_fields,
# _apply_security_fields, _apply_pool_fields, the holders/traders counts
# and _kline_fields) plus the signal-types union this path has always
# honored. A payload must never be able to name its way onto arbitrary
# Token attributes (verdict, positions, __class__): anything outside this
# set is dropped and counted, mirroring the discovery contract's
# reserved-key quarantine — Token fields are earned, never delivered by
# whatever a provider row happens to name.
GMGN_DEEP_ALLOWED = (
    GMGN_MARKET_FIELDS | _GMGN_DEEP_IDENTITY | _GMGN_DEEP_VETO
    | frozenset({
        "mint_renounced", "freeze_renounced",   # named to be REFUSED below
        "gmgn_rug_ratio", "gmgn_sniper_count", "gmgn_creator_token_status",
        "gmgn_launchpad", "gmgn_pool_exchange", "gmgn_hot_level",
        "gmgn_smart_degen_count", "gmgn_renowned_count",
        "gmgn_holder_count", "gmgn_signal_types", "gmgn_kline_trend_pct",
        "gmgn_kline_volume_usd", "gmgn_kline_volatility_pct",
    }))
_GMGN_DEEP_DROPS: dict[str, int] = {}
_GMGN_DEEP_DROPS_MAX_KEYS = 64


def gmgn_deep_drop_counts() -> dict[str, int]:
    """Dropped deep-payload key -> count (in-process diagnostics, same
    lifetime as the discovery contract's supporting-drop counter)."""
    return dict(_GMGN_DEEP_DROPS)


def _note_gmgn_deep_drop(key: str) -> None:
    key = str(key)
    if key not in _GMGN_DEEP_DROPS \
            and len(_GMGN_DEEP_DROPS) >= _GMGN_DEEP_DROPS_MAX_KEYS:
        key = "?"
    _GMGN_DEEP_DROPS[key] = _GMGN_DEEP_DROPS.get(key, 0) + 1


def _identity_slot_open(tok: Token, key: str) -> bool:
    current = getattr(tok, key)
    return not current or current == "?"


def _apply_gmgn_deep(tok: Token, gmgn: dict | None, fetched_at: float,
                     now: float) -> None:
    """The ONE apply path for a gmgn_token_deep payload (2B hole 3).

    Every non-market write here is reachable only through the
    ``GMGN_DEEP_ALLOWED`` gate above — the pre-fix loop let ANY payload
    key land (no authority, no whitelist), hard verdict vetoes included.
    Market-bearing keys still route through the merge authority, the
    chain-authority pair is still refused, and identity may fill but
    never displace a canonical-pair value."""
    pair_market_at = float(getattr(tok, "_pair_market_seen_at", 0.0) or 0.0)
    pair_market_fresh = now - pair_market_at <= PAIR_MARKET_FRESH_TTL
    # only canonical pair rows (dex/gecko/manual) ever advance the trust
    # stamp, so a nonzero stamp means a canonical row has delivered the
    # supporting metadata at least once and now holds those slots
    canonical_held = pair_market_at > 0.0
    market_bearing: dict = {}
    supporting = {}
    for key, value in (gmgn or {}).items():
        if value is None:
            continue
        if key not in GMGN_DEEP_ALLOWED:
            _note_gmgn_deep_drop(key)
            continue
        if key in GMGN_MARKET_FIELDS:
            if not pair_market_fresh:
                market_bearing[key] = value
            continue         # a fresh pair market is never rewound
        if key in ("mint_renounced", "freeze_renounced"):
            # authorities are CHAIN-ONLY: gmgn "renounced" during an
            # RPC outage must never satisfy the fail-closed gates —
            # enrich reads the mint account itself for every token
            continue
        if key == "gmgn_signal_types":
            write_union(tok, key, value, source="gmgn-deep",
                        received_at=fetched_at, now=now)
        elif value or isinstance(value, bool) or zero_is_reading(key):
            # audit-2026-09-21 Category 2 item 2: a fresh 0 on a field whose
            # contract says zero is a reading (rug_ratio 0 = clean) reaches
            # the writer and replaces the older risk with the new stamp;
            # a "" / 0 on a zero-means-unknown field is dropped as before
            if (key in _GMGN_DEEP_IDENTITY and canonical_held
                    and not _identity_slot_open(tok, key)):
                continue     # canonical-pair-held: fill-only, never displace
            supporting[key] = value
    accepted = write_fields(tok, supporting, source="gmgn-deep",
                            received_at=fetched_at, now=now)
    if accepted & _GMGN_DEEP_VETO:
        # who/when for the verdict vetoes, the rug ladder's stamp shape:
        # age counts from the deep FETCH so a cached row re-applied later
        # can never look freshly observed
        write_fields(tok, {"gmgn_risk_src": "gmgn-deep",
                          "gmgn_risk_age_h": round(max(0.0, now - fetched_at) / 3600, 2)},
                     source="gmgn-deep", received_at=fetched_at, now=now,
                     allow_zero=("gmgn_risk_age_h",))
    if market_bearing:
        # Market-bearing deep fields go through the ONE merge
        # authority (1C validator WARN-1): a deep row naming a
        # different pool than the trusted pair merged via raw
        # setattr here, and one poisoned enrich made the authority
        # reject the REAL Dex pool as a downgrade. GMGN authority
        # rules now apply — same pool (or no trusted pair) only,
        # never pair trust — and the merge is stamped with the
        # provider FETCH time, so a cached row re-applied later
        # can never invent market freshness.
        from .scanner import apply_market_observation
        apply_market_observation(
            tok,
            MarketObservation.build(
                source="gmgn-deep", received_at=fetched_at,
                fields=market_bearing),
            now=now)


def combine(tok: Token):
    write_fields(tok, {"score": round(W_SAFETY * tok.safety + W_MOMENTUM * tok.momentum, 1)},
                 source="local", received_at=time.time(), allow_zero=("score",))


class Enricher:
    def __init__(self, rpc: Rpc, cfg, audit=None):
        self.audit = audit or NullAudit()   # safety/* rows (probe outcomes)
        self.rpc = rpc
        self.cfg = cfg
        # holder-concentration reads ride a dedicated free key when one is
        # configured: getTokenLargestAccounts starves on busy/public RPCs,
        # and a starved read now scores as UNSAFE under fail-closed rules
        acfg = getattr(cfg, "alchemy", None)
        grader_url = getattr(acfg, "grader_url", "")
        # 2026-07-31: metered for VISIBILITY (Alchemy bills CU, not calls;
        # getTokenLargestAccounts is CU-heavy and was previously uncounted
        # entirely). Budget is generous by design — see config.yaml alchemy:
        # comment — so it should never actually bind and push holder reads
        # onto the public RPC mid-scan.
        self.holder_rpc = Rpc(
            grader_url,
            day_call_budget=int(getattr(
                acfg, "grader_holder_day_call_budget", 0) or 0),
            persist_path=os.path.join(
                getattr(cfg, "data_dir", "data"),
                "alchemy-grader-holder-spent.json"),
        ) if grader_url else None
        self._mint: dict[str, dict] = {}          # immutable once fetched
        self._rug: dict[str, tuple[float, dict | None]] = {}
        self._trip: dict[str, tuple[float, float | None]] = {}
        self._top10: dict[str, tuple[float, float | None]] = {}
        self._tape: dict[str, tuple[float, tuple | None]] = {}
        self._tape_sources: dict[str, str] = {}
        self._gmgn: dict[str, tuple[float, dict]] = {}
        self.traderdb = None                      # set by the app after Store loads
        self.clusters = None                      # set by the app (whale dedup)
        self.gmgn_deep_allowed: set[str] | None = None
        self.tape_window = None                   # streamed tape (radar.tape_stream)
        self.gecko_tape_allowed: set[str] | None = None   # None = uncapped
        self._sem = asyncio.Semaphore(4)
        self.receipts: dict[str, object] = {}     # 1E audit-only seat
                                                  # provenance, bounded

    def prune(self, alive: set):
        """Drop cache rows for mints the scanner no longer tracks."""
        for cache in (self._mint, self._rug, self._trip, self._top10,
                      self._tape, self._tape_sources, self._gmgn):
            for mint in [m for m in cache if m not in alive]:
                del cache[mint]

    async def enrich(self, tok: Token, receipt=None):
        # category 1E: the receipt is audit-only provenance (which lane
        # spent the seat, when, which budget epoch). The enricher never
        # learns source weights and never guesses priority — selection
        # upstream decides WHO is examined, these checks decide what the
        # examination says.
        if receipt is not None:
            self.receipts[tok.mint] = receipt
            while len(self.receipts) > 64:
                self.receipts.pop(next(iter(self.receipts)))
        async with self._sem:
            now = time.time()

            info = self._mint.get(tok.mint)
            if info is None:
                info = await self.rpc.mint_info(tok.mint)
                if info:
                    # 2H ts:mint_config — the cache row is immutable, so
                    # the fetch time rides INSIDE it: every later re-land
                    # carries this first read's stamp, never "now"
                    info["_fetched_at"] = time.time()
                    self._mint[tok.mint] = info
            if info:
                write_fields(tok, {
                    "mint_renounced": info["mint_renounced"],
                    "freeze_renounced": info["freeze_renounced"],
                    "decimals": info["decimals"], "supply": info["supply"],
                    "token2022": info.get("token2022"),
                    "t22_traps": info.get("t22_traps") or [],
                    "xfer_fee_bps": info.get("xfer_fee_bps") or 0,
                    "mint_config_at": info.get("_fetched_at"),
                }, source="rpc", received_at=info.get("_fetched_at"))

            at, rug = self._rug.get(tok.mint, (0.0, None))
            if now - at > RUG_TTL:
                rug = await S.rug_summary(tok.mint)
                at = time.time()
                self._rug[tok.mint] = (at, rug)
            if rug:
                # 2H ts:rug_score — the FETCH time the cache records: a
                # cache-hit re-land keeps the old stamp, and a failed
                # refresh (rug None keeps the old value above) cannot
                # refresh the stamp either
                write_fields(tok, {"rug_score": rug["score"],
                                  "rug_risks": rug["risks"], "rug_score_at": at},
                             source="rugcheck", received_at=at)

            ttl = float(getattr(self.cfg.gmgn, "deep_ttl_s", 600))
            fetched_at, gmgn = self._gmgn.get(tok.mint, (0.0, {}))
            allowed = self.gmgn_deep_allowed
            may_fetch_gmgn = allowed is None or tok.mint in allowed
            if may_fetch_gmgn and now - fetched_at > ttl:
                gmgn = await S.gmgn_token_deep(tok.mint, self.cfg.gmgn)
                fetched_at = time.time()
                self._gmgn[tok.mint] = (fetched_at, gmgn or {})
            _apply_gmgn_deep(tok, gmgn, fetched_at, time.time())
            if (gmgn or {}).get("gmgn_rug_ratio") is not None:
                # a live number arrived (possibly over an earlier cache fill):
                # live always wins and clears the cache stamp
                write_fields(tok, {"gmgn_rug_src": "", "gmgn_rug_age_h": None},
                             source="gmgn-deep", received_at=fetched_at,
                             allow_zero=("gmgn_rug_src",), clear_unknown=True)
            _rug_cache_fallback(tok, self.cfg, may_fetch_gmgn, gmgn)

            at, pct = self._top10.get(tok.mint, (0.0, None))
            hrpc = self.holder_rpc or self.rpc
            if (now - at > HOLDER_TTL and tok.supply
                    and not hrpc.unavailable("getTokenLargestAccounts")):
                pct = await hrpc.top10_pct(tok.mint, tok.supply)
                at = time.time()
                self._top10[tok.mint] = (at, pct)
            # 2H src:top10_pct (scout hotspot 5): provenance follows the
            # value exactly at BOTH writers — rpc holder read here, the
            # gmgn-deep rate fallback below. Value math unchanged.
            # Cold review 2026-09-10 (F7): remember what the slot held
            # BEFORE this write — a fallback may never reach back past it
            prior = getattr(tok, "_field_provenance", {}).get("top10_pct")
            cleared_at = (prior.receipt_ts if prior is not None
                          and prior.value == tok.top10_pct else None)
            # Cold re-attack 2026-09-10 (S8): an explicit unknown keeps the
            # receipt of its clear, and a value received BEFORE that clear
            # is refused. The gmgn fallback rate is fetched moments before
            # the rpc read in this same pass, so the fallback is decided
            # FIRST and the pass writes either the fallback (over the
            # prior reading, which it is newer than) or the clear — never
            # a clear that the fallback then has to reach back past.
            fallback = None
            if pct is None and tok.gmgn_top10_holder_rate is not None:
                rate_provenance = getattr(tok, "_field_provenance", {}).get(
                    "gmgn_top10_holder_rate")
                rate_at = (rate_provenance.receipt_ts if rate_provenance is not None
                           and rate_provenance.value == tok.gmgn_top10_holder_rate
                           else None)
                fallback_pct = round(tok.gmgn_top10_holder_rate * 100, 2)
                if cleared_at is not None and (rate_at is None
                                               or rate_at <= cleared_at):
                    # the gmgn rate is no newer than the reading (or
                    # explicit unknown) the rpc read just cleared: falling
                    # back would regress the picture to older data — the
                    # slot becomes/stays an explicit unknown until a newer
                    # rate or holder read lands
                    pass
                elif rate_at is None:
                    fallback = ("legacy", fallback_pct, None)
                else:
                    fallback = ("stamped", fallback_pct, rate_at)
            if fallback is not None and fallback[0] == "stamped":
                write_fields(tok, {"top10_pct": fallback[1],
                                  "top10_src": "gmgn-deep-fallback"},
                             source="gmgn-deep", received_at=fallback[2])
            else:
                write_fields(tok, {"top10_pct": pct,
                                  "top10_src": "rpc" if pct is not None else ""},
                             source="rpc", received_at=at or time.time(),
                             allow_zero=("top10_src",), clear_unknown=True)
                if fallback is not None and tok.top10_pct is None:
                    # Preserve the legacy fallback without borrowing a newer
                    # fetch stamp. The unmatched field value has unknown lineage.
                    book = getattr(tok, "_field_provenance", {})
                    book.pop("top10_pct", None)
                    book.pop("top10_src", None)
                    tok.top10_pct = fallback[1]
                    tok.top10_src = "gmgn-deep"

            at, trip = self._trip.get(tok.mint, (0.0, None))
            if now - at > TRIP_TTL:
                probe: dict = {}
                trip = await S.roundtrip_pct(
                    tok.mint, self.cfg.honeypot.probe_sol,
                    lane=FREE_CANDIDATES, priority="candidate_enrichment",
                    outcome=probe)
                at = time.time()
                self._trip[tok.mint] = (at, trip)
                kind = probe.get("kind")
                if trip is None and kind and kind != "no_route":
                    # the sell leg failed for a reason that is not "no
                    # route": unknown, so the daily numbers can count how
                    # often the probe could not decide
                    self.audit.write(
                        "safety", "roundtrip-unknown",
                        mint=tok.mint, symbol=tok.symbol,
                        decision="defer", reason=kind,
                        evidence={"kind": kind,
                                  "status": probe.get("status"),
                                  "error_code": probe.get("error_code")})
            # 2H ts:roundtrip_pct — the probe's fetch time from the cache
            # (same law as rug), following the value to unknown: a wiped
            # probe result must not keep a stamp vouching for it
            write_fields(tok, {"roundtrip_pct": trip,
                              "roundtrip_at": at if trip is not None else None},
                         source="jupiter", received_at=at or time.time(),
                         clear_unknown=True)

            at, cached = self._tape.get(tok.mint, (0.0, None))
            # the streamed window is free local math -> rescore every scan
            # when it's rich enough; gecko stays the (rate-capped) fallback
            # at the old 240s cadence. Same analyze()/inflow() either way —
            # the transport changes, the fingerprint math never does.
            stream = None
            if self.tape_window is not None and tok.mint:
                sol_price = await S.sol_price() or 0.0
                stream = self.tape_window.snapshot(
                    tok.mint, sol_price, time.time())
            if stream is not None or (tok.pair_address
                                      and now - at > TAPE_TTL):
                trades = stream
                if trades is not None:
                    tape_source = "stream"
                elif tok.pair_address and (
                        self.gecko_tape_allowed is None
                        or tok.mint in self.gecko_tape_allowed):
                    trades = await S.gecko_trades(tok.pair_address)
                    tape_source = "gecko"
                if trades is not None:
                    at = time.time()
                    fp = tape.analyze(trades)
                    flow = (self.traderdb.inflow(trades)
                            if self.traderdb else None)
                    whale = max((t.get("usd") or 0.0 for t in trades
                                 if t.get("side") == "buy"), default=0.0)
                    same = (self.clusters.same
                            if self.clusters is not None else None)
                    ms = marketstructure.flow_metrics(
                        trades, await S.sol_price() or 0.0, same_entity=same)
                    ms["_thick"] = fp is not None
                    cached = (fp["organic"] if fp else None, flow, whale, ms)
                    self._tape[tok.mint] = (at, cached)
                    self._tape_sources[tok.mint] = tape_source
            organic, flow, whale, ms = (
                (*cached, None) if cached and len(cached) == 3
                else cached if cached and len(cached) == 4
                else (None, None, 0.0, None))
            tape_source = self._tape_sources.get(tok.mint, tok.tape_src)
            provider = "gecko" if tape_source == "gecko" else "tape"
            write_fields(tok, {"tape_organic": organic}, source=provider,
                         received_at=at or time.time(), clear_unknown=True)
            flow_fields = {"whale_buy": round(whale, 2)}
            if not at:
                tok.whale_buy = flow_fields.pop("whale_buy")
                getattr(tok, "_field_provenance", {}).pop("whale_buy", None)
            if tape_source:
                flow_fields["tape_src"] = tape_source
            if ms is not None:
                flow_fields.update({field: ms[field] for field in (
                    "whale_net_sol", "dolphin_net_sol", "large_buyers", "flow_breadth")})
                flow_fields["phase"] = marketstructure.classify_phase(
                    ms, tok.chg_h1, tok.vol_m5, tok.vol_h1,
                    min_trades_met=bool(ms.get("_thick")))
            if flow:
                flow_fields.update({"inflow_proven": flow["proven"],
                                    "inflow_promising": flow["promising"],
                                    "inflow_dumb": flow["dumb"]})
                write_union(tok, "smart_buyers", flow["proven"],
                            source=provider, received_at=at)
            write_fields(tok, flow_fields, source=provider, received_at=at)


def _pick(value, table, unknown):
    """table: list of (threshold, points) descending; value None -> unknown."""
    if value is None:
        return unknown
    for thr, pts in table:
        if value >= thr:
            return pts
    return 0.0


def score(tok: Token, cfg) -> None:
    """Mutates tok.safety / tok.momentum / tok.score / tok.verdict."""
    # ---------- SAFETY (0-100)
    # unknowns score LOW everywhere: points reward affirmative evidence, and
    # failed external checks cluster during outages — "we couldn't verify"
    # must never add up to "safe" across three axes at once
    s = 0.0
    s += {True: 20.0, None: 0.0, False: 0.0}[tok.mint_renounced]
    s += {True: 10.0, None: 0.0, False: 0.0}[tok.freeze_renounced]
    # RugCheck: 0 risk -> 25 pts
    s += _pick(100 - tok.rug_score if tok.rug_score is not None else None,
               [(90, 25), (70, 19), (50, 12), (30, 6), (0, 0)], unknown=6)
    # holder concentration (top10 excl. pool); RugCheck risk names as fallback
    if tok.top10_pct is not None:
        s += _pick(-tok.top10_pct, [(-15, 20), (-30, 13), (-50, 6), (-101, 0)], 0)
    else:
        risky = any("holder" in r.lower() or "ownership" in r.lower()
                    for r in tok.rug_risks)
        s += 0.0 if risky else 3.0
    # sellability probe
    trip_min = cfg.honeypot.min_roundtrip_pct
    s += _pick(tok.roundtrip_pct,
               [(95, 15), (85, 10), (trip_min, 6), (0, 0)], unknown=3)
    s += _pick(tok.liquidity_usd, [(100_000, 10), (25_000, 7),
                                   (cfg.radar.min_liquidity_usd, 4), (0, 0)], 2)
    if tok.xfer_fee_bps:
        s -= min(20.0, tok.xfer_fee_bps / 25)   # on-chain tax: -1 pt per 0.25%
    if tok.gmgn_rug_ratio is not None:
        s += _pick(1.0 - tok.gmgn_rug_ratio,
                   [(0.90, 6), (0.70, 4), (0.50, 2), (0, 0)], 0)
    if tok.gmgn_is_wash_trading is True:
        s -= 15.0
    if tok.gmgn_bundler_rate is not None and tok.gmgn_bundler_rate > 0.3:
        s -= min(10.0, tok.gmgn_bundler_rate * 20)
    if tok.gmgn_insider_rate is not None and tok.gmgn_insider_rate > 0.3:
        s -= min(10.0, tok.gmgn_insider_rate * 20)

    # ---------- MOMENTUM (0-100)
    m = 0.0
    accel = (tok.vol_m5 * 12) / max(tok.vol_h1, 1.0)   # last 5m annualised vs hour
    m += _pick(accel, [(3, 25), (1.5, 18), (0.8, 10), (0, 3)], 3)
    trades_m5 = tok.buys_m5 + tok.sells_m5
    pressure = _pick(tok.buy_ratio_m5, [(0.65, 25), (0.55, 18), (0.45, 10), (0, 2)], 2)
    m += pressure * min(1.0, trades_m5 / 20.0)          # thin tape = weak signal
    if 2 <= tok.chg_m5 <= 25:
        m += 20.0                                       # healthy climb
    elif 0 <= tok.chg_m5 < 2:
        m += 10.0
    elif tok.chg_m5 > 25:
        m += 8.0                                        # you're late, chasing
    else:
        m += max(0.0, 10.0 + tok.chg_m5 / 2)
    age = tok.age_min
    m += _pick(-age if age is not None else None,
               [(-60, 10), (-240, 7), (-720, 4), (-1e9, 1)], 4)
    m += {0: 0.0, 1: 2.0, 2: 6.0}.get(len(tok.sources), 10.0)
    m += 10.0 if len(tok.smart_buyers) >= 2 else 6.0 if tok.smart_buyers else 0.0
    if tok.inflow_dumb >= 3 and not tok.inflow_proven:
        m -= min(8.0, 2.0 * tok.inflow_dumb)    # proven losers arriving = distribution
    if tok.boosts:
        m += 3.0
    if tok.socials >= 2:
        m += 2.0
    if tok.gmgn_smart_buyers:
        m += min(16.0, tok.gmgn_smart_buyers * 4.0)
        m += min(8.0, tok.gmgn_smart_buy_usd / 2500.0)
    elif tok.gmgn_smart_degen_count:
        m += min(12.0, tok.gmgn_smart_degen_count * 3.0)
    if tok.gmgn_kol_buyers:
        m += min(6.0, tok.gmgn_kol_buyers * 2.0)
        m += min(4.0, tok.gmgn_kol_buy_usd / 5000.0)
    elif tok.gmgn_renowned_count:
        m += min(5.0, tok.gmgn_renowned_count * 1.0)
    if tok.gmgn_hot_level:
        m += min(5.0, tok.gmgn_hot_level)
    if tok.gmgn_visiting_count:
        m += min(4.0, tok.gmgn_visiting_count / 50.0)
    if 12 in tok.gmgn_signal_types:
        m += 8.0                                      # smart-degen buy signal
    if tok.gmgn_signal_types & {6, 7, 11, 13}:
        m += 4.0                                      # price/CTO/platform signal
    if tok.gmgn_kline_trend_pct is not None:
        if 2 <= tok.gmgn_kline_trend_pct <= 40:
            m += 5.0
        elif tok.gmgn_kline_trend_pct > 40:
            m += 2.0                                  # moving, but chase risk
        elif tok.gmgn_kline_trend_pct < -10:
            m -= 5.0
    # first-seen anchor: bought febu at 10x above our first sighting, unaware
    # — the scanner persists the first price it EVER saw per mint, so a token
    # already 10x past that is being chased, not discovered
    if (getattr(cfg.score, "first_seen_anchor", True)
            and tok.first_seen_price and tok.price_usd
            and tok.price_usd >= 10.0 * tok.first_seen_price):
        m -= 8.0

    write_fields(tok, {"safety": round(max(0.0, min(100.0, s)), 1),
                      "momentum": round(max(0.0, min(100.0, m)), 1)},
                 source="local", received_at=time.time(),
                 allow_zero=("safety", "momentum"))
    combine(tok)

    # hard vetoes trump points
    if tok.t22_traps:
        verdict = "🔴"      # seizure/hook/soulbound: honeypot on a timer
    elif tok.freeze_renounced is False:
        verdict = "🔴"      # they can freeze your tokens. never.
    elif tok.mint_renounced is False:
        verdict = "🔴"      # they can print infinite supply. never.
    elif tok.roundtrip_pct is not None and tok.roundtrip_pct < trip_min:
        verdict = "🔴"      # you can buy but not leave
    elif tok.rug_score is not None and tok.rug_score >= 70:
        verdict = "🔴"
    elif tok.gmgn_is_honeypot is True:
        verdict = "🔴"
    elif tok.gmgn_is_wash_trading is True:
        verdict = "🔴"
    elif tok.gmgn_rug_ratio is not None and tok.gmgn_rug_ratio > 0.3:
        verdict = "🔴"
    elif (tok.safety >= cfg.score.green_safety
          and tok.momentum >= cfg.score.green_momentum
          # green demands AFFIRMATIVE proof on the on-chain axes: authorities
          # verified renounced and a sell route actually quoted — a token we
          # merely failed to check is 🟡 at best
          and tok.mint_renounced is True
          and tok.freeze_renounced is True
          and tok.roundtrip_pct is not None
          and (tok.rug_score is None or tok.rug_score < 50)
          # a manufactured tape means the "crowd" is the operator: entering
          # is volunteering to be their exit liquidity. Unknown stays allowed.
          and (tok.tape_organic is None
               or tok.tape_organic >= cfg.score.min_organic_green)):
        verdict = "🟢"
    elif tok.safety >= cfg.score.yellow_safety:
        verdict = "🟡"
    else:
        verdict = "🔴"
    write_fields(tok, {"verdict": verdict}, source="local", received_at=time.time())
