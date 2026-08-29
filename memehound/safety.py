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
from .discovery_contract import PAIR_MARKET_FIELDS, MarketObservation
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
    hit = gmgn_cache.lookup_bad(tok.mint)
    if hit is not None:
        ratio, age_h = hit
        tok.gmgn_rug_ratio = ratio
        tok.gmgn_rug_src = "cache"
        tok.gmgn_rug_age_h = round(age_h, 1)
        return
    # AG drain history (paid feed, harvested by agbook): the independent
    # second source of the SAME creator-rug idea, gap-fill only — it can
    # never overwrite a live or gmgn-cached verdict (both returned above),
    # and it refuses on its own conservative bar inside lookup_bad_ag.
    # The src stamp keeps every such refusal diagnosable on the evidence
    # sheet, never mistakable for a GMGN reading.
    ag = gmgn_cache.lookup_bad_ag(tok.mint)
    if ag is None:
        return
    frac, n_launches, age_h = ag
    tok.gmgn_rug_ratio = frac
    tok.gmgn_rug_src = f"cache-ag-drain:n{n_launches}"
    tok.gmgn_rug_age_h = round(age_h, 1)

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


def combine(tok: Token):
    tok.score = round(W_SAFETY * tok.safety + W_MOMENTUM * tok.momentum, 1)


class Enricher:
    def __init__(self, rpc: Rpc, cfg):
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
                      self._tape, self._gmgn):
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
                    self._mint[tok.mint] = info
            if info:
                tok.mint_renounced = info["mint_renounced"]
                tok.freeze_renounced = info["freeze_renounced"]
                tok.decimals = info["decimals"]
                tok.supply = info["supply"]
                tok.token2022 = info.get("token2022")
                tok.t22_traps = info.get("t22_traps") or []
                tok.xfer_fee_bps = info.get("xfer_fee_bps") or 0

            at, rug = self._rug.get(tok.mint, (0.0, None))
            if now - at > RUG_TTL:
                rug = await S.rug_summary(tok.mint)
                self._rug[tok.mint] = (now, rug)
            if rug:
                tok.rug_score = rug["score"]
                tok.rug_risks = rug["risks"]

            ttl = float(getattr(self.cfg.gmgn, "deep_ttl_s", 600))
            fetched_at, gmgn = self._gmgn.get(tok.mint, (0.0, {}))
            allowed = self.gmgn_deep_allowed
            may_fetch_gmgn = allowed is None or tok.mint in allowed
            if may_fetch_gmgn and now - fetched_at > ttl:
                gmgn = await S.gmgn_token_deep(tok.mint, self.cfg.gmgn)
                fetched_at = time.time()
                self._gmgn[tok.mint] = (fetched_at, gmgn or {})
            pair_market_at = float(getattr(tok, "_pair_market_seen_at", 0.0)
                                   or 0.0)
            pair_market_fresh = now - pair_market_at <= PAIR_MARKET_FRESH_TTL
            market_bearing: dict = {}
            for key, value in (gmgn or {}).items():
                if value is None:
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
                    tok.gmgn_signal_types |= set(value)
                elif (value or isinstance(value, bool)
                      or key in ("chg_m5", "chg_h1", "chg_h24")):
                    setattr(tok, key, value)
            if market_bearing:
                # Market-bearing deep fields go through the ONE merge
                # authority (1C validator WARN-1): a deep row naming a
                # different pool than the trusted pair merged via raw
                # setattr here, and one poisoned enrich made the authority
                # reject the REAL Dex pool as a downgrade. GMGN authority
                # rules now apply — same pool (or no trusted pair) only,
                # never pair trust — and the merge is stamped with the
                # provider FETCH time, so a cached row re-applied later
                # can never invent market freshness. Supporting and
                # security fields keep the legacy path above.
                from .scanner import apply_market_observation
                apply_market_observation(
                    tok,
                    MarketObservation.build(
                        source="gmgn-deep", received_at=fetched_at,
                        fields=market_bearing),
                    now=fetched_at)
            if (gmgn or {}).get("gmgn_rug_ratio") is not None:
                # a live number arrived (possibly over an earlier cache fill):
                # live always wins and clears the cache stamp
                tok.gmgn_rug_src = ""
                tok.gmgn_rug_age_h = None
            _rug_cache_fallback(tok, self.cfg, may_fetch_gmgn, gmgn)

            at, pct = self._top10.get(tok.mint, (0.0, None))
            hrpc = self.holder_rpc or self.rpc
            if (now - at > HOLDER_TTL and tok.supply
                    and not hrpc.unavailable("getTokenLargestAccounts")):
                pct = await hrpc.top10_pct(tok.mint, tok.supply)
                self._top10[tok.mint] = (now, pct)
            tok.top10_pct = pct
            if tok.top10_pct is None and tok.gmgn_top10_holder_rate is not None:
                tok.top10_pct = round(tok.gmgn_top10_holder_rate * 100, 2)

            at, trip = self._trip.get(tok.mint, (0.0, None))
            if now - at > TRIP_TTL:
                trip = await S.roundtrip_pct(
                    tok.mint, self.cfg.honeypot.probe_sol,
                    lane=FREE_CANDIDATES, priority="candidate_enrichment")
                self._trip[tok.mint] = (now, trip)
            tok.roundtrip_pct = trip

            at, cached = self._tape.get(tok.mint, (0.0, None))
            # the streamed window is free local math -> rescore every scan
            # when it's rich enough; gecko stays the (rate-capped) fallback
            # at the old 240s cadence. Same analyze()/inflow() either way —
            # the transport changes, the fingerprint math never does.
            stream = None
            if self.tape_window is not None and tok.mint:
                stream = self.tape_window.snapshot(
                    tok.mint, await S.sol_price() or 0.0, now)
            if stream is not None or (tok.pair_address
                                      and now - at > TAPE_TTL):
                trades = stream
                if trades is not None:
                    tok.tape_src = "stream"
                elif tok.pair_address and (
                        self.gecko_tape_allowed is None
                        or tok.mint in self.gecko_tape_allowed):
                    trades = await S.gecko_trades(tok.pair_address)
                    tok.tape_src = "gecko"
                if trades is not None:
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
                    self._tape[tok.mint] = (now, cached)
            organic, flow, whale, ms = (
                (*cached, None) if cached and len(cached) == 3
                else cached if cached and len(cached) == 4
                else (None, None, 0.0, None))
            tok.tape_organic = organic
            tok.whale_buy = round(whale, 2)
            if ms is not None:
                tok.whale_net_sol = ms["whale_net_sol"]
                tok.dolphin_net_sol = ms["dolphin_net_sol"]
                tok.large_buyers = ms["large_buyers"]
                tok.flow_breadth = ms["flow_breadth"]
                tok.phase = marketstructure.classify_phase(
                    ms, tok.chg_h1, tok.vol_m5, tok.vol_h1,
                    min_trades_met=bool(ms.get("_thick")))
            if flow:
                tok.inflow_proven = flow["proven"]
                tok.inflow_promising = flow["promising"]
                tok.inflow_dumb = flow["dumb"]
                tok.smart_buyers |= set(flow["proven"])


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

    tok.safety = round(max(0.0, min(100.0, s)), 1)
    tok.momentum = round(max(0.0, min(100.0, m)), 1)
    combine(tok)

    # hard vetoes trump points
    if tok.t22_traps:
        tok.verdict = "🔴"      # seizure/hook/soulbound: honeypot on a timer
    elif tok.freeze_renounced is False:
        tok.verdict = "🔴"      # they can freeze your tokens. never.
    elif tok.mint_renounced is False:
        tok.verdict = "🔴"      # they can print infinite supply. never.
    elif tok.roundtrip_pct is not None and tok.roundtrip_pct < trip_min:
        tok.verdict = "🔴"      # you can buy but not leave
    elif tok.rug_score is not None and tok.rug_score >= 70:
        tok.verdict = "🔴"
    elif tok.gmgn_is_honeypot is True:
        tok.verdict = "🔴"
    elif tok.gmgn_is_wash_trading is True:
        tok.verdict = "🔴"
    elif tok.gmgn_rug_ratio is not None and tok.gmgn_rug_ratio > 0.3:
        tok.verdict = "🔴"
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
        tok.verdict = "🟢"
    elif tok.safety >= cfg.score.yellow_safety:
        tok.verdict = "🟡"
    else:
        tok.verdict = "🔴"
