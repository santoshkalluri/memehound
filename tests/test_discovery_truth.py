"""Category 1C discovery truth contracts.

Typed observation and source-result boundaries: market freshness, pair
authority, source liveness and durable acknowledgement must all derive from
validated evidence. The ten owner acceptance cases live here under
``test_acceptance_*`` names as they land task by task.
"""
import ast
import asyncio
import json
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


def test_pair_identity_alone_is_not_a_freshness_anchor():
    """Audit FIX-2 — BEHAVIOR CHANGE from the old pre-1C parity pin
    (this test previously asserted the opposite under the name
    ``test_pair_identity_alone_is_a_market_anchor``). A bare pair
    identity ({dex, pair_address} with no valuation) let
    apply_market_observation stamp freshness onto a RETAINED OLD PRICE —
    violating 1C's own purpose line, "metadata cannot make an old price
    look fresh". Identity still merges as identity (and may satisfy
    pair-switch logic), but only a finite positive VALUATION
    (price/liquidity/volume/mcap) anchors freshness."""
    observation = MarketObservation.build(
        source="gecko-new", received_at=100.0,
        fields={"pair_address": "PAIR-A", "dex": "raydium"})
    assert not observation.has_market_anchor
    assert observation.pair_address == "PAIR-A"          # identity kept
    assert observation.authority is MarketAuthority.CANONICAL_PAIR
    assert observation.market_fields["pair_address"] == "PAIR-A"


def test_finite_positive_volume_is_a_valuation_anchor():
    """FIX-2 companion: volume is a market reading — a finite positive
    volume anchors freshness like price/liquidity/mcap do."""
    observation = MarketObservation.build(
        source="dex-pairs", received_at=100.0, fields={"vol_m5": 500.0})
    assert observation.has_market_anchor
    zero = MarketObservation.build(
        source="dex-pairs", received_at=100.0, fields={"vol_m5": 0.0})
    assert not zero.has_market_anchor


def test_identity_only_row_cannot_refresh_a_retained_old_price():
    """FIX-2 end to end: the reproduced attack — a {dex, pair_address}
    row stamped ``_pair_market_seen_at`` to now while the token kept its
    old price, making stale truth look current. Identity merges;
    freshness does not move until a real valuation arrives."""
    from memehound.models import Token
    from memehound.scanner import apply_market_observation

    tok = Token(mint="M", price_usd=1.25, liquidity_usd=40_000.0)
    tok.seen_at = 100.0
    tok._pair_market_seen_at = 100.0
    tok.pair_address = "PAIR-A"
    tok.dex = "raydium"

    identity_only = MarketObservation.build(
        source="dex-pairs", received_at=5000.0,
        fields={"pair_address": "PAIR-A", "dex": "raydium"})
    result = apply_market_observation(tok, identity_only, now=5000.0)
    assert result.observed_at is None                  # no freshness
    assert tok._pair_market_seen_at == 100.0           # stamp untouched
    assert tok.seen_at == 100.0
    assert tok.price_usd == 1.25                       # old price stays old

    valued = MarketObservation.build(
        source="dex-pairs", received_at=6000.0,
        fields={"pair_address": "PAIR-A", "dex": "raydium",
                "price_usd": 2.0})
    result = apply_market_observation(tok, valued, now=6000.0)
    assert result.observed_at == 6000.0                # real reading moves it
    assert tok._pair_market_seen_at == 6000.0
    assert tok.price_usd == 2.0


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

    assert not result.market_applied
    assert result.observed_at is None
    assert tok.price_usd == 1.0
    assert tok._pair_market_seen_at == now - 5      # never moved backward
    assert tok.seen_at == now - 5


def test_future_provider_stamp_gains_no_future_freshness():
    now = time.time()
    tok = Token(mint="FUTURE")
    observation = canonical_observation(
        {"pair_address": "P", "dex": "raydium", "price_usd": 2.0},
        provider_at=now + 9_999)
    result = apply_market_observation(tok, observation, now=now)

    assert not result.market_applied
    assert result.observed_at is None
    assert tok.price_usd == 0.0
    assert getattr(tok, '_pair_market_seen_at', 0.0) == 0.0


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


# --------------------------------------- Task 4: durable acknowledgement


def _market_row(mint):
    return {
        "symbol": mint, "price_usd": 1.0, "liquidity_usd": 50_000.0,
        "vol_m5": 5_000.0, "pair_created_ms": int((time.time() - 300) * 1e3),
        "pair_address": f"PAIR-{mint}", "dex": "test",
    }


def test_acceptance_cancellation_does_not_lose_nominations(cfg, monkeypatch,
                                                           tmp_path):
    """Owner acceptance: cancellation does not lose nominations.

    A one-shot nomination survives cancellation at BOTH dangerous moments:
    while the provider request is in flight, and after a durable response
    but before the acknowledgement persists."""
    import memehound.scanner as scanner_module

    cfg._d["data_dir"] = str(tmp_path)
    calls = {"n": 0}

    async def pairs(mints):
        calls["n"] += 1
        if calls["n"] == 1:
            raise asyncio.CancelledError("cancelled mid-flight")
        return {mint: _market_row(mint) for mint in mints}

    class CancelOnAck:
        armed = True

        def write(self, _stage, action, **fields):
            if (self.armed and action == "discovery-claim"
                    and fields.get("decision") == "ack"):
                self.armed = False
                raise asyncio.CancelledError("cancelled mid-ack")

    scanner = offline_scanner(cfg, monkeypatch, pairs=pairs,
                              audit=CancelOnAck())
    queue = ["FRAGILE"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    claims_file = tmp_path / scanner_module.DISCOVERY_CLAIMS_FILE

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await scanner.scan()              # cancelled before response
        assert "FRAGILE" in json.loads(claims_file.read_text())
        with pytest.raises(asyncio.CancelledError):
            await scanner.scan()              # cancelled before durable ack
        assert "FRAGILE" in json.loads(claims_file.read_text())
        await scanner.scan()                  # finally examined and acked
        assert "FRAGILE" not in json.loads(claims_file.read_text())

    run(scenario())


def test_acceptance_restart_does_not_lose_nominations(cfg, monkeypatch,
                                                      tmp_path):
    """Owner acceptance: restart does not lose nominations.

    A nomination claimed before a restart is replayed by a brand-new
    scanner from the durable file and acknowledged only by its own
    examination."""
    cfg._d["data_dir"] = str(tmp_path)
    requests = []

    async def pairs(mints):
        requests.append(sorted(mints))
        if len(requests) == 1:
            return {}
        return {mint: _market_row(mint) for mint in mints}

    first = offline_scanner(cfg, monkeypatch, pairs=pairs)
    queue = ["SURVIVOR"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    first.launch_recheck = drain
    run(first.scan())
    del first                                  # the process is gone

    second = offline_scanner(cfg, monkeypatch, pairs=pairs)
    assert "SURVIVOR" in second._discovery_claims
    run(second.scan())
    run(second.scan())
    assert requests == [["SURVIVOR"], ["SURVIVOR"], []]


def test_acceptance_acknowledgment_only_after_genuine_examination(
        cfg, monkeypatch):
    """Owner acceptance: acknowledgment only after genuine examination.

    Empty maps, null rows and bool-as-number garbage are not examinations;
    only a validated market-anchored row consumes the one-shot claim, and
    its audit receipt names the examination."""
    class AuditSpy:
        def __init__(self):
            self.rows = []

        def write(self, stage, action, **fields):
            self.rows.append({"stage": stage, "action": action, **fields})

    audit = AuditSpy()
    responses = [
        {},                                                    # nothing
        {"EARNED": {"price_usd": None, "pair_address": ""}},   # null row
        {"EARNED": {"price_usd": True, "liquidity_usd": True}},  # bools
        {"EARNED": _market_row("EARNED")},                     # the real one
    ]

    async def pairs(_mints):
        return responses.pop(0) if responses else {}

    scanner = offline_scanner(cfg, monkeypatch, pairs=pairs, audit=audit)
    queue = ["EARNED"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    for expected_claimed in (True, True, True, False):
        run(scanner.scan())
        assert ("EARNED" in scanner._discovery_claims) is expected_claimed

    acks = [row for row in audit.rows
            if row.get("action") == "discovery-claim"
            and row.get("decision") == "ack"]
    assert len(acks) == 1
    assert acks[0]["mint"] == "EARNED"
    assert acks[0]["evidence"]["market_applied"] is True


# ------------------------------------------------ Task 3: parse-true health


class _GmgnProc:
    def __init__(self, stdout=b"", stderr=b"", returncode=0):
        self._stdout, self._stderr = stdout, stderr
        self.returncode = returncode

    async def communicate(self):
        return self._stdout, self._stderr

    def kill(self):
        return None

    async def wait(self):
        return None


def _drive_gmgn(monkeypatch, stdout: bytes):
    from memehound import sources as S

    async def ready():
        return True

    async def no_wait(_weight):
        return None

    async def fake_exec(*_args, **_kwargs):
        return _GmgnProc(stdout)

    monkeypatch.setattr(S, "_gmgn_config_ok", ready)
    monkeypatch.setattr(S, "_gmgn_wait_for_budget", no_wait)
    monkeypatch.setattr(S.gmgn_budget, "should_refuse", lambda: False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return run(S._gmgn_json(["market", "trending"]))


def test_acceptance_malformed_success_stays_unhealthy(monkeypatch, tmp_path):
    """Owner acceptance: malformed-success stays unhealthy.

    A provider process exiting zero with garbage, a wrong top-level type or
    an error envelope never advances the success clock — the persisted
    health row still reads down."""
    from memehound import gmgn_meter
    from memehound.feedhealth import gmgn_direct_row

    for stdout in (b"exit-zero-garbage", b"[broken", b"5",
                   b'{"code":500,"msg":"server error"}'):
        assert _drive_gmgn(monkeypatch, stdout) is None, stdout
    gmgn_meter.flush()

    row = gmgn_direct_row(str(tmp_path), enabled=True)
    assert row["state"] == "down"
    assert row["age_s"] is None                    # no success, ever
    assert row["last_invalid_age_s"] is not None
    assert row["consecutive_failures"] == 4
    assert row["last_outcome"] == "invalid"


def test_acceptance_provider_healthy_only_after_valid_parse(monkeypatch,
                                                            tmp_path):
    """Owner acceptance: provider healthy only after valid parse.

    The same call path that stayed down on garbage flips healthy the moment
    output parses into the expected success shape — and only then."""
    from memehound import gmgn_meter
    from memehound.feedhealth import gmgn_direct_row

    assert _drive_gmgn(monkeypatch, b"still-not-json") is None
    gmgn_meter.flush()
    assert gmgn_direct_row(str(tmp_path), enabled=True)["state"] == "down"

    parsed = _drive_gmgn(
        monkeypatch, b'{"code":0,"data":[{"address":"MINT"}]}')
    assert parsed == {"code": 0, "data": [{"address": "MINT"}]}
    gmgn_meter.flush()
    row = gmgn_direct_row(str(tmp_path), enabled=True)
    assert row["state"] == "ok"
    assert row["consecutive_failures"] == 0
    assert row["last_outcome"] == "ok"


def test_acceptance_transient_stays_pending_unknown(cfg, monkeypatch):
    """Owner acceptance: transient stays pending/unknown.

    A transport-level nothing (no HTTP response) is the provider never
    deciding: the source ledger records TRANSIENT — not invalid, not
    success — and a pending nomination stays claimed for retry instead of
    being consumed."""
    from memehound import sources as S
    from memehound.discovery_contract import SourceLedger, SourceOutcome

    ledger = SourceLedger()
    monkeypatch.setattr(S, "SOURCE_LEDGER", ledger)

    async def no_response(_url, **_kwargs):
        return None

    monkeypatch.setattr("memehound.sources.HTTP.get_json", no_response)
    assert run(S.dex_token_pairs(["MINT-A"])) == {}
    row = ledger.row("dex-pairs")
    assert row["last_outcome"] == "transient"
    assert row["last_success_age_s"] is None
    assert row["last_invalid_age_s"] is None
    assert row["consecutive_failures"] == 1

    # and the discovery claim survives exactly that transient outcome
    async def transient_pairs(_mints):
        return {}

    scanner = offline_scanner(cfg, monkeypatch, pairs=transient_pairs)
    queue = ["PENDING"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    run(scanner.scan())
    assert "PENDING" in scanner._discovery_claims


def test_http_200_malformed_body_is_invalid_not_quietly_empty(monkeypatch):
    """A 200 body of the wrong shape is a completed-but-invalid response.
    The caller still degrades to empty, but health must say invalid."""
    from memehound import sources as S
    from memehound.discovery_contract import SourceLedger

    ledger = SourceLedger()
    monkeypatch.setattr(S, "SOURCE_LEDGER", ledger)

    async def wrong_shape(_url, **_kwargs):
        return ["not", "a", "pairs", "object"]

    monkeypatch.setattr("memehound.sources.HTTP.get_json", wrong_shape)
    assert run(S.dex_token_pairs(["MINT-A"])) == {}
    assert ledger.row("dex-pairs")["last_outcome"] == "invalid"

    async def null_pairs(_url, **_kwargs):
        return {"schemaVersion": "1.0.0", "pairs": None}

    monkeypatch.setattr("memehound.sources.HTTP.get_json", null_pairs)
    assert run(S.dex_token_pairs(["MINT-A"])) == {}
    # DexScreener answers "no pairs" as null: a documented, valid empty
    assert ledger.row("dex-pairs")["last_outcome"] == "empty"
    assert ledger.row("dex-pairs")["last_success_age_s"] is not None


# -------------------------------- Task 5: disprove-pass hardening (review)


def test_reserved_token_attributes_never_merge_from_provider_rows():
    """Fresh-context disprove pass: a provider row naming an INTERNAL token
    attribute (freshness stamps, identity, lifecycle) must be quarantined at
    the contract boundary — the merge authority's guarantee cannot rest on
    adapters merely happening not to emit those keys."""
    now = time.time()
    tok = trusted_token("SMUGGLE", seen=now - 50)
    tok.first_seen = now - 5_000
    evil = {
        "seen_at": 9e17, "_pair_market_seen_at": 9e17, "first_seen": 1.0,
        "graduated_at": 9e17, "first_seen_price": 123.0,
        "mint": "OTHER-MINT", "sources": {"evil"}, "_sources": {"evil"},
        "price_usd": 2.0, "gmgn_rank": 4,
    }
    for source in ("fomo:x", "gmgn-trending-1h", "dex-pairs"):
        observation = MarketObservation.build(
            source=source, received_at=now, fields=dict(evil))
        for key in ("seen_at", "_pair_market_seen_at", "first_seen",
                    "graduated_at", "first_seen_price", "mint", "sources",
                    "_sources"):
            assert key not in observation.supporting_fields, (source, key)
            assert key not in observation.market_fields, (source, key)
        apply_market_observation(tok, observation, now=now)

    assert tok.mint == "SMUGGLE"
    assert tok.seen_at < 9e16
    assert tok._pair_market_seen_at < 9e16
    assert tok.first_seen == now - 5_000
    assert tok.graduated_at == 0.0
    assert tok.first_seen_price is None
    assert tok.gmgn_rank == 4               # honest metadata still flowed


def test_non_mapping_provider_row_degrades_instead_of_aborting_scan(
        cfg, monkeypatch):
    """A per-mint row that is not a dict is a malformed response, not a
    reason to abort the scan: the claim stays owed and nothing merges."""
    responses = [
        {"WEIRD": "not-a-dict-at-all"},
        {"WEIRD": ["also", "not", "a", "dict"]},
        {"WEIRD": _market_row("WEIRD")},
    ]

    async def pairs(_mints):
        return responses.pop(0) if responses else {}

    scanner = offline_scanner(cfg, monkeypatch, pairs=pairs)
    queue = ["WEIRD"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    run(scanner.scan())                       # string row: no crash, no ack
    assert "WEIRD" in scanner._discovery_claims
    assert scanner.tokens["WEIRD"].seen_at == 0.0
    run(scanner.scan())                       # list row: same
    assert "WEIRD" in scanner._discovery_claims
    run(scanner.scan())                       # the real row finally acks
    assert "WEIRD" not in scanner._discovery_claims


def test_non_mapping_gmgn_row_degrades_instead_of_aborting_scan(
        cfg, monkeypatch):
    """The gmgn feed path read row fields before coercion, so one non-dict
    row aborted the entire scan — every other provider's rows died with it.
    Malformed rows now degrade exactly like the dex path: source provenance
    only, nothing merges, the scan completes."""
    async def gmgn(_cfg):
        return {"WEIRD": "not-a-dict-at-all",
                "ALSO-WEIRD": ["not", "a", "dict"],
                "GOOD": {"_sources": {"gmgn-hot-1h"}, "gmgn_rank": 3,
                         "price_usd": 1.0}}

    scanner = offline_scanner(cfg, monkeypatch, gmgn=gmgn)
    run(scanner.scan())

    assert scanner.tokens["GOOD"].gmgn_rank == 3
    assert scanner.tokens["GOOD"].price_usd == 1.0
    assert "gmgn" in scanner.tokens["WEIRD"].sources
    assert scanner.tokens["WEIRD"].seen_at == 0.0
    assert scanner.tokens["WEIRD"].price_usd == 0.0


def test_error_envelope_code_never_carries_provider_text():
    """A secret stuffed into the envelope's code slot must not survive into
    error codes: only status-number-shaped codes pass through."""
    assert error_envelope_code({"code": 403}) == "403"
    assert error_envelope_code({"code": "429"}) == "429"
    assert error_envelope_code({"code": -1}) == "-1"
    leaked = error_envelope_code(
        {"code": "sk-LIVE-DEADBEEF-REFLECTED-APIKEY"})
    assert leaked == "error-code"
    assert "sk-LIVE" not in leaked
    assert error_envelope_code({"code": {"nested": "junk"}}) == "error-code"


# ------------------------------------------- Task 5: Fomo isolation contract


def test_acceptance_fomo_fields_evidence_only(cfg, monkeypatch):
    """Owner acceptance: Fomo fields are evidence-only.

    Category 2 will supply untrusted observations through this same typed
    contract. A fake ``fomo:trending`` row carrying a full market payload
    may add provenance and namespaced metadata, but cannot set the
    canonical pair, price, liquidity, market cap, volume, buys/sells,
    market freshness, another provider's source health, or an
    acknowledgement without its own examination.

    CONSCIOUS FLIP (phase C, scout hotspot 4): this test previously
    pinned ``tok.symbol == "FOMO"`` — the supporting-common merge ran
    unguarded at every authority, so an evidence-only row could rename a
    token the moment any fomo adapter went live. It now pins the
    REFUSAL: symbol/socials slots already delivered by a stronger source
    stay put; evidence-only may only fill open slots (pinned below in
    ``test_evidence_only_supporting_fills_empty_slots_only``)."""
    from memehound import gmgn_meter
    from memehound import sources as S
    from memehound.discovery_contract import SourceLedger

    ledger = SourceLedger()
    monkeypatch.setattr(S, "SOURCE_LEDGER", ledger)
    meter_before = gmgn_meter.snapshot()

    async def pairs(_mints):
        return {}

    scanner = offline_scanner(cfg, monkeypatch, pairs=pairs)
    queue = ["FOMO-COIN"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    run(scanner.scan())                        # claim pending, unexamined
    assert "FOMO-COIN" in scanner._discovery_claims

    old_seen = time.time() - 400
    tok = trusted_token("FOMO-COIN", seen=old_seen)
    tok.symbol = "REAL"                  # delivered by the canonical batch
    tok.socials = 4
    scanner.tokens[tok.mint] = tok
    hist_before = dict(scanner.price_hist)

    observation = MarketObservation.build(
        source="fomo:trending", received_at=time.time(), fields={
            "pair_address": "FOMO-POOL", "dex": "fomoswap",
            "price_usd": 123.0, "liquidity_usd": 9_999_999.0,
            "market_cap_usd": 5.0e8, "fdv": 6.0e8,
            "vol_m5": 1e6, "vol_h1": 2e6, "vol_h24": 3e6,
            "buys_m5": 400, "sells_m5": 3, "buys_h1": 900, "sells_h1": 9,
            "chg_m5": 55.0, "chg_h1": 150.0,
            "symbol": "FOMO", "socials": 1, "fomo_trending_rank": 2,
        })
    result = apply_market_observation(tok, observation,
                                      price_hist=scanner.price_hist)

    assert observation.authority is MarketAuthority.EVIDENCE_ONLY
    assert not result.market_applied
    assert result.observed_at is None
    assert result.rejected_reason == "evidence-only-source"
    # canonical Dex fields are untouched, to the last bucket
    assert tok.pair_address == "DEX-REAL" and tok.dex == "raydium"
    assert tok.price_usd == 1.0 and tok.liquidity_usd == 50_000.0
    assert tok.fdv == 500_000.0 and tok.market_cap_usd == 0.0
    assert tok.vol_m5 == 4_000.0 and tok.vol_h1 == 20_000.0
    assert tok.vol_h24 == 0.0
    assert tok.buys_m5 == 25 and tok.sells_m5 == 9
    assert tok.buys_h1 == 0 and tok.sells_h1 == 0
    assert tok.chg_m5 == 3.0 and tok.chg_h1 == 12.0
    # market freshness and price history are untouched
    assert tok.seen_at == old_seen
    assert tok._pair_market_seen_at == old_seen
    assert dict(scanner.price_hist) == hist_before
    # occupied identity/social slots hold against the evidence-only row
    # (hotspot-4 closure — the old pin asserted the overwrite landed)
    assert tok.symbol == "REAL"
    assert tok.socials == 4
    # provenance and NAMESPACED metadata still flow
    assert result.supporting_applied
    assert tok.fomo_trending_rank == 2
    # no acknowledgement without its own examination
    assert "FOMO-COIN" in scanner._discovery_claims
    # and no other provider's source health moved
    assert ledger.rows() == []
    after = gmgn_meter.snapshot()
    assert after["last_ok"] == meter_before["last_ok"]
    assert after["last_attempt"] == meter_before["last_attempt"]
    assert after["calls"] == meter_before["calls"]


def test_evidence_only_supporting_fills_empty_slots_only():
    """The other half of the hotspot-4 closure: an evidence-only row may
    still COMPLETE a bare token — symbol "?", empty name, zero social
    counts are open slots — and its own namespaced keys always remain its
    business, occupied or not."""
    now = time.time()
    bare = trusted_token("FOMO-FILL")
    assert bare.symbol == "?" and bare.name == "" and bare.socials == 0
    observation = MarketObservation.build(
        source="fomo:trending", received_at=now, fields={
            "symbol": "NEWB", "name": "New Coin", "socials": 2,
            "websites": 1, "fomo_trending_rank": 5,
        })
    result = apply_market_observation(bare, observation, now=now)

    assert result.supporting_applied
    assert bare.symbol == "NEWB" and bare.name == "New Coin"
    assert bare.socials == 2 and bare.websites == 1
    assert bare.fomo_trending_rank == 5

    # the namespaced key updates even while the shared slots hold
    held = trusted_token("FOMO-HELD")
    held.symbol = "REAL"
    held.fomo_trending_rank = 9
    update = MarketObservation.build(
        source="fomo:trending", received_at=now,
        fields={"symbol": "EVIL", "fomo_trending_rank": 3})
    apply_market_observation(held, update, now=now)
    assert held.symbol == "REAL"
    assert held.fomo_trending_rank == 3


def test_market_evidence_supporting_overwrite_keeps_todays_behavior():
    """The fill-only rule is scoped to EVIDENCE_ONLY: GMGN
    (MARKET_EVIDENCE) keeps refreshing the shared supporting slots
    exactly as before the closure."""
    now = time.time()
    tok = trusted_token("GMGN-KEEP")
    tok.symbol = "OLD"
    tok.socials = 1
    observation = MarketObservation.build(
        source="gmgn-hot-1h", received_at=now,
        fields={"symbol": "NEW", "socials": 3, "gmgn_rank": 2})
    result = apply_market_observation(tok, observation, now=now)

    assert result.supporting_applied
    assert tok.symbol == "NEW" and tok.socials == 3
    assert tok.gmgn_rank == 2


def test_every_unknown_provider_defaults_to_evidence_only():
    from memehound.discovery_contract import source_authority_ceiling

    for source in ("fomo:trending", "fomo-solana-campaigns", "birdeye",
                   "telegram:whale-room", "mystery.future.provider", ""):
        assert source_authority_ceiling(source) is \
            MarketAuthority.EVIDENCE_ONLY, source


# --------------------------- supporting-field whitelist (1C validator WARN-2)


def test_supporting_whitelist_blocks_vetting_fields_from_every_source_class():
    """A provider row must not be able to name enrichment/vetting verdicts:
    roundtrip_pct, authorities, holder concentration, scores and verdicts are
    EARNED by enrichment, never delivered by a feed. Before the whitelist an
    evidence-only row could set every one of them through the supporting
    merge."""
    now = time.time()
    evil = {
        "roundtrip_pct": 100.0, "mint_renounced": True,
        "freeze_renounced": True, "top10_pct": 1.0, "smart_buyers": {"x"},
        "score": 99.0, "verdict": "🟢", "safety": 99.0, "momentum": 99.0,
        "rug_score": 0.0, "gmgn_rank": 7, "symbol": "OK",
    }
    for source in ("fomo:trending", "gmgn-trending-1h", "dex-pairs"):
        tok = trusted_token(f"VET-{source}")
        observation = MarketObservation.build(
            source=source, received_at=now, fields=dict(evil))
        for key in ("roundtrip_pct", "mint_renounced", "freeze_renounced",
                    "top10_pct", "smart_buyers", "score", "verdict",
                    "safety", "momentum", "rug_score"):
            assert key not in observation.supporting_fields, (source, key)
            assert key not in observation.market_fields, (source, key)
        apply_market_observation(tok, observation, now=now)
        assert tok.roundtrip_pct is None, source
        assert tok.mint_renounced is None, source
        assert tok.freeze_renounced is None, source
        assert tok.top10_pct is None, source
        assert tok.smart_buyers == set(), source
        assert tok.score == 0.0 and tok.verdict == "🔴", source
        assert tok.rug_score is None, source
        # honest metadata still flows
        assert observation.supporting_fields.get("symbol") == "OK", source


def test_supporting_whitelist_scopes_provider_keys_to_their_own_namespace():
    """Each source class may carry the universal metadata set plus its OWN
    namespaced keys. A fomo row keeps fomo_*, a gmgn row keeps gmgn_*, and
    neither can reach across into the other's namespace."""
    now = time.time()
    fomo = MarketObservation.build(
        source="fomo:trending", received_at=now,
        fields={"fomo_trending_rank": 2, "gmgn_rank": 9, "symbol": "F",
                "name": "Fomo", "socials": 2, "websites": 1, "boosts": 3})
    assert fomo.supporting_fields.get("fomo_trending_rank") == 2
    assert "gmgn_rank" not in fomo.supporting_fields
    for key in ("symbol", "name", "socials", "websites", "boosts"):
        assert key in fomo.supporting_fields, key

    gmgn = MarketObservation.build(
        source="gmgn-hot-1h", received_at=now,
        fields={"gmgn_rank": 4, "fomo_trending_rank": 8, "symbol": "G"})
    assert gmgn.supporting_fields.get("gmgn_rank") == 4
    assert "fomo_trending_rank" not in gmgn.supporting_fields


def test_supporting_whitelist_drops_are_recorded_and_counted():
    from memehound import discovery_contract as dc

    before = dict(dc.supporting_drop_counts())
    observation = MarketObservation.build(
        source="fomo:trending", received_at=time.time(),
        fields={"roundtrip_pct": 100.0, "verdict": "🟢",
                "fomo_rank": 1, "symbol": "OK"})
    assert set(observation.dropped_fields) == {"roundtrip_pct", "verdict"}
    after = dc.supporting_drop_counts()
    assert after.get("fomo", 0) - before.get("fomo", 0) == 2
    clean = MarketObservation.build(
        source="dex-pairs", received_at=time.time(),
        fields={"price_usd": 1.0, "symbol": "OK"})
    assert clean.dropped_fields == ()


def test_freshness_writes_live_only_in_the_merge_authority():
    """AST tripwire: every ``seen_at``/``_pair_market_seen_at`` attribute
    write in scanner.py, sources.py and safety.py must live inside one of
    the named authority functions. A new direct write anywhere else is
    exactly how a consolidation quietly regresses. safety.py joined the
    watch after the 1C validator's WARN-1: the enricher merged GMGN deep
    market fields outside the authority. The 1B port modules
    (discovery_work, discovery_schedule) joined on integration
    (2026-08-29): the branch's own code carried direct
    ``_mark_pair_market_fresh``/``seen_at`` writes, so every ported
    module stays under the same watch."""
    import memehound.discovery_fairness as fairness_module
    import memehound.discovery_schedule as schedule_module
    import memehound.discovery_work as work_module
    import memehound.safety as safety_module
    import memehound.scanner as scanner_module
    import memehound.sources as sources_module

    allowed = {"apply_market_observation", "_sync_seen_from_pair_market"}
    offenders = []
    for module in (scanner_module, sources_module, safety_module,
                   fairness_module, work_module, schedule_module):
        with open(module.__file__, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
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
