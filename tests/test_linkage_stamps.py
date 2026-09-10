"""Category 2 Phase E (2H closure): the five linkage-stamp write sites.

The D report's honest debt: a fully-enriched shadow record counted five
structural ``stamps_missing`` lines — ``src:market``, ``src:top10_pct``,
``ts:mint_config``, ``ts:rug_score``, ``ts:roundtrip_pct`` — because the
value write sites landed evidence with no who/when. Phase E gives each
stamp a real write site; these pins hold every site to its law:

- the stamp follows the VALUE exactly: provenance is added, value
  semantics stay byte-identical (the top10 gmgn fallback math included),
  and a wiped/unknown value never keeps a stale stamp claiming it;
- cache-respecting timestamps: a re-land from a cache carries the FETCH
  time the cache records, never the re-land time — a cached reading must
  not look freshly observed (the gmgn_risk_age_h discipline), and the
  immutable mint-info cache keeps its first fetch stamp forever;
- ``market_src`` is written INSIDE ``apply_market_observation`` only,
  and only when market fields actually applied — an evidence-only row or
  a refused pool cannot claim the snapshot it never wrote;
- one write path per stamp (AST pin over the whole package): a second
  writer anywhere is how provenance forks from value.

Pinned RED at 83ef162, where none of the five stamps existed.
"""
import ast
import asyncio
import os
import time

from memehound import safety
from memehound.discovery_contract import MarketObservation
from memehound.models import Token
from memehound.scanner import apply_market_observation


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class StampRpc:
    """Deterministic chain reads with call counting (cache-hit proof)."""

    def __init__(self, *, top10=12.0, info=True):
        self.mint_info_calls = 0
        self.top10_calls = 0
        self._top10 = top10
        self._info = info

    async def mint_info(self, _mint):
        self.mint_info_calls += 1
        if not self._info:
            return None
        return {"mint_renounced": True, "freeze_renounced": True,
                "decimals": 9, "supply": 1_000_000_000.0,
                "token2022": False, "t22_traps": [], "xfer_fee_bps": 0}

    async def top10_pct(self, _mint, _supply):
        self.top10_calls += 1
        return self._top10

    def unavailable(self, _method):
        return False


def wire(monkeypatch, *, deep=None):
    """Offline providers behind mutable holders, so a test can flip a
    provider's answer between enrich passes without re-wiring."""
    holder = {"rug": {"score": 5, "risks": []}, "trip": 96.0}

    async def rug_summary(_mint):
        return holder["rug"]

    async def gmgn_deep(_mint, _gcfg):
        return dict(deep or {})

    async def roundtrip(_mint, _sol, **_kw):
        return holder["trip"]

    async def gecko_trades(_pair):
        return []

    async def sol_price():
        return 150.0

    monkeypatch.setattr("memehound.safety.S.rug_summary", rug_summary)
    monkeypatch.setattr("memehound.safety.S.gmgn_token_deep", gmgn_deep)
    monkeypatch.setattr("memehound.safety.S.roundtrip_pct", roundtrip)
    monkeypatch.setattr("memehound.safety.S.gecko_trades", gecko_trades)
    monkeypatch.setattr("memehound.safety.S.sol_price", sol_price)
    return holder


# ------------------------------------------------------- ts:mint_config


def test_mint_config_stamped_at_fetch_and_immutable_across_relands(
        cfg, monkeypatch):
    wire(monkeypatch)
    rpc = StampRpc()
    enricher = safety.Enricher(rpc, cfg)
    tok = Token(mint="M")
    t0 = time.time()
    run(enricher.enrich(tok))
    t1 = time.time()

    assert tok.mint_renounced is True           # the value landed
    assert t0 <= tok.mint_config_at <= t1       # stamped at the fetch
    first = tok.mint_config_at

    run(enricher.enrich(tok))
    assert rpc.mint_info_calls == 1             # immutable cache: one fetch
    # the re-land from the permanent cache must NOT look freshly read —
    # the stamp is the fetch time the cache row itself carries
    assert tok.mint_config_at == first


def test_failed_mint_info_leaves_value_and_stamp_unknown(cfg, monkeypatch):
    wire(monkeypatch)
    enricher = safety.Enricher(StampRpc(info=False, top10=None), cfg)
    tok = Token(mint="M")
    run(enricher.enrich(tok))
    assert tok.mint_renounced is None
    assert tok.mint_config_at is None           # no reading, no stamp


# --------------------------------------------------------- ts:rug_score


def test_rug_score_stamp_is_the_cache_fetch_time_not_the_land_time(
        cfg, monkeypatch):
    holder = wire(monkeypatch)
    enricher = safety.Enricher(StampRpc(), cfg)
    tok = Token(mint="M")
    t0 = time.time()
    run(enricher.enrich(tok))
    assert tok.rug_score == 5
    assert t0 <= tok.rug_score_at <= time.time()

    # the clock moves on (still inside RUG_TTL): the cache-hit re-land
    # must carry the cache's OWN fetch stamp, never "now". (Round 2
    # 2026-09-09: a receipt can no longer be rewound, so the test advances
    # the clock instead of ageing the cache stamp backwards.)
    aged, rug = enricher._rug[tok.mint]
    later = aged + 120.0
    monkeypatch.setattr(safety.time, "time", lambda: later)
    run(enricher.enrich(tok))
    assert tok.rug_score == 5
    assert tok.rug_score_at == aged

    # a failed refresh keeps the old value (unchanged behavior) — and the
    # stamp must keep testifying the OLD fetch, not the failed attempt
    holder["rug"] = None
    enricher._rug[tok.mint] = (later - safety.RUG_TTL - 10.0, rug)
    run(enricher.enrich(tok))
    assert tok.rug_score == 5
    assert tok.rug_score_at == aged


# ----------------------------------------------------- ts:roundtrip_pct


def test_roundtrip_stamp_rides_the_probe_cache_and_follows_the_value(
        cfg, monkeypatch):
    holder = wire(monkeypatch)
    enricher = safety.Enricher(StampRpc(), cfg)
    tok = Token(mint="M")
    t0 = time.time()
    run(enricher.enrich(tok))
    assert tok.roundtrip_pct == 96.0
    assert t0 <= tok.roundtrip_at <= time.time()

    aged, trip = enricher._trip[tok.mint]
    later = aged + 60.0                         # clock moves, cache does not
    monkeypatch.setattr(safety.time, "time", lambda: later)
    run(enricher.enrich(tok))
    assert tok.roundtrip_at == aged             # cache-respecting

    # a failed probe wipes the value (unchanged behavior): the stamp
    # follows it to unknown instead of vouching for a value that is gone
    holder["trip"] = None
    enricher._trip[tok.mint] = (later - safety.TRIP_TTL - 10.0, trip)
    run(enricher.enrich(tok))
    assert tok.roundtrip_pct is None
    assert tok.roundtrip_at is None


# ------------------------------------------------------- src:top10_pct


def test_top10_provenance_both_ways_with_identical_value_semantics(
        cfg, monkeypatch):
    # way 1 — the rpc holder read (scout hotspot 5, primary writer)
    wire(monkeypatch)
    enricher = safety.Enricher(StampRpc(top10=37.5), cfg)
    tok = Token(mint="M")
    run(enricher.enrich(tok))
    assert tok.top10_pct == 37.5
    assert tok.top10_src == "rpc"

    # way 2 — rpc yields nothing, the gmgn-deep rate covers (fallback
    # writer): the value math stays byte-identical, only provenance rides
    wire(monkeypatch, deep={"gmgn_top10_holder_rate": 0.4237})
    enricher = safety.Enricher(StampRpc(top10=None), cfg)
    tok = Token(mint="M2")
    run(enricher.enrich(tok))
    assert tok.top10_pct == round(0.4237 * 100, 2) == 42.37
    assert tok.top10_src == "gmgn-deep-fallback"   # labelled (cold review F7)

    # neither — the value stays unknown and the provenance stays empty:
    # a stamp without its value would be an invented reading
    wire(monkeypatch)
    enricher = safety.Enricher(StampRpc(top10=None), cfg)
    tok = Token(mint="M3")
    run(enricher.enrich(tok))
    assert tok.top10_pct is None
    assert tok.top10_src == ""


# --------------------------------------------------------- src:market


def test_market_src_written_only_on_an_actual_market_apply(cfg):
    tok = Token(mint="M")
    now = time.time()
    result = apply_market_observation(tok, MarketObservation.build(
        source="dex-pairs", received_at=now, fields={
            "pair_address": "POOL", "dex": "raydium", "price_usd": 0.001,
            "liquidity_usd": 50_000.0, "vol_m5": 4_000.0,
            "vol_h1": 20_000.0}), now=now)
    assert result.market_applied
    assert tok.market_src == "dex-pairs"

    # market-evidence row naming the SAME pool may write market fields,
    # so it may claim the snapshot it actually wrote
    result = apply_market_observation(tok, MarketObservation.build(
        source="gmgn-hot-1h", received_at=now, fields={
            "pair_address": "POOL", "liquidity_usd": 60_000.0}), now=now)
    assert result.market_applied
    assert tok.market_src == "gmgn-hot-1h"

    # a DIFFERENT pool from a market-evidence row is refused at the
    # boundary — a refused row cannot claim the snapshot
    result = apply_market_observation(tok, MarketObservation.build(
        source="gmgn-trending-5m", received_at=now, fields={
            "pair_address": "OTHER", "liquidity_usd": 70_000.0}), now=now)
    assert not result.market_applied
    assert result.rejected_reason == "untrusted-pair-source"
    assert tok.market_src == "gmgn-hot-1h"

    # evidence-only (fomo and unknown providers): market fields never
    # apply, the stamp never moves — fomo evidence cannot become the
    # market snapshot's source
    result = apply_market_observation(tok, MarketObservation.build(
        source="fomo:ws", received_at=now, fields={
            "price_usd": 9.0, "fomo_price_usd": 9.0}), now=now)
    assert result.rejected_reason == "evidence-only-source"
    assert tok.market_src == "gmgn-hot-1h"


# ----------------------------------------- one write path per stamp


STAMP_WRITE_SITES = {
    "market_src": {("scanner", "apply_market_observation")},
    "mint_config_at": {("safety", "enrich")},
    "rug_score_at": {("safety", "enrich")},
    "roundtrip_at": {("safety", "enrich")},
    "top10_src": {("safety", "enrich")},
}


def test_each_stamp_has_exactly_one_write_site_in_the_package():
    """AST tripwire (the truth-hole suite's pattern): every attribute
    STORE or write_fields dictionary entry across memehound/ must sit inside its one
    owning function — a second writer is how provenance forks from
    value. Dataclass field declarations are AnnAssign, not stores, so
    models.py stays invisible here by construction."""
    import memehound
    package_dir = os.path.dirname(os.path.abspath(memehound.__file__))
    found: dict[str, set] = {name: set() for name in STAMP_WRITE_SITES}
    for filename in sorted(os.listdir(package_dir)):
        if not filename.endswith(".py"):
            continue
        with open(os.path.join(package_dir, filename),
                  encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        stack: list[str] = []

        class Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Attribute(self, node):
                if isinstance(node.ctx, ast.Store) \
                        and node.attr in found:
                    found[node.attr].add(
                        (filename[:-3],
                         stack[-1] if stack else "<module>"))
                self.generic_visit(node)

            def visit_Call(self, node):
                if isinstance(node.func, ast.Name) and node.func.id == "write_fields":
                    values = node.args[1] if len(node.args) > 1 else next(
                        (kw.value for kw in node.keywords if kw.arg == "values"), None)
                    if isinstance(values, ast.Dict):
                        for key in values.keys:
                            if isinstance(key, ast.Constant) and key.value in found:
                                found[key.value].add(
                                    (filename[:-3], stack[-1] if stack else "<module>"))
                self.generic_visit(node)

        Visitor().visit(tree)
    assert found == STAMP_WRITE_SITES
