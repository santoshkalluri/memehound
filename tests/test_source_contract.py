"""Category 2A source-contract matrix pins.

One attack per rule. The matrix must encode TODAY's writer behavior
(sources.py + safety.py), never the spec's aspiration, and
``may_overwrite`` must rank provider permission exactly as the authority
examples demand: Jupiter beats DexScreener on executable price,
DexScreener beats Fomo on pool identity, nothing beats RPC on
authorities while its reading stands.
"""
import ast

import pytest

from memehound.source_contract import (
    CONSUMERS,
    DEXSCREENER,
    FIELD_CONTRACTS,
    FOMO,
    GECKOTERMINAL,
    GMGN,
    JUPITER,
    PROVIDERS,
    PUMPPORTAL,
    RPC,
    RUGCHECK,
    SOCIAL,
    TAPE,
    contract_for,
    may_overwrite,
)


def test_unknown_field_is_refused_loudly():
    with pytest.raises(KeyError):
        contract_for("no_such_field")
    with pytest.raises(KeyError):
        may_overwrite("no_such_field", DEXSCREENER, JUPITER,
                      incumbent_is_fresh=True)


def test_jupiter_beats_dexscreener_on_executable_price():
    assert may_overwrite("exec_price_usd", DEXSCREENER, JUPITER,
                         incumbent_is_fresh=True)
    # the feed print may only stand in while the Jupiter mark is stale
    # (Position.price_src "feed-fallback" booking path)
    assert not may_overwrite("exec_price_usd", JUPITER, DEXSCREENER,
                             incumbent_is_fresh=True)
    assert may_overwrite("exec_price_usd", JUPITER, DEXSCREENER,
                         incumbent_is_fresh=False)


def test_dexscreener_beats_fomo_on_pool_identity():
    contract = contract_for("pair_address")
    assert contract.primary == DEXSCREENER
    assert FOMO not in contract.providers
    assert may_overwrite("pair_address", FOMO, DEXSCREENER,
                         incumbent_is_fresh=True)
    # fomo is not a permitted pool-identity writer at all — not even
    # against a stale incumbent
    assert not may_overwrite("pair_address", DEXSCREENER, FOMO,
                             incumbent_is_fresh=False)


def test_nothing_beats_rpc_on_authorities_while_fresh():
    for field in ("mint_renounced", "freeze_renounced"):
        assert contract_for(field).providers == (RPC,)
        for challenger in sorted(PROVIDERS - {RPC}):
            assert not may_overwrite(field, RPC, challenger,
                                     incumbent_is_fresh=True), challenger
            # authorities have NO fallback provider: gmgn "renounced" is
            # deliberately blocked in safety.enrich (chain-only rule)
            assert not may_overwrite(field, RPC, challenger,
                                     incumbent_is_fresh=False), challenger
        # the chain itself may correct its own reading (renounce happens
        # on-chain after launch)
        assert may_overwrite(field, RPC, RPC, incumbent_is_fresh=True)


def test_secondary_market_source_defers_to_fresh_dexscreener():
    for challenger in (GECKOTERMINAL, GMGN):
        assert not may_overwrite("price_usd", DEXSCREENER, challenger,
                                 incumbent_is_fresh=True), challenger
        assert may_overwrite("price_usd", DEXSCREENER, challenger,
                             incumbent_is_fresh=False), challenger
    # the primary displaces a fallback's value even while it is fresh
    assert may_overwrite("price_usd", GECKOTERMINAL, DEXSCREENER,
                         incumbent_is_fresh=True)


def test_top10_falls_back_to_gmgn_only_when_rpc_reading_is_gone():
    # safety.enrich: tok.top10_pct = rpc reading; gmgn rate*100 fills only
    # when the rpc side answered None
    assert contract_for("top10_pct").providers == (RPC, GMGN)
    assert not may_overwrite("top10_pct", RPC, GMGN, incumbent_is_fresh=True)
    assert may_overwrite("top10_pct", RPC, GMGN, incumbent_is_fresh=False)


def test_matrix_reflects_current_writers_not_the_spec():
    assert contract_for("price_usd").providers == (
        DEXSCREENER, GECKOTERMINAL, GMGN)
    assert contract_for("rug_score").providers == (RUGCHECK,)
    assert contract_for("roundtrip_pct").providers == (JUPITER,)
    assert contract_for("tape_organic").providers == (TAPE, GECKOTERMINAL)
    assert contract_for("gmgn_rug_ratio").providers == (GMGN, SOCIAL)
    assert contract_for("in_roster").primary == SOCIAL
    assert contract_for("supply").providers == (RPC,)


def test_zero_semantics_match_the_merge_code():
    # merge_pair_fields refuses a bare zero price/volume/count; a zero
    # market cap is the virtual-curve marker and REFUSED at the merge
    # since 2B hole 1 (this pin flipped consciously with that fix), zero
    # change is a real reading, zero roundtrip is "buy but never leave"
    assert contract_for("price_usd").zero_valid is False
    assert contract_for("buys_m5").zero_valid is False
    assert contract_for("market_cap_usd").zero_valid is False
    assert contract_for("chg_h1").zero_valid is True
    assert contract_for("roundtrip_pct").zero_valid is True
    assert contract_for("mint_renounced").zero_valid is True


def test_fomo_writes_namespaced_evidence_not_canonical_or_executable_fields():
    from memehound.fomo_evidence import DEFAULT_FRESHNESS_S

    fields = {'fomo_price_usd', 'fomo_market_cap_usd', 'fomo_liquidity_usd',
              'fomo_source', 'fomo_generation', 'fomo_received_at',
              'fomo_source_at', 'fomo_block_number'}
    assert {row.field for row in FIELD_CONTRACTS.values()
            if FOMO in row.providers} == fields
    for field in fields:
        row = contract_for(field)
        assert row.providers == (FOMO,)
        assert row.consumers == ('evidence-card',)
        if field.endswith('_usd'):
            assert row.freshness_limit_s == DEFAULT_FRESHNESS_S
            assert not row.zero_valid
    for row in FIELD_CONTRACTS.values():
        assert PUMPPORTAL not in row.providers, row.field


def test_matrix_hygiene():
    assert FIELD_CONTRACTS
    for field, row in FIELD_CONTRACTS.items():
        assert row.field == field
        assert row.primary in PROVIDERS, field
        assert set(row.fallbacks) <= PROVIDERS, field
        assert row.primary not in row.fallbacks, field
        assert len(set(row.fallbacks)) == len(row.fallbacks), field
        assert row.consumers, field
        assert set(row.consumers) <= CONSUMERS, field
        assert isinstance(row.zero_valid, bool), field
        assert row.freshness_limit_s is None or row.freshness_limit_s > 0, \
            field
        assert isinstance(row.units, str) and row.units, field


def test_contract_module_imports_nothing_hot():
    """The matrix is pure data: stdlib imports only, no I/O modules."""
    import memehound.source_contract as module

    allowed = {"__future__", "dataclasses", "enum", "typing"}
    with open(module.__file__, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            roots = [(node.module or "").split(".")[0]]
        else:
            continue
        for root in roots:
            assert root in allowed, f"forbidden import: {root}"
