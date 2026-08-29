"""Category 1C discovery truth contracts.

Typed observation and source-result boundaries: market freshness, pair
authority, source liveness and durable acknowledgement must all derive from
validated evidence. The ten owner acceptance cases live here under
``test_acceptance_*`` names as they land task by task.
"""
import math

import pytest

from memehound.discovery_contract import (
    MarketAuthority,
    MarketObservation,
    MergeResult,
    SourceOutcome,
    SourceResult,
    error_envelope_code,
)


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
