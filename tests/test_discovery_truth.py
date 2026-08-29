"""Category 1C discovery truth contracts.

Typed observation and source-result boundaries: market freshness, pair
authority, source liveness and durable acknowledgement must all derive from
validated evidence. The ten owner acceptance cases live here under
``test_acceptance_*`` names as they land task by task.
"""
import ast
import asyncio
import math
import time

import pytest

from memehound.discovery_contract import (
    MarketAuthority,
    MarketObservation,
    MergeResult,
    SourceOutcome,
    SourceResult,
    error_envelope_code,
)
from memehound.models import Token
from memehound.scanner import Scanner, apply_market_observation


def run(coro):
    return asyncio.run(coro)


def offline_scanner(cfg, monkeypatch, pairs=None, gmgn=None, audit=None):
    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    cfg._d["enrich_top_n"] = 0
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens",
                        gmgn or empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs",
                        pairs or empty_dict)
    return Scanner(cfg, rpc=object(), audit=audit)


def canonical_observation(fields, source="dex-pairs", **kwargs):
    return MarketObservation.build(
        source=source, received_at=time.time(), fields=fields, **kwargs)


# ------------------------------------------------------- Task 1: observation


def test_metadata_only_observation_has_no_market_authority():
    observation = MarketObservation.build(
        source="gmgn-rank", received_at=100.0,
        fields={"gmgn_rank": 1, "symbol": "X"})
    assert observation.market_fields == {}
    assert observation.authority is MarketAuthority.EVIDENCE_ONLY
    assert not observation.has_market_anchor
    assert observation.supporting_fields["gmgn_rank"] == 1
    assert observation.supporting_fields["symbol"] == "X"


def test_pair_market_requires_finite_positive_anchor():
    for value in (None, 0, -1, float("nan"), float("inf")):
        observation = MarketObservation.build(
            source="dex-pairs", received_at=100.0,
            fields={"price_usd": value})
        assert not observation.has_market_anchor, value
        assert observation.authority is not MarketAuthority.CANONICAL_PAIR \
            or observation.market_fields, value
        # a non-finite or non-positive number can never merge as market truth
        if value is None or (isinstance(value, float)
                             and not math.isfinite(value)):
            assert "price_usd" not in observation.market_fields, value


def test_bool_as_number_is_not_market_evidence():
    observation = MarketObservation.build(
        source="dex-pairs", received_at=100.0,
        fields={"price_usd": True, "liquidity_usd": True, "buys_m5": True})
    assert observation.market_fields == {}
    assert not observation.has_market_anchor
    assert observation.authority is MarketAuthority.EVIDENCE_ONLY


def test_malformed_pair_identity_is_dropped():
    observation = MarketObservation.build(
        source="dex-pairs", received_at=100.0,
        fields={"pair_address": 123, "dex": {"nested": True},
                "price_usd": 1.0})
    assert "pair_address" not in observation.market_fields
    assert "dex" not in observation.market_fields
    assert observation.pair_address == ""
    # the finite positive price is still a usable anchor on its own
    assert observation.has_market_anchor
    assert observation.market_fields["price_usd"] == 1.0


def test_pair_identity_alone_is_a_market_anchor():
    observation = MarketObservation.build(
        source="gecko-new", received_at=100.0,
        fields={"pair_address": "PAIR-A", "dex": "raydium"})
    assert observation.has_market_anchor
    assert observation.pair_address == "PAIR-A"
    assert observation.authority is MarketAuthority.CANONICAL_PAIR


def test_non_finite_timestamps_are_rejected():
    for bad in (float("nan"), float("inf"), -float("inf")):
        with pytest.raises(ValueError):
            MarketObservation.build(
                source="dex-pairs", received_at=bad, fields={})
    observation = MarketObservation.build(
        source="dex-pairs", received_at=100.0,
        provider_at=float("nan"), fields={"price_usd": 1.0})
    assert observation.provider_at is None
    negative = MarketObservation.build(
        source="dex-pairs", received_at=100.0,
        provider_at=-5.0, fields={"price_usd": 1.0})
    assert negative.provider_at is None


def test_non_finite_pair_created_ms_is_dropped():
    for bad in (float("nan"), float("inf"), -1, True):
        observation = MarketObservation.build(
            source="dex-pairs", received_at=100.0,
            fields={"pair_created_ms": bad, "price_usd": 1.0})
        assert "pair_created_ms" not in observation.market_fields, bad


def test_canonical_pair_sources_get_canonical_authority():
    for source in ("dex-pairs", "gecko-new", "gecko-trend"):
        observation = MarketObservation.build(
            source=source, received_at=100.0,
            fields={"pair_address": "P", "dex": "raydium",
                    "price_usd": 2.0, "symbol": "S"})
        assert observation.authority is MarketAuthority.CANONICAL_PAIR, source
        assert observation.market_fields["price_usd"] == 2.0
        assert observation.supporting_fields == {"symbol": "S"}


def test_gmgn_market_row_is_market_evidence_not_canonical():
    observation = MarketObservation.build(
        source="gmgn-trending-1h", received_at=100.0,
        fields={"pair_address": "P", "price_usd": 2.0, "gmgn_rank": 3})
    assert observation.authority is MarketAuthority.MARKET_EVIDENCE
    assert observation.has_market_anchor
    assert observation.supporting_fields == {"gmgn_rank": 3}


def test_gmgn_zero_change_row_keeps_market_fields_without_anchor():
    # rank-only rows normalize missing changes to zero: those zeros stay
    # mergeable metadata-grade market fields but carry no freshness anchor
    observation = MarketObservation.build(
        source="gmgn-trending-1h", received_at=100.0,
        fields={"chg_m5": 0.0, "chg_h1": 0.0, "gmgn_rank": 1})
    assert observation.market_fields == {"chg_m5": 0.0, "chg_h1": 0.0}
    assert not observation.has_market_anchor
    assert observation.authority is MarketAuthority.MARKET_EVIDENCE


def test_unknown_source_defaults_to_evidence_only():
    observation = MarketObservation.build(
        source="fomo:trending", received_at=100.0,
        fields={"pair_address": "FOMO-PAIR", "price_usd": 9.0,
                "liquidity_usd": 1_000_000.0, "symbol": "F"})
    assert observation.authority is MarketAuthority.EVIDENCE_ONLY
    # canonical field names never leak into the mergeable supporting bucket
    assert "price_usd" not in observation.supporting_fields
    assert "pair_address" not in observation.supporting_fields
    assert observation.supporting_fields == {"symbol": "F"}


def test_observation_field_maps_are_immutable():
    observation = MarketObservation.build(
        source="dex-pairs", received_at=100.0,
        fields={"price_usd": 1.0, "symbol": "S"})
    with pytest.raises(TypeError):
        observation.market_fields["price_usd"] = 99.0
    with pytest.raises(TypeError):
        observation.supporting_fields["symbol"] = "EVIL"


# ----------------------------------------------------- Task 1: source result


def test_source_result_ok_only_for_success_and_empty():
    ok = SourceResult(SourceOutcome.SUCCESS, {"a": 1}, 10.0, 11.0)
    empty = SourceResult(SourceOutcome.EMPTY, {}, 10.0, 11.0)
    for outcome in (SourceOutcome.INVALID, SourceOutcome.TRANSIENT,
                    SourceOutcome.REJECTED):
        bad = SourceResult(outcome, None, 10.0, 11.0, error_code="boom")
        assert not bad.ok
    assert ok.ok and empty.ok


def test_source_result_rejects_non_finite_timestamps():
    with pytest.raises(ValueError):
        SourceResult(SourceOutcome.SUCCESS, {}, float("nan"), 11.0)
    with pytest.raises(ValueError):
        SourceResult(SourceOutcome.SUCCESS, {}, 10.0, float("inf"))


def test_error_envelope_detection():
    assert error_envelope_code({"code": 403, "msg": "denied"}) == "403"
    assert error_envelope_code({"error": "rate limited"}) == "error"
    assert error_envelope_code({"code": 0, "data": []}) == ""
    assert error_envelope_code({"code": "0", "data": []}) == ""
    assert error_envelope_code({"data": [1]}) == ""
    assert error_envelope_code([1, 2]) == ""
    assert error_envelope_code(None) == ""


def test_merge_result_shape_is_frozen():
    result = MergeResult(supporting_applied=True, market_applied=False,
                         pair_changed=False, observed_at=None,
                         rejected_reason="untrusted-pair-source")
    with pytest.raises(AttributeError):
        result.market_applied = True


# --------------------------------------------- Task 2: one merge authority


def trusted_token(mint="TOK", seen=None):
    seen = time.time() - 600 if seen is None else seen
    tok = Token(mint=mint, price_usd=1.0, liquidity_usd=50_000.0,
                fdv=500_000.0, vol_m5=4_000.0, vol_h1=20_000.0,
                buys_m5=25, sells_m5=9, chg_m5=3.0, chg_h1=12.0,
                pair_address="DEX-REAL", dex="raydium", seen_at=seen)
    tok._pair_market_seen_at = seen
    return tok


def test_acceptance_metadata_cannot_refresh_market_age(cfg, monkeypatch):
    """Owner acceptance: metadata cannot refresh market age.

    A rank-only GMGN row (zeros for changes, no anchor) reaching the REAL
    scan loop must leave seen_at and the pair-market stamp untouched."""
    async def gmgn(_cfg):
        return {"META-ONLY": {
            "_sources": {"gmgn-trending-1h"},
            "symbol": "?", "pair_created_ms": 0,
            "gmgn_rank": 1, "chg_m5": 0.0, "chg_h1": 0.0,
        }}

    scanner = offline_scanner(cfg, monkeypatch, gmgn=gmgn)
    old_seen = time.time() - 600
    tok = trusted_token("META-ONLY", seen=old_seen)
    scanner.tokens[tok.mint] = tok

    run(scanner.scan())

    survivor = scanner.tokens[tok.mint]
    assert survivor.seen_at == old_seen
    assert survivor._pair_market_seen_at == old_seen
    assert survivor.gmgn_rank == 1          # the metadata itself still lands


def test_acceptance_mismatched_pool_contamination_blocked(cfg, monkeypatch):
    """Owner acceptance: mismatched-pool contamination blocked.

    A GMGN row naming a DIFFERENT pool than the trusted Dex pair cannot leak
    price, liquidity, volume, buy/sell or change fields — and with no
    canonical Dex row this scan, freshness must not move either."""
    async def gmgn(_cfg):
        return {"GUARDED": {
            "_sources": {"gmgn-hot-1h"},
            "pair_address": "GMGN-OTHER-POOL", "dex": "unknown",
            "price_usd": 999.0, "liquidity_usd": 9_999_999.0,
            "fdv": 5.0e9, "market_cap_usd": 4.0e9,
            "vol_m5": 8.8e6, "vol_h1": 9.9e6, "vol_h24": 1.0e7,
            "buys_m5": 500, "sells_m5": 1, "buys_h1": 700, "sells_h1": 2,
            "chg_m5": 44.0, "chg_h1": 99.0, "chg_h24": 400.0,
            "gmgn_rank": 2,
        }}

    scanner = offline_scanner(cfg, monkeypatch, gmgn=gmgn)
    old_seen = time.time() - 600
    tok = trusted_token("GUARDED", seen=old_seen)
    scanner.tokens[tok.mint] = tok

    run(scanner.scan())

    survivor = scanner.tokens[tok.mint]
    assert survivor.pair_address == "DEX-REAL"
    assert survivor.dex == "raydium"
    assert survivor.price_usd == 1.0
    assert survivor.liquidity_usd == 50_000.0
    assert survivor.fdv == 500_000.0
    assert survivor.vol_m5 == 4_000.0
    assert survivor.vol_h1 == 20_000.0
    assert survivor.vol_h24 == 0.0
    assert survivor.buys_m5 == 25 and survivor.sells_m5 == 9
    assert survivor.buys_h1 == 0 and survivor.sells_h1 == 0
    assert survivor.chg_m5 == 3.0 and survivor.chg_h1 == 12.0
    assert survivor.seen_at == old_seen
    assert survivor._pair_market_seen_at == old_seen
    assert survivor.gmgn_rank == 2          # supporting evidence still flows


def test_canonical_dex_can_replace_an_untrusted_gmgn_pair(cfg, monkeypatch):
    async def gmgn(_cfg):
        return {"FLIP": {
            "_sources": {"gmgn-trending-5m"},
            "pair_address": "GMGN-POOL", "dex": "meteora",
            "price_usd": 1.0, "liquidity_usd": 30_000.0,
        }}

    async def pairs(_mints):
        return {"FLIP": {
            "pair_address": "DEX-CANON", "dex": "raydium",
            "price_usd": 1.05, "liquidity_usd": 42_000.0,
        }}

    scanner = offline_scanner(cfg, monkeypatch, pairs=pairs, gmgn=gmgn)
    run(scanner.scan())

    tok = scanner.tokens["FLIP"]
    assert tok.pair_address == "DEX-CANON"
    assert tok.dex == "raydium"
    assert tok.price_usd == 1.05
    assert tok._pair_market_seen_at > 0
    assert tok.seen_at == tok._pair_market_seen_at


def test_acceptance_timestamp_regression_blocked():
    """Owner acceptance: timestamp regression blocked.

    Neither an injected older clock nor an older provider stamp may rewind
    pair-market freshness or seen_at once a newer observation exists."""
    now = time.time()
    tok = trusted_token("REWIND", seen=now - 5)
    observation = canonical_observation(
        {"pair_address": "DEX-REAL", "dex": "raydium", "price_usd": 1.1},
        provider_at=now - 4_000)
    result = apply_market_observation(tok, observation, now=now - 3_600)

    assert result.market_applied
    assert tok._pair_market_seen_at == now - 5      # never moved backward
    assert tok.seen_at == now - 5


def test_future_provider_stamp_gains_no_future_freshness():
    now = time.time()
    tok = Token(mint="FUTURE")
    observation = canonical_observation(
        {"pair_address": "P", "dex": "raydium", "price_usd": 2.0},
        provider_at=now + 9_999)
    result = apply_market_observation(tok, observation, now=now)

    assert result.observed_at == now
    assert tok._pair_market_seen_at == now          # receipt-clamped


def test_nan_and_negative_market_values_gain_no_freshness():
    now = time.time()
    tok = Token(mint="GARBAGE")
    observation = canonical_observation({
        "price_usd": float("nan"), "liquidity_usd": -5.0,
        "fdv": float("inf"), "market_cap_usd": True,
    })
    result = apply_market_observation(tok, observation, now=now)

    assert result.observed_at is None
    assert float(getattr(tok, "_pair_market_seen_at", 0.0) or 0.0) == 0.0
    assert tok.seen_at == 0.0
    assert not math.isnan(tok.price_usd or 0.0)


def test_evidence_only_observation_cannot_apply_market_fields():
    tok = trusted_token("EVIDENCE")
    before_price = tok.price_usd
    observation = canonical_observation(
        {"price_usd": 77.0, "pair_address": "FOMO-POOL", "symbol": "F"},
        source="fomo:trending")
    result = apply_market_observation(tok, observation)

    assert observation.authority is MarketAuthority.EVIDENCE_ONLY
    assert not result.market_applied
    assert result.observed_at is None
    assert result.rejected_reason == "evidence-only-source"
    assert tok.price_usd == before_price
    assert tok.pair_address == "DEX-REAL"


def test_deep_check_obeys_the_same_market_authority_as_scan(cfg, monkeypatch):
    """The plan calls this resolve_one(); on this tree the on-demand
    resolution path is Scanner.deep_check(). Same rules: a dust-pool
    downgrade is refused and gains no freshness; a same-pair refresh
    advances it."""
    responses = [
        {"DEMAND": {  # dust downgrade: must be refused entirely
            "pair_address": "DUST", "dex": "test",
            "price_usd": 90.0, "liquidity_usd": 90.0}},
        {"DEMAND": {  # honest same-pair refresh
            "pair_address": "DEX-REAL", "dex": "raydium",
            "price_usd": 1.2, "liquidity_usd": 51_000.0}},
    ]

    async def pairs(_mints):
        return responses.pop(0)

    async def no_enrich(_tok):
        return None

    scanner = offline_scanner(cfg, monkeypatch, pairs=pairs)
    monkeypatch.setattr(scanner.enricher, "enrich", no_enrich)
    old_seen = time.time() - 300
    tok = trusted_token("DEMAND", seen=old_seen)
    scanner.tokens[tok.mint] = tok

    run(scanner.deep_check("DEMAND"))
    assert tok.pair_address == "DEX-REAL"
    assert tok.price_usd == 1.0
    assert tok.seen_at == old_seen
    assert tok._pair_market_seen_at == old_seen

    run(scanner.deep_check("DEMAND"))
    assert tok.price_usd == 1.2
    assert tok.seen_at > old_seen
    assert tok._pair_market_seen_at == tok.seen_at


def test_freshness_writes_live_only_in_the_merge_authority():
    """AST tripwire: every ``seen_at``/``_pair_market_seen_at`` attribute
    write in scanner.py and sources.py must live inside one of the named
    authority functions. A new direct write anywhere else is exactly how a
    consolidation quietly regresses."""
    import memehound.scanner as scanner_module
    import memehound.sources as sources_module

    allowed = {"apply_market_observation", "_sync_seen_from_pair_market"}
    offenders = []
    for module in (scanner_module, sources_module):
        tree = ast.parse(open(module.__file__, encoding="utf-8").read())
        stack: list[str] = []

        class Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Assign(self, node):
                for target in node.targets:
                    self._check(target)
                self.generic_visit(node)

            def visit_AugAssign(self, node):
                self._check(node.target)
                self.generic_visit(node)

            def _check(self, target):
                if (isinstance(target, ast.Attribute)
                        and target.attr in ("seen_at",
                                            "_pair_market_seen_at")):
                    where = stack[-1] if stack else "<module>"
                    if where not in allowed:
                        offenders.append(
                            f"{module.__name__}.{where}:{target.lineno}")

        Visitor().visit(tree)
    assert not offenders, offenders
