"""The radar: merge every discovery feed, enrich the leaders, rank everything."""
from __future__ import annotations

import asyncio
import time
from collections import deque

from . import safety, sources as S
from .models import Token
from .rpc import Rpc

PRUNE_AFTER_S = 24 * 3600
BARS = "▁▂▃▄▅▆▇█"
META_STOP = {"the", "coin", "token", "official", "solana", "sol", "pump",
             "fun", "and", "for", "with", "inu", "meme"}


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


def merge_pair_fields(tok: Token, fields: dict) -> None:
    """Merge feed fields onto a token, refusing a pair DOWNGRADE.

    Hot mints attract parasite pools (observed: 10 pools on one mint, nine
    holding <$250). A thin clone's fields would otherwise overwrite the real
    pool's price with fantasy prints and reset pair age — which re-arms
    fresh-green and books entries at prices that never existed."""
    new_pair = fields.get("pair_address") or ""
    if (tok.pair_address and new_pair and new_pair != tok.pair_address
            and fields.get("liquidity_usd", 0.0)
            < max(tok.liquidity_usd, 1.0) * 0.5):
        return
    same = bool(new_pair) and new_pair == tok.pair_address
    for k, v in fields.items():
        if (v or k in ("chg_m5", "chg_h1", "chg_h24")
                or (same and k in ("liquidity_usd", "price_usd",
                                   "vol_m5", "vol_h1"))):
            setattr(tok, k, v)      # a same-pair zero IS the rug signal


class Scanner:
    def __init__(self, cfg, rpc: Rpc):
        self.cfg = cfg
        self.rpc = rpc
        self.enricher = safety.Enricher(rpc, cfg)
        self.tokens: dict[str, Token] = {}
        self.history: dict[str, deque] = {}     # mint -> recent scores
        self.price_hist: dict[str, deque] = {}  # mint -> recent prices
        self.meta = MetaRadar()
        self.price_hist: dict[str, deque] = {}  # mint -> recent prices (charts)
        self.scans = 0
        self.last_scan_s = 0.0

    async def _discover(self) -> dict[str, set[str]]:
        """mint -> which feeds surfaced it (source overlap is itself a signal)."""
        profiles, boosts, newp, trend, pump = await asyncio.gather(
            S.dex_profile_mints(), S.dex_boosted_mints(),
            S.gecko_pools("new_pools"), S.gecko_pools("trending_pools"),
            S.pump_recent(),
        )
        found: dict[str, set[str]] = {}

        def add(mint, src):
            found.setdefault(mint, set()).add(src)

        for m in profiles:
            add(m, "profile")
        for m, amt in boosts.items():
            add(m, "boost")
            if m in self.tokens:
                self.tokens[m].boosts = max(self.tokens[m].boosts, amt)
        for m, fields in {**newp, **trend}.items():
            add(m, "gecko-new" if m in newp else "gecko-trend")
            tok = self.tokens.get(m) or Token(mint=m)
            merge_pair_fields(tok, fields)
            self.tokens[m] = tok
        for m in pump:
            add(m, "pumpfun")
        return found

    def _radar_ok(self, tok: Token) -> bool:
        r = self.cfg.radar
        age = tok.age_min
        return (tok.liquidity_usd >= r.min_liquidity_usd
                and tok.vol_m5 >= r.min_vol_m5_usd
                and (age is None or age <= r.max_age_min))

    async def scan(self) -> list[Token]:
        t0 = time.time()
        found = await self._discover()

        # DexScreener pair data for everything discovered this round
        fields_by_mint = await S.dex_token_pairs(list(found))
        now = time.time()
        for mint, srcs in found.items():
            tok = self.tokens.get(mint) or Token(mint=mint)
            tok.sources |= srcs
            merge_pair_fields(tok, fields_by_mint.get(mint) or {})
            tok.seen_at = now       # market fields are fresh as of this scan
            self.tokens[mint] = tok

        # rank on what we have, then deep-check the most interesting
        candidates = [t for t in self.tokens.values() if self._radar_ok(t)]
        for tok in candidates:
            safety.score(tok, self.cfg)
        candidates.sort(key=lambda t: t.score, reverse=True)
        top = candidates[: self.cfg.enrich_top_n]
        if top:
            await asyncio.gather(*(self.enricher.enrich(t) for t in top))
            for tok in top:
                safety.score(tok, self.cfg)

        # winner narratives feed the meta radar; candidates get tagged
        for tok in self.tokens.values():
            if (tok.liquidity_usd >= 15_000
                    and (tok.chg_h1 >= 40 or tok.chg_h24 >= 80)):
                self.meta.note_winner(tok)
        for tok in candidates:
            ph = self.price_hist.setdefault(tok.mint, deque(maxlen=30))
            if tok.price_usd:
                ph.append(tok.price_usd)
            tok.shakeout = shakeout_state(list(ph))
            tok.meta_heat = self.meta.heat(tok)

        # score velocity: reward tokens whose composite is climbing scan-over-scan
        for tok in candidates:
            if tok.price_usd:
                self.price_hist.setdefault(tok.mint, deque(maxlen=60)) \
                    .append(tok.price_usd)
            hist = self.history.setdefault(tok.mint, deque(maxlen=30))
            hist.append(tok.score)
            base = hist[-4] if len(hist) >= 4 else hist[0]
            tok.trend = round(tok.score - base, 1)
            if tok.trend > 0:
                tok.momentum = min(100.0, tok.momentum + min(5.0, tok.trend))
                safety.combine(tok)
            tok.spark = sparkline(hist)
        candidates.sort(key=lambda t: t.score, reverse=True)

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
        self.enricher.prune(alive)

        self.scans += 1
        self.last_scan_s = time.time() - t0
        return candidates

    async def deep_check(self, mint: str) -> Token:
        """Full workup of a single mint for the `check` command."""
        fields = await S.dex_token_pairs([mint])
        tok = self.tokens.get(mint) or Token(mint=mint)
        for k, v in (fields.get(mint) or {}).items():
            if v or k in ("chg_m5", "chg_h1", "chg_h24"):
                setattr(tok, k, v)
        tok.sources.add("manual")
        self.tokens[mint] = tok
        await self.enricher.enrich(tok)
        safety.score(tok, self.cfg)
        return tok
