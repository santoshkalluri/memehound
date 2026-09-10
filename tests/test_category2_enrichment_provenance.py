import asyncio
from types import SimpleNamespace

import pytest

from memehound import safety
from memehound.field_provenance import snapshot_fields, write_fields
from memehound.models import Token


@pytest.fixture
def providers(cfg, monkeypatch):
    clock = [10_000.0]
    values = {"rug": {"score": 5, "risks": []}, "trip": 96.0,
              "top10": 12.0, "trades": [{"side": "buy", "usd": 40.0}]}
    calls = {}

    def tick(name, seconds):
        calls[name] = calls.get(name, 0) + 1
        clock[0] += seconds

    async def mint_info(_mint):
        tick("mint", 10)
        return {"mint_renounced": True, "freeze_renounced": False,
                "decimals": 9, "supply": 1_000_000.0, "token2022": False,
                "t22_traps": [], "xfer_fee_bps": 0}

    async def rug(_mint):
        tick("rug", 20)
        return values["rug"]

    async def deep(_mint, _cfg):
        tick("gmgn", 30)
        return {"gmgn_is_honeypot": False, "gmgn_top10_holder_rate": 0.5,
                "gmgn_signal_types": {6}, "freeze_renounced": True}

    async def holder(_mint, _supply):
        tick("holder", 40)
        return values["top10"]

    async def trip(_mint, _size, **_kwargs):
        tick("trip", 50)
        return values["trip"]

    async def trades(_pair):
        tick("trades", 60)
        return values["trades"]

    async def sol():
        return 150.0

    monkeypatch.setattr(safety.time, "time", lambda: clock[0])
    monkeypatch.setattr(safety.S, "rug_summary", rug)
    monkeypatch.setattr(safety.S, "gmgn_token_deep", deep)
    monkeypatch.setattr(safety.S, "roundtrip_pct", trip)
    monkeypatch.setattr(safety.S, "gecko_trades", trades)
    monkeypatch.setattr(safety.S, "sol_price", sol)
    monkeypatch.setattr(safety.tape, "analyze", lambda _trades: {"organic": 83})
    monkeypatch.setattr(safety.marketstructure, "flow_metrics", lambda *_a, **_k: {
        "whale_net_sol": 2.0, "dolphin_net_sol": 1.0, "large_buyers": 2,
        "flow_breadth": 3})
    monkeypatch.setattr(safety.marketstructure, "classify_phase", lambda *_a, **_k: "accumulation")
    rpc = SimpleNamespace(mint_info=mint_info, top10_pct=holder,
                          unavailable=lambda _method: False)
    enricher = safety.Enricher(rpc, cfg)
    enricher.traderdb = SimpleNamespace(inflow=lambda _trades: {
        "proven": {"W": 40.0}, "promising": 1, "dumb": 0})
    tok = Token(mint="M", pair_address="POOL")
    return enricher, tok, clock, values, calls


def test_receipt_times_follow_completed_fetches_and_cache_hits(providers):
    enricher, tok, clock, _values, calls = providers
    asyncio.run(enricher.enrich(tok))
    expected = {"mint_renounced": ("rpc", 10_010),
                "rug_score": ("rugcheck", 10_030),
                "gmgn_is_honeypot": ("gmgn", 10_060),
                "top10_pct": ("rpc", 10_100),
                "roundtrip_pct": ("jupiter", 10_150),
                "tape_organic": ("geckoterminal", 10_210),
                "whale_buy": ("geckoterminal", 10_210),
                "inflow_proven": ("geckoterminal", 10_210)}
    for field, (provider, received_at) in expected.items():
        provenance = tok._field_provenance[field]
        assert provenance.provider == provider
        assert provenance.receipt_ts == received_at
        assert provenance.provider_ts is None
        assert provenance.value == getattr(tok, field)
    assert tok.freeze_renounced is False
    first_calls = dict(calls)
    clock[0] += 1
    asyncio.run(enricher.enrich(tok))
    assert calls == first_calls
    for field, (_provider, received_at) in expected.items():
        assert tok._field_provenance[field].receipt_ts == received_at


def test_failed_probe_clears_unknown_but_failed_rug_retains_old_evidence(providers):
    enricher, tok, clock, values, _calls = providers
    asyncio.run(enricher.enrich(tok))
    old_rug = tok._field_provenance["rug_score"]
    values.update(rug=None, trip=None, top10=None)
    clock[0] += 700
    asyncio.run(enricher.enrich(tok))
    assert tok.roundtrip_pct is None
    assert tok.roundtrip_at is None
    assert tok._field_provenance["roundtrip_pct"].value is None
    assert tok.rug_score == 5
    assert tok._field_provenance["rug_score"] == old_rug
    assert tok.top10_pct == 50.0
    fallback = tok._field_provenance["top10_pct"]
    assert fallback.provider == "gmgn"
    assert fallback.receipt_ts == tok._field_provenance["gmgn_top10_holder_rate"].receipt_ts


def test_cache_refusal_carries_original_receipt_and_live_value_wins(cfg, monkeypatch):
    cfg._d["gmgn"]["enabled"] = True
    monkeypatch.setattr(safety.time, "time", lambda: 10_000.0)
    monkeypatch.setattr(safety.gmgn_cache, "lookup_bad", lambda _mint, **_kw: (0.7, 1.0))
    tok = Token(mint="M")
    safety._rug_cache_fallback(tok, cfg, True, {})
    provenance = tok._field_provenance["gmgn_rug_ratio"]
    assert provenance.receipt_ts == 6400
    assert provenance.provider_ts is None
    assert tok.gmgn_rug_src == "cache"
    safety._apply_gmgn_deep(tok, {"gmgn_rug_ratio": 0.1}, 10_000, 10_000)
    assert tok.gmgn_rug_ratio == 0.1
    assert tok._field_provenance["gmgn_rug_ratio"].receipt_ts == 10_000


def test_gmgn_deep_preserves_canonical_identity_and_cannot_write_rpc_authorities():
    tok = Token(mint="M", symbol="PAIR", freeze_renounced=False)
    tok._pair_market_seen_at = 10_000
    safety._apply_gmgn_deep(tok, {
        "symbol": "OTHER", "freeze_renounced": True,
        "gmgn_is_honeypot": False, "verdict": "forged",
    }, 10_010, 10_010)
    assert tok.symbol == "PAIR"
    assert tok.freeze_renounced is False
    assert "symbol" not in tok._field_provenance
    assert "freeze_renounced" not in tok._field_provenance
    assert "verdict" not in tok._field_provenance
    assert tok._field_provenance["gmgn_is_honeypot"].value is False


def test_failed_gecko_refresh_keeps_cached_stream_origin_and_receipt(providers):
    enricher, tok, clock, values, calls = providers
    enricher.tape_window = SimpleNamespace(snapshot=lambda *_args: values["trades"])
    asyncio.run(enricher.enrich(tok))
    original = tok._field_provenance["tape_organic"]
    assert tok.tape_src == "stream"
    assert original.provider == "tape"
    assert "trades" not in calls
    values["trades"] = None
    clock[0] += safety.TAPE_TTL + 1
    asyncio.run(enricher.enrich(tok))
    assert calls["trades"] == 1
    assert tok.tape_src == "stream"
    assert tok._field_provenance["tape_organic"].receipt_ts == original.receipt_ts
    assert tok._field_provenance["tape_organic"].provider == "tape"
    enricher.prune(set())
    assert not enricher._tape_sources


def test_scoring_stamps_local_outputs_and_nested_flow_is_detached(providers, cfg):
    enricher, tok, clock, _values, _calls = providers
    asyncio.run(enricher.enrich(tok))
    tok.inflow_proven["W"] = 99
    assert tok._field_provenance["inflow_proven"].value == {"W": 40.0}
    assert enricher._tape[tok.mint][1][1]["proven"] == {"W": 40.0}
    safety.score(tok, cfg)
    for field in ("safety", "momentum", "score", "verdict"):
        provenance = tok._field_provenance[field]
        assert provenance.provider == "local"
        assert provenance.provider_ts is None
        assert provenance.receipt_ts == clock[0]
        assert provenance.value == getattr(tok, field)
    assert tok._field_provenance["safety"].generation == tok._field_provenance["momentum"].generation


def test_legacy_holder_fallback_keeps_value_without_inventing_receipt(providers, monkeypatch):
    enricher, tok, _clock, values, _calls = providers
    values["top10"] = None
    tok.gmgn_top10_holder_rate = 0.42

    async def empty_deep(*_args):
        return {}

    monkeypatch.setattr(safety.S, "gmgn_token_deep", empty_deep)
    asyncio.run(enricher.enrich(tok))
    assert tok.top10_pct == 42.0
    assert tok.top10_src == "gmgn-deep"
    assert "top10_pct" not in tok._field_provenance
    assert "top10_src" not in tok._field_provenance
    lineage = snapshot_fields(tok, ["top10_pct"])["top10_pct"]
    assert lineage["state"] == "unknown"
    assert lineage["receipt_ts"] is None


def test_old_deep_cache_cannot_replace_fresh_same_pool_field():
    tok = Token(mint="M", pair_address="POOL", price_usd=2.0, seen_at=9900)
    tok._pair_market_seen_at = 8000
    write_fields(tok, {"price_usd": 2.0}, source="gmgn-flow",
                 received_at=9900, now=10_000)
    safety._apply_gmgn_deep(tok, {"pair_address": "POOL", "price_usd": 1.0},
                            fetched_at=9000, now=10_000)
    assert tok.price_usd == 2.0
    assert tok._field_provenance["price_usd"].receipt_ts == 9900


def test_missing_tape_resets_old_whale_value_without_fabricated_receipt(providers):
    enricher, tok, _clock, _values, _calls = providers
    tok.pair_address = ""
    tok.whale_buy = 123.0
    asyncio.run(enricher.enrich(tok))
    assert tok.whale_buy == 0.0
    assert "whale_buy" not in tok._field_provenance


def test_gmgn_union_retains_old_member_age_or_remains_unknown():
    tok = Token(mint="M")
    safety._apply_gmgn_deep(tok, {"gmgn_signal_types": {6}}, 9000, 9000)
    safety._apply_gmgn_deep(tok, {"gmgn_signal_types": {7}}, 10_000, 10_000)
    assert tok.gmgn_signal_types == {6, 7}
    assert tok._field_provenance["gmgn_signal_types"].receipt_ts == 9000
    legacy = Token(mint="LEGACY", gmgn_signal_types={6})
    safety._apply_gmgn_deep(legacy, {"gmgn_signal_types": {7}}, 10_000, 10_000)
    assert legacy.gmgn_signal_types == {6, 7}
    # cold review 2026-09-10 (F6): the merged set over an unstamped legacy
    # member is stamped with the incoming receipt and marked partial,
    # never popped to unknown
    assert legacy._field_provenance["gmgn_signal_types"].receipt_ts == 10_000
    row = snapshot_fields(legacy, ["gmgn_signal_types"], now=10_000)
    assert row["gmgn_signal_types"]["lineage"] == "partial"


def test_smart_buyer_union_does_not_refresh_older_members(providers):
    enricher, tok, clock, _values, _calls = providers
    asyncio.run(enricher.enrich(tok))
    original_at = tok._field_provenance["smart_buyers"].receipt_ts
    enricher.traderdb = SimpleNamespace(inflow=lambda _trades: {
        "proven": {"NEW": 40.0}, "promising": 1, "dumb": 0})
    clock[0] += safety.TAPE_TTL + 1
    asyncio.run(enricher.enrich(tok))
    assert tok.smart_buyers == {"W", "NEW"}
    assert tok._field_provenance["smart_buyers"].receipt_ts == original_at
