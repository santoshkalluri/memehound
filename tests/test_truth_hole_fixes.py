"""Category 2 Phase B1: the three live truth-corruption holes, replayed.

Each test first reproduces a corruption the scout dossier proved against
today's daemon (category-2-scout-inventories-2026-08-31.md, C2 hotspots
1-3), then pins the 2B rule that refuses it:

1. a ZERO market cap is definitional (virtual-curve marker), never a
   reading — it must not erase another provider's real number and must
   not fill an empty slot as 0;
2. an ABSENT change percent is unknown, never 0.0 — None never merges,
   while a PRESENT 0.0 stays a legitimate flat reading;
3. a gmgn_token_deep payload may only deliver the keys the deep fetch
   actually produces, identity fills but never displaces a canonical
   value, and the hard verdict-veto fields land with src/age provenance.

The deliberate same-pair zero semantics (liquidity/price/vol rug signal,
curve-phase liquidity skip) are pinned UNCHANGED alongside.
"""
import ast
import asyncio
import time

from memehound import safety, sources as S
from memehound.discovery_contract import MarketObservation
from memehound.models import Token
from memehound.scanner import apply_market_observation, merge_pair_fields


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def dex_merged_token(mint="MINT", mcap=1_000_000.0, chg_h24=400.0):
    """A token whose market truth arrived from the canonical Dex row."""
    tok = Token(mint=mint)
    now = time.time()
    result = apply_market_observation(tok, MarketObservation.build(
        source="dex-pairs", received_at=now, fields={
            "pair_address": "POOL", "dex": "raydium",
            "price_usd": 0.001, "liquidity_usd": 50_000.0,
            "fdv": mcap, "market_cap_usd": mcap, "vol_m5": 4_000.0,
            "vol_h1": 20_000.0, "chg_m5": 3.0, "chg_h1": 12.0,
            "chg_h24": chg_h24,
        }), now=now)
    assert result.market_applied and tok.market_cap_usd == mcap
    return tok


# ------------------------------------------------ hole 1: market_cap_usd


def test_gmgn_definitional_zero_cannot_erase_real_dex_mcap():
    """C2 hotspot 1, gmgn->dex direction: a zero market cap arriving from
    a market-evidence row must die at the merge boundary itself — the
    incidental _merge_gmgn positivity filter upstream is not the law."""
    tok = dex_merged_token(mcap=1_000_000.0)
    result = apply_market_observation(tok, MarketObservation.build(
        source="gmgn-hot-1h", received_at=time.time(), fields={
            "pair_address": "POOL", "market_cap_usd": 0.0,
            "liquidity_usd": 60_000.0,
        }))
    assert result.market_applied            # the row itself is welcome
    assert tok.liquidity_usd == 60_000.0    # real readings merged
    assert tok.market_cap_usd == 1_000_000.0    # the zero did not


def test_dex_virtual_curve_zero_cannot_erase_real_gmgn_mcap():
    """C2 hotspot 1, dex->gmgn direction, through the REAL adapter: a
    dyn-labeled pair zeroes marketCap definitionally (sources.py
    _pair_market_cap); that zero must not erase the sitting real number."""
    tok = Token(mint="MINT")
    apply_market_observation(tok, MarketObservation.build(
        source="gmgn-trending-5m", received_at=time.time(), fields={
            "pair_address": "POOL", "price_usd": 0.002,
            "liquidity_usd": 30_000.0, "market_cap_usd": 800_000.0,
        }))
    assert tok.market_cap_usd == 800_000.0

    fields = S.pair_to_fields({
        "chainId": "solana", "pairAddress": "POOL", "dexId": "meteoradbc",
        "labels": ["DYN"], "baseToken": {"address": "MINT", "symbol": "X",
                                         "name": "X"},
        "priceUsd": "0.0021", "liquidity": {"usd": 31_000},
        "fdv": 810_000, "marketCap": 810_000,
    })
    assert fields["market_cap_usd"] == 0.0      # the definitional marker
    result = apply_market_observation(tok, MarketObservation.build(
        source="dex-pairs", received_at=time.time(), fields=fields))
    assert result.market_applied
    assert tok.price_usd == 0.0021              # the row merged
    assert tok.market_cap_usd == 800_000.0      # the zero did not


def test_gecko_absent_mcap_coerced_zero_cannot_erase_real_dex_mcap():
    """Gecko serves market_cap_usd null on young pools; _f coerces that to
    0.0 and the canonical whole-row merge stamped it over Dex's number."""
    tok = dex_merged_token(mcap=1_000_000.0)
    result = apply_market_observation(tok, MarketObservation.build(
        source="gecko-new", received_at=time.time(), fields={
            "pair_address": "POOL", "dex": "gecko", "price_usd": 0.0011,
            "liquidity_usd": 52_000.0, "market_cap_usd": 0.0,
        }))
    assert result.market_applied
    assert tok.price_usd == 0.0011
    assert tok.market_cap_usd == 1_000_000.0


def test_zero_mcap_never_fills_an_empty_slot_as_a_reading():
    """Phase A law: missing stays unknown. A row carrying only the
    definitional zero is not an apply — it must not count as one."""
    tok = Token(mint="MINT")
    assert not merge_pair_fields(tok, {"market_cap_usd": 0.0})
    assert tok.market_cap_usd == 0.0            # still the unknown default


def test_same_pair_zero_rug_semantics_unchanged():
    """The DELIBERATE same-pair zero signals stay exactly as they are:
    liquidity/price/vol zeros on the SAME graduated pair are the rug;
    curve-phase liquidity zero stays "no data" (HOPIUM); market_cap_usd
    was never part of that list and no longer rides through with it."""
    tok = Token(mint="RUG", pair_address="P1", dex="raydium",
                price_usd=1.0, liquidity_usd=40_000.0, vol_m5=5_000.0,
                market_cap_usd=1e6)
    assert merge_pair_fields(tok, {
        "pair_address": "P1", "dex": "raydium", "liquidity_usd": 0.0,
        "price_usd": 0.0, "vol_m5": 0.0, "market_cap_usd": 0.0,
    })
    assert tok.liquidity_usd == 0.0             # drained: the rug signal
    assert tok.price_usd == 0.0
    assert tok.vol_m5 == 0.0
    assert tok.market_cap_usd == 1e6            # mcap zero stays unknown

    curve = Token(mint="CURVE", pair_address="P2", dex="pumpfun",
                  liquidity_usd=8_000.0)
    assert merge_pair_fields(curve, {
        "pair_address": "P2", "dex": "pumpfun", "price_usd": 0.001,
        "liquidity_usd": 0.0,
    })
    assert curve.liquidity_usd == 8_000.0       # curve zero = no data


# ------------------------------------------------------ hole 2: chg_*


def test_gmgn_row_missing_chg_cannot_flatten_real_dex_reading():
    """C2 hotspot 2 replayed through the real lane builder: a GMGN 24h row
    MISSING price_change_percent coerced to chg_h24=0.0 and overwrote the
    real Dex day-move — the very field _reexamine_candidates gates on."""
    row = {"address": "MINT", "symbol": "GM", "price": 0.001,
           "liquidity": 60_000, "market_cap": 200_000, "volume": 30_000,
           "buys": 3, "sells": 2, "rank": 5,
           "biggest_pool_address": "POOL"}
    fields = S._rank_fields(row, "gmgn-trending", "24h")
    out: dict = {}
    S._merge_gmgn(out, "MINT", fields, "gmgn-trending-24h")
    merged = {k: v for k, v in out["MINT"].items() if k != "_sources"}

    tok = dex_merged_token(chg_h24=400.0)
    result = apply_market_observation(tok, MarketObservation.build(
        source="gmgn-trending-24h", received_at=time.time(),
        fields=merged))
    assert result.market_applied
    assert tok.vol_h24 == 30_000.0              # the real readings merged
    # the absent percents did not become flat lines over real readings —
    # tok.chg_h24 is exactly what _reexamine_candidates reads next scan
    assert tok.chg_h24 == 400.0
    assert tok.chg_m5 == 3.0 and tok.chg_h1 == 12.0


def test_gmgn_present_zero_chg_is_a_real_flat_reading_and_merges():
    row = {"address": "MINT", "symbol": "GM", "price": 0.001,
           "liquidity": 60_000, "market_cap": 200_000, "volume": 30_000,
           "buys": 3, "sells": 2, "rank": 5,
           "price_change_percent": 0,          # PRESENT, genuinely flat
           "biggest_pool_address": "POOL"}
    fields = S._rank_fields(row, "gmgn-trending", "24h")
    out: dict = {}
    S._merge_gmgn(out, "MINT", fields, "gmgn-trending-24h")
    merged = {k: v for k, v in out["MINT"].items() if k != "_sources"}
    assert merged["chg_h24"] == 0.0

    tok = dex_merged_token(chg_h24=400.0)
    apply_market_observation(tok, MarketObservation.build(
        source="gmgn-trending-24h", received_at=time.time(),
        fields=merged))
    assert tok.chg_h24 == 0.0                   # flat reading: merges


def test_dex_row_missing_chg_keys_cannot_flatten_real_readings():
    """Same absent-vs-zero confusion in the canonical adapter: a young
    pair's priceChange map often lacks h1/h24 — coerced zeros rode the
    whole-row merge over real readings."""
    fields = S.pair_to_fields({
        "chainId": "solana", "pairAddress": "POOL", "dexId": "raydium",
        "baseToken": {"address": "MINT", "symbol": "X", "name": "X"},
        "priceUsd": "0.0012", "liquidity": {"usd": 51_000},
        "fdv": 900_000, "marketCap": 900_000,
        "priceChange": {"m5": 1.5},             # h1/h24 ABSENT
    })
    assert fields["chg_m5"] == 1.5

    tok = dex_merged_token(chg_h24=400.0)
    result = apply_market_observation(tok, MarketObservation.build(
        source="dex-pairs", received_at=time.time(), fields=fields))
    assert result.market_applied
    assert tok.chg_m5 == 1.5                    # present reading merged
    assert tok.chg_h1 == 12.0                   # absent stayed unknown
    assert tok.chg_h24 == 400.0


def test_none_chg_never_merges_at_the_boundary_itself():
    """The merge refuses None directly: the rule must hold even for a
    hand-built fields dict that bypasses every adapter."""
    tok = Token(mint="MINT", chg_h24=400.0, chg_m5=3.0)
    assert not merge_pair_fields(tok, {"chg_h24": None, "chg_m5": None})
    assert tok.chg_h24 == 400.0 and tok.chg_m5 == 3.0


# ------------------------------------------- hole 3: gmgn-deep raw setattr


class _EnrichRpc:
    async def mint_info(self, _mint):
        return None

    def unavailable(self, _method):
        return True


def offline_enricher(cfg, monkeypatch, deep_payload):
    async def none(*_args, **_kwargs):
        return None

    async def zero(*_args, **_kwargs):
        return 0.0

    async def no_trades(*_args):
        return []

    async def deep(_mint, _gcfg):
        return deep_payload

    monkeypatch.setattr("memehound.safety.S.rug_summary", none)
    monkeypatch.setattr("memehound.safety.S.gmgn_token_deep", deep)
    monkeypatch.setattr("memehound.safety.S.roundtrip_pct", none)
    monkeypatch.setattr("memehound.safety.S.gecko_trades", no_trades)
    monkeypatch.setattr("memehound.safety.S.sol_price", zero)
    return safety.Enricher(_EnrichRpc(), cfg)


def test_forged_deep_identity_cannot_displace_canonical_values(
        cfg, monkeypatch):
    """C2 hotspot 3: symbol/name/socials/websites landed via raw setattr
    over whatever the canonical pair source delivered. 2A matrix rows
    (dexscreener primary, gmgn last, no expiry): gmgn may fill an empty
    slot, never displace a held canonical value."""
    enricher = offline_enricher(cfg, monkeypatch, {
        "symbol": "SCAM", "name": "Scam Coin", "socials": 3,
        "websites": 2, "gmgn_holder_count": 77,
    })
    tok = Token(mint="M", symbol="REAL", name="Real Coin", socials=2,
                websites=1, pair_address="POOL", dex="raydium")
    tok._pair_market_seen_at = time.time()      # canonical row has merged
    run(enricher.enrich(tok))

    assert tok.symbol == "REAL"
    assert tok.name == "Real Coin"
    assert tok.socials == 2 and tok.websites == 1
    assert tok.gmgn_holder_count == 77          # gmgn's own family lands


def test_deep_identity_still_fills_empty_slots(cfg, monkeypatch):
    enricher = offline_enricher(cfg, monkeypatch, {
        "symbol": "GM", "name": "GM Coin", "socials": 1, "websites": 1,
    })
    tok = Token(mint="M", pair_address="POOL", dex="raydium")
    tok._pair_market_seen_at = time.time()
    run(enricher.enrich(tok))
    assert tok.symbol == "GM" and tok.name == "GM Coin"
    assert tok.socials == 1 and tok.websites == 1


def test_deep_identity_refreshes_its_own_gmgn_discovered_token(
        cfg, monkeypatch):
    """No canonical pair source ever merged: gmgn is the identity provider
    and may refresh its own values (matrix: a provider always refreshes
    itself)."""
    enricher = offline_enricher(cfg, monkeypatch, {"symbol": "NEW"})
    tok = Token(mint="M", symbol="OLD")
    run(enricher.enrich(tok))
    assert tok.symbol == "NEW"


def test_verdict_veto_fields_land_unchanged_with_src_and_age(
        cfg, monkeypatch):
    """Regression bar: the safety gates still see exactly today's values —
    only the who/when stamps are new (the gmgn_rug_ratio ladder's shape)."""
    enricher = offline_enricher(cfg, monkeypatch, {
        "gmgn_is_honeypot": True, "gmgn_is_wash_trading": False,
        "gmgn_top10_holder_rate": 0.42, "gmgn_bundler_rate": 0.55,
        "gmgn_insider_rate": 0.61, "gmgn_rug_ratio": 0.05,
    })
    tok = Token(mint="M", symbol="T")
    run(enricher.enrich(tok))

    assert tok.gmgn_is_honeypot is True
    assert tok.gmgn_is_wash_trading is False
    assert tok.gmgn_top10_holder_rate == 0.42
    assert tok.gmgn_bundler_rate == 0.55
    assert tok.gmgn_insider_rate == 0.61
    assert tok.gmgn_rug_ratio == 0.05
    assert tok.gmgn_risk_src == "gmgn-deep"     # who
    assert tok.gmgn_risk_age_h is not None      # when
    assert tok.gmgn_risk_age_h >= 0.0

    safety.score(tok, cfg)
    assert tok.verdict == "🔴"                  # the veto still fires


def test_no_veto_evidence_means_no_risk_stamp(cfg, monkeypatch):
    enricher = offline_enricher(cfg, monkeypatch, {"gmgn_holder_count": 5})
    tok = Token(mint="M", symbol="T")
    run(enricher.enrich(tok))
    assert tok.gmgn_risk_src == ""
    assert tok.gmgn_risk_age_h is None


def test_non_whitelisted_deep_keys_are_dropped_and_counted(
        cfg, monkeypatch):
    """A payload must never name its way onto arbitrary Token attributes:
    unknown keys are quarantined and counted, mirroring the discovery
    contract's reserved-key pattern. "__class__" would have CRASHED the
    old raw setattr; "verdict" would have forged a green until the next
    score pass."""
    before = dict(safety.gmgn_deep_drop_counts())
    enricher = offline_enricher(cfg, monkeypatch, {
        "__class__": "boom", "positions": ["x"], "verdict": "🟢",
        "totally_random": 7, "gmgn_holder_count": 9,
    })
    tok = Token(mint="M", symbol="T")
    run(enricher.enrich(tok))

    assert tok.gmgn_holder_count == 9           # legitimate key lands
    assert isinstance(tok, Token)               # __class__ never applied
    assert not hasattr(tok, "totally_random")
    assert not hasattr(tok, "positions")
    assert tok.verdict == "🔴"                  # untouched default
    after = safety.gmgn_deep_drop_counts()
    for key in ("__class__", "positions", "verdict", "totally_random"):
        assert after.get(key, 0) == before.get(key, 0) + 1


def test_renounced_authority_carve_out_stays_byte_identical(
        cfg, monkeypatch):
    enricher = offline_enricher(cfg, monkeypatch, {
        "mint_renounced": True, "freeze_renounced": True,
        "gmgn_rug_ratio": 0.05,
    })
    tok = Token(mint="M", symbol="T")
    run(enricher.enrich(tok))
    assert tok.mint_renounced is None           # chain-only, still refused
    assert tok.freeze_renounced is None
    assert tok.gmgn_rug_ratio == 0.05


def test_deep_market_fields_still_route_through_the_merge_authority(
        cfg, monkeypatch):
    """The WARN-1 fix stays: market-bearing deep fields go through
    apply_market_observation only, and a fresh pair market is never
    rewound by the deep row."""
    enricher = offline_enricher(cfg, monkeypatch, {
        "price_usd": 4.82, "liquidity_usd": 175_856.55,
        "pair_address": "OTHER", "dex": "raydium",
        "gmgn_holder_count": 4,
    })
    tok = Token(mint="M", symbol="T", price_usd=0.001,
                liquidity_usd=40_000.0, pair_address="POOL", dex="pumpfun")
    tok._pair_market_seen_at = time.time()      # FRESH pair market
    run(enricher.enrich(tok))
    assert tok.price_usd == 0.001
    assert tok.liquidity_usd == 40_000.0
    assert tok.pair_address == "POOL" and tok.dex == "pumpfun"
    assert tok.gmgn_holder_count == 4


def test_no_unguarded_dynamic_setattr_remains_in_the_deep_apply_path():
    """AST tripwire (the 1C freshness-write pattern): every setattr whose
    attribute name is not a string literal must live inside the one
    whitelist-gated apply function — a new dynamic-setattr loop anywhere
    else in the enricher is exactly how this hole reopens."""
    allowed = {"_apply_gmgn_deep"}
    with open(safety.__file__, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    stack: list[str] = []
    offenders = []
    gate_seen = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            stack.append(node.name)
            self.generic_visit(node)
            stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            name = node.func.id if isinstance(node.func, ast.Name) else ""
            if name == "setattr":
                key = node.args[1] if len(node.args) > 1 else None
                if not isinstance(key, ast.Constant):
                    where = stack[-1] if stack else "<module>"
                    if where not in allowed:
                        offenders.append(f"{where}:{node.lineno}")
            self.generic_visit(node)

        def visit_Compare(self, node):
            if (stack and stack[-1] in allowed
                    and any(isinstance(op, (ast.In, ast.NotIn))
                            for op in node.ops)):
                for cmp in node.comparators:
                    if (isinstance(cmp, ast.Name)
                            and cmp.id == "GMGN_DEEP_ALLOWED"):
                        gate_seen.append(node.lineno)
            self.generic_visit(node)

    Visitor().visit(tree)
    assert not offenders, offenders
    assert gate_seen, "the deep apply path lost its whitelist gate"
