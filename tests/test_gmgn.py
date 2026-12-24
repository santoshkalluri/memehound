"""GMGN feed normalization and integration."""
import asyncio
import json
import os
import time

from memehound.audit import AuditTrail, score_reasons
from memehound.models import SOL_MINT, Token
from memehound.scanner import Scanner
from memehound import safety, sources as S


def read_rows(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(ln) for ln in fh]


def test_gmgn_rank_fields_normalize_market_data():
    row = {
        "address": "M",
        "symbol": "GM",
        "name": "GM Token",
        "price": "0.01",
        "market_cap": 100000,
        "liquidity": 50000,
        "volume": 6000,
        "buys": 30,
        "sells": 10,
        "price_change_percent": 8,
        "rank": 3,
        "smart_degen_count": 4,
        "renowned_count": 2,
        "rug_ratio": 0.08,
        "top_10_holder_rate": 0.18,
        "is_wash_trading": False,
        "creation_timestamp": 1_700_000_000,
    }

    fields = S._rank_fields(row, "gmgn-trending", "5m")

    assert fields["symbol"] == "GM"
    assert fields["price_usd"] == 0.01
    assert fields["vol_m5"] == 6000
    assert fields["buys_m5"] == 30
    assert fields["sells_m5"] == 10
    assert fields["gmgn_rank"] == 3
    assert fields["gmgn_smart_degen_count"] == 4
    assert fields["gmgn_renowned_count"] == 2
    assert fields["gmgn_rug_ratio"] == 0.08
    assert fields["gmgn_top10_holder_rate"] == 0.18
    assert fields["gmgn_is_wash_trading"] is False


def test_scanner_merges_gmgn_nomination_and_audits(cfg, monkeypatch):
    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    async def gmgn(_gcfg):
        created = int((time.time() - 300) * 1000)
        return {
            "GMGN": {
                "_sources": {"gmgn-trending-5m", "gmgn-signal"},
                "symbol": "GMGN",
                "price_usd": 0.001,
                "liquidity_usd": 60_000,
                "vol_m5": 8_000,
                "vol_h1": 12_000,
                "buys_m5": 40,
                "sells_m5": 8,
                "chg_m5": 6.0,
                "pair_created_ms": created,
                "pair_address": "PAIR",
                "gmgn_smart_degen_count": 3,
                "gmgn_signal_types": {12},
                "gmgn_rug_ratio": 0.05,
            }
        }

    async def enrich(_self, _tok):
        return None

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", gmgn)
    monkeypatch.setattr("memehound.safety.Enricher.enrich", enrich)

    scanner = Scanner(cfg, rpc=object(), audit=AuditTrail(cfg))
    ranked = asyncio.run(scanner.scan())

    assert ranked and ranked[0].mint == "GMGN"
    assert "gmgn-trending-5m" in ranked[0].sources
    assert 12 in ranked[0].gmgn_signal_types
    rows = read_rows(os.path.join(cfg.data_dir, "decisions.jsonl"))
    gmgn_rows = [r for r in rows if r.get("stage") == "gmgn"]
    assert gmgn_rows and gmgn_rows[-1]["decision"] == "nominate"
    assert "gmgn-trending-5m" in gmgn_rows[-1]["evidence"]["sources"]
    radar = [r for r in rows if r.get("stage") == "radar"
             and r.get("mint") == "GMGN"][-1]
    assert radar["evidence"]["gmgn_smart_degen_count"] == 3
    assert radar["evidence"]["gmgn_signal_types"] == [12]


def test_gmgn_risk_fields_can_veto_otherwise_good_token(cfg):
    tok = Token(mint="M", symbol="RISK", price_usd=0.01,
                liquidity_usd=80_000, vol_m5=9_000, vol_h1=12_000,
                buys_m5=40, sells_m5=5, chg_m5=5.0,
                sources={"gmgn-trending-5m", "gmgn-signal"},
                mint_renounced=True, freeze_renounced=True,
                rug_score=10, roundtrip_pct=98.0,
                gmgn_smart_degen_count=4, gmgn_is_wash_trading=True)

    safety.score(tok, cfg)

    assert tok.verdict == "🔴"
    assert "gmgn-wash-trading" in score_reasons(tok, cfg)


def test_gmgn_kline_summary_fields():
    fields = S._kline_fields({"list": [
        {"open": "1.0", "close": "1.1", "high": "1.2", "low": "0.9",
         "volume": "100"},
        {"open": "1.1", "close": "1.5", "high": "1.6", "low": "1.0",
         "volume": "200"},
    ]})

    assert fields["gmgn_kline_trend_pct"] == 50.0
    assert fields["gmgn_kline_volume_usd"] == 300.0
    assert fields["gmgn_kline_volatility_pct"] == 77.78


def test_gmgn_merge_handles_existing_bucket_without_sources():
    out = {"M": {}}

    S._merge_gmgn(out, "M", {"gmgn_smart_degen_count": 2}, "gmgn-token-info")

    assert out["M"]["_sources"] == {"gmgn-token-info"}
    assert out["M"]["gmgn_smart_degen_count"] == 2


def test_gmgn_pool_prefers_real_pool_address_over_token_address():
    fields = S._apply_pool_fields({
        "address": "TOKEN",
        "base_address": "TOKEN",
        "pool_address": "POOL",
        "liquidity": "10000",
    })

    assert fields["pair_address"] == "POOL"


def test_gmgn_security_fallbacks_preserve_risk_fields():
    fields = S._apply_security_fields({
        "honeypot": 1,
        "top_bundler_trader_percentage": 0.42,
        "top_rat_trader_percentage": 0.31,
    })
    existing = {"gmgn_bundler_rate": 0.42}

    S._update_present(existing, {"gmgn_bundler_rate": None,
                                 "gmgn_is_honeypot": fields["gmgn_is_honeypot"]})

    assert fields["gmgn_is_honeypot"] is True
    assert fields["gmgn_bundler_rate"] == 0.42
    assert fields["gmgn_insider_rate"] == 0.31
    assert existing["gmgn_bundler_rate"] == 0.42
    assert existing["gmgn_is_honeypot"] is True


def test_gmgn_signal_keeps_embedded_risk_data(monkeypatch, cfg):
    async def fake_json(_args, timeout=25.0, outcomes=None):
        return {"data": [{
            "token_address": "M",
            "signal_type": 12,
            "trigger_at": 1_700_000_000,
            "cur_data": {"liquidity": 60000, "holder_count": 100},
            "data": {
                "address": "M",
                "symbol": "SIG",
                "rug_ratio": 0.4,
                "is_wash_trading": True,
                "bundler_rate": 0.35,
            },
        }]}

    monkeypatch.setattr("memehound.sources._gmgn_json", fake_json)

    out = asyncio.run(S._gmgn_signals(cfg.gmgn))

    assert out["M"]["gmgn_rug_ratio"] == 0.4
    assert out["M"]["gmgn_is_wash_trading"] is True
    assert out["M"]["gmgn_bundler_rate"] == 0.35
    assert out["M"]["gmgn_signal_types"] == {12}


def test_gmgn_hot_searches_batch_intervals_with_params(monkeypatch, cfg):
    calls = []
    cfg.gmgn._d["hot_intervals"] = ["1h", "24h"]
    cfg.gmgn._d["hot_limit"] = 25

    async def fake_json(args, timeout=25.0, outcomes=None):
        calls.append(args)
        return {"data": [
            {"interval": "1h", "tokens": [
                {"address": "H1", "symbol": "HOT1", "visiting_count": 80}]},
            {"interval": "24h", "tokens": [
                {"address": "H24", "symbol": "HOT24", "visiting_count": 120}]},
        ]}

    monkeypatch.setattr("memehound.sources._gmgn_json", fake_json)

    out = asyncio.run(
        S._gmgn_hot_searches(cfg.gmgn))

    assert len(calls) == 1
    assert calls[0][:2] == ["market", "hot-searches"]
    params = json.loads(calls[0][calls[0].index("--params") + 1])
    assert [p["interval"] for p in params] == ["1h", "24h"]
    assert params[0]["limit"] == 25
    assert "gmgn-hot-1h" in out["H1"]["_sources"]
    assert "gmgn-hot-24h" in out["H24"]["_sources"]


def test_gmgn_track_tokens_aggregates_actual_buy_flow(monkeypatch, cfg):
    async def fake_trades(_gcfg, outcomes=None):
        return [
            {"maker": "SMART1", "base_address": "MEME", "amount_usd": 1000,
             "timestamp": 100, "_source": "gmgn-smartmoney",
             "price_usd": 0.01,
             "base_token": {"symbol": "MEME", "hot_level": 2,
                            "launchpad": "pump"}},
            {"maker": "SMART2", "base_address": "MEME", "cost_usd": 2500,
             "timestamp": 120, "_source": "gmgn-smartmoney",
             "base_token": {"symbol": "MEME"}},
            {"maker": "KOL1", "base_address": "MEME", "amount_usd": 750,
             "timestamp": 130, "_source": "gmgn-kol",
             "base_token": {"symbol": "MEME"}},
            {"maker": "NOPE", "base_address": SOL_MINT, "amount_usd": 999,
             "_source": "gmgn-smartmoney"},
        ]

    monkeypatch.setattr("memehound.sources.gmgn_track_trades", fake_trades)

    out = asyncio.run(
        S._gmgn_track_tokens(cfg.gmgn))
    fields = out["MEME"]

    assert fields["gmgn_smart_buyers"] == 2
    assert fields["gmgn_smart_buy_count"] == 2
    assert fields["gmgn_smart_buy_usd"] == 3500
    assert fields["gmgn_kol_buyers"] == 1
    assert fields["gmgn_kol_buy_count"] == 1
    assert fields["gmgn_kol_buy_usd"] == 750
    assert fields["gmgn_last_buy_at"] == 130
    assert fields["gmgn_signal_count"] == 3
    assert fields["gmgn_signal_types"] == {12, 13}
    assert fields["gmgn_smart_degen_count"] == 2
    assert fields["gmgn_renowned_count"] == 1
    assert fields["_sources"] == {"gmgn-smartmoney", "gmgn-kol"}
    assert SOL_MINT not in out


def test_gmgn_track_wallets_ignore_quote_asset_buys(monkeypatch, cfg):
    async def fake_trades(_gcfg):
        return [
            {"maker": "SOLBUY", "base_address": SOL_MINT, "amount_usd": 500,
             "_source": "gmgn-smartmoney"},
            {"maker": "MEMEBUY", "base_address": "MEME", "amount_usd": 500,
             "_source": "gmgn-smartmoney"},
            {"wallet_address": "COSTBUY", "token_address": "COST",
             "cost_usd": 250,
             "_source": "gmgn-smartmoney"},
        ]

    monkeypatch.setattr("memehound.sources.gmgn_track_trades", fake_trades)

    out = asyncio.run(S.gmgn_track_wallets(cfg.gmgn))

    assert out == [("MEMEBUY", "gmgn-smartmoney"),
                   ("COSTBUY", "gmgn-smartmoney")]


def test_gmgn_rate_limit_backoff_blocks_cli_calls(monkeypatch, cfg):
    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("gmgn-cli should not be called during backoff")

    S._gmgn_backoff_until = 0.0
    S._gmgn_note_rate_limit(
        "HTTP 429 RATE_LIMIT_BANNED resets soon (~246s remaining)")

    monkeypatch.setattr("asyncio.create_subprocess_exec", fail_if_called)
    out = asyncio.run(
        S._gmgn_json(["market", "trending", "--chain", "sol"]))

    assert out is None
    assert S._gmgn_backoff_active()
    S._gmgn_backoff_until = 0.0


def test_gmgn_rate_limit_backoff_reads_failed_stdout(monkeypatch):
    class Proc:
        returncode = 1

        async def communicate(self):
            reset = int(time.time()) + 60
            return f'{{"code":429,"reset_at":{reset}}}'.encode(), b""

        def kill(self):
            return None

        async def wait(self):
            return None

    async def fake_exec(*_args, **_kwargs):
        return Proc()

    async def no_wait(_weight):
        return None

    S._gmgn_ready = (time.time(), True)
    S._gmgn_backoff_until = 0.0
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    monkeypatch.setattr("memehound.sources._gmgn_wait_for_budget", no_wait)

    out = asyncio.run(
        S._gmgn_json(["market", "trending", "--chain", "sol"]))

    assert out is None
    assert S._gmgn_backoff_active()
    S._gmgn_backoff_until = 0.0
    S._gmgn_ready = (0.0, False)


def test_gmgn_budget_waits_when_tokens_exhausted(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    old = (S.GMGN_RATE_PER_S, S.GMGN_BURST, S.GMGN_MIN_CALL_INTERVAL_S,
           S._gmgn_tokens, S._gmgn_budget_at, S._gmgn_last_call)
    S.GMGN_RATE_PER_S = 2.0
    S.GMGN_BURST = 2.0
    S.GMGN_MIN_CALL_INTERVAL_S = 0.0
    S._gmgn_tokens = 0.0
    S._gmgn_budget_at = time.time()
    S._gmgn_last_call = 0.0
    monkeypatch.setattr("memehound.sources.asyncio.sleep", fake_sleep)

    asyncio.run(S._gmgn_wait_for_budget(2))

    assert sleeps and sleeps[0] > 0
    (S.GMGN_RATE_PER_S, S.GMGN_BURST, S.GMGN_MIN_CALL_INTERVAL_S,
     S._gmgn_tokens, S._gmgn_budget_at, S._gmgn_last_call) = old


def test_gmgn_route_weights_match_documented_limits():
    assert S._gmgn_weight(["market", "trending"]) == 1
    assert S._gmgn_weight(["market", "kline"]) == 2
    assert S._gmgn_weight(["market", "signal"]) == 3
    assert S._gmgn_weight(["market", "hot-searches"]) == 3
    assert S._gmgn_weight(["market", "trenches"]) == 3
    assert S._gmgn_weight(["track", "smartmoney"]) == 1
    assert S._gmgn_weight(["track", "kol"]) == 1
    assert S._gmgn_weight(["track", "follow-wallet"]) == 3
    assert S._gmgn_weight(["token", "info"]) == 1
    assert S._gmgn_weight(["token", "security"]) == 1
    assert S._gmgn_weight(["token", "pool"]) == 1
    assert S._gmgn_weight(["token", "holders"]) == 5
    assert S._gmgn_weight(["token", "traders"]) == 5


def test_gmgn_deep_does_not_rewind_fresh_pair_market_fields(cfg, monkeypatch):
    class Rpc:
        async def mint_info(self, _mint):
            return None

        def unavailable(self, _method):
            return True

    async def gmgn_deep(_mint, _gcfg):
        return {
            "price_usd": 4.82,
            "fdv": 4_268_907_720.0,
            "liquidity_usd": 175_856.55,
            "pair_address": "STALEPAIR",
            "dex": "raydium",
            "gmgn_holder_count": 1234,
            "gmgn_signal_types": {7},
        }

    async def none(*_args, **_kwargs):
        return None

    async def no_trades(*_args):
        return []

    monkeypatch.setattr("memehound.safety.S.rug_summary", none)
    monkeypatch.setattr("memehound.safety.S.gmgn_token_deep", gmgn_deep)
    monkeypatch.setattr("memehound.safety.S.roundtrip_pct", none)
    monkeypatch.setattr("memehound.safety.S.gecko_trades", no_trades)

    tok = Token(mint="M", symbol="LIVE", price_usd=0.000000007072,
                fdv=7.0, liquidity_usd=0.78, pair_address="LIVEPAIR",
                dex="pumpfun")
    tok._pair_market_seen_at = time.time()

    enricher = safety.Enricher(Rpc(), cfg)
    asyncio.run(enricher.enrich(tok))

    assert tok.price_usd == 0.000000007072
    assert tok.fdv == 7.0
    assert tok.liquidity_usd == 0.78
    assert tok.pair_address == "LIVEPAIR"
    assert tok.dex == "pumpfun"
    assert tok.gmgn_holder_count == 1234
    assert tok.gmgn_signal_types == {7}


class _EnrichRpc:
    async def mint_info(self, _mint):
        return None

    def unavailable(self, _method):
        return True


def _offline_enricher(cfg, monkeypatch, gmgn_deep):
    async def none(*_args, **_kwargs):
        return None

    async def no_trades(*_args):
        return []

    monkeypatch.setattr("memehound.safety.S.rug_summary", none)
    monkeypatch.setattr("memehound.safety.S.gmgn_token_deep", gmgn_deep)
    monkeypatch.setattr("memehound.safety.S.roundtrip_pct", none)
    monkeypatch.setattr("memehound.safety.S.gecko_trades", no_trades)
    return safety.Enricher(_EnrichRpc(), cfg)


def _poisoned_deep():
    async def gmgn_deep(_mint, _gcfg):
        return {
            "price_usd": 4.82,
            "fdv": 4_268_907_720.0,
            "market_cap_usd": 4_000_000_000.0,
            "liquidity_usd": 175_856.55,
            "pair_address": "GMGN-OTHER-POOL",
            "dex": "raydium",
            "gmgn_holder_count": 1234,
        }
    return gmgn_deep


def test_gmgn_deep_cannot_poison_a_stale_trusted_pair(cfg, monkeypatch):
    """1C validator WARN-1: with the pair market >180s stale, the enricher
    merged GMGN deep market fields (pair_address and dex included) via raw
    setattr — one poisoned enrich made the merge authority reject the REAL
    Dex pool as a downgrade. A deep row naming a DIFFERENT pool must not
    touch canonical market fields, and the real pool must stay mergeable."""
    from memehound.discovery_contract import MarketObservation
    from memehound.scanner import apply_market_observation

    enricher = _offline_enricher(cfg, monkeypatch, _poisoned_deep())
    old_seen = time.time() - 300                   # stale beyond the 180s TTL
    tok = Token(mint="M", symbol="LIVE", price_usd=0.001, fdv=90_000.0,
                liquidity_usd=40_000.0, pair_address="DEX-REAL",
                dex="pumpswap", seen_at=old_seen)
    tok._pair_market_seen_at = old_seen

    asyncio.run(enricher.enrich(tok))

    assert tok.pair_address == "DEX-REAL"
    assert tok.dex == "pumpswap"
    assert tok.price_usd == 0.001
    assert tok.fdv == 90_000.0
    assert tok.market_cap_usd == 0.0
    assert tok.liquidity_usd == 40_000.0
    assert tok.gmgn_holder_count == 1234           # supporting still flows
    # and the REAL Dex pool still merges afterwards — no poisoned incumbent
    result = apply_market_observation(tok, MarketObservation.build(
        source="dex-pairs", received_at=time.time(), fields={
            "pair_address": "DEX-REAL", "dex": "pumpswap",
            "price_usd": 0.0011, "liquidity_usd": 41_000.0}))
    assert result.market_applied
    assert tok.price_usd == 0.0011


def test_gmgn_deep_same_pool_refresh_applies_when_stale(cfg, monkeypatch):
    """Pinned safe case: a deep row naming the SAME pool as the trusted pair
    may refresh market fields once the pair market has gone stale."""
    async def gmgn_deep(_mint, _gcfg):
        return {
            "price_usd": 0.002, "liquidity_usd": 44_000.0,
            "pair_address": "DEX-REAL", "dex": "pumpswap",
            "gmgn_holder_count": 55,
        }

    enricher = _offline_enricher(cfg, monkeypatch, gmgn_deep)
    old_seen = time.time() - 300
    tok = Token(mint="M", price_usd=0.001, liquidity_usd=40_000.0,
                pair_address="DEX-REAL", dex="pumpswap", seen_at=old_seen)
    tok._pair_market_seen_at = old_seen

    asyncio.run(enricher.enrich(tok))

    assert tok.price_usd == 0.002
    assert tok.liquidity_usd == 44_000.0
    assert tok.pair_address == "DEX-REAL"
    assert tok.seen_at > old_seen                  # genuine same-pool market
    assert tok._pair_market_seen_at == old_seen    # but never pair trust


def test_gmgn_deep_may_establish_market_without_a_trusted_pair(
        cfg, monkeypatch):
    """Pinned safe case: a coin with no trusted pair market (no Dex row yet)
    still takes GMGN deep market fields — outage insurance unchanged."""
    enricher = _offline_enricher(cfg, monkeypatch, _poisoned_deep())
    tok = Token(mint="M")

    asyncio.run(enricher.enrich(tok))

    assert tok.pair_address == "GMGN-OTHER-POOL"
    assert tok.price_usd == 4.82
    assert tok.gmgn_holder_count == 1234
    assert tok.seen_at > 0                         # anchored market evidence
    assert float(getattr(tok, "_pair_market_seen_at", 0.0) or 0.0) == 0.0


def test_gmgn_deep_cached_row_cannot_invent_freshness(cfg, monkeypatch):
    """A cached deep row re-applied on a later enrich carries its FETCH
    time: it may re-assert field values but never advance market freshness
    past the moment the provider actually answered."""
    async def never_called(_mint, _gcfg):
        raise AssertionError("cache must serve this enrich")

    enricher = _offline_enricher(cfg, monkeypatch, never_called)
    now = time.time()
    fetched_at = now - 500
    enricher._gmgn["M"] = (fetched_at, {
        "price_usd": 0.002, "liquidity_usd": 44_000.0,
        "pair_address": "DEX-REAL", "dex": "pumpswap",
    })
    seen = now - 400                               # newer than the fetch
    tok = Token(mint="M", price_usd=0.001, liquidity_usd=40_000.0,
                pair_address="DEX-REAL", dex="pumpswap", seen_at=seen)
    tok._pair_market_seen_at = seen

    asyncio.run(enricher.enrich(tok))

    assert tok.price_usd == 0.002                  # values still re-apply
    assert tok.seen_at == seen                     # freshness did not move


def test_no_market_attribute_writes_hide_in_safety_module():
    """AST tripwire (WARN-1 extension): safety.py may not assign canonical
    pair-market attributes directly — market-bearing fields reach a token
    only through the merge authority."""
    import ast as ast_mod

    import memehound.safety as safety_module
    from memehound.discovery_contract import PAIR_MARKET_FIELDS

    with open(safety_module.__file__, encoding="utf-8") as fh:
        tree = ast_mod.parse(fh.read())
    offenders = [
        f"{node.attr}:{node.lineno}"
        for node in ast_mod.walk(tree)
        if isinstance(node, ast_mod.Attribute)
        and isinstance(node.ctx, ast_mod.Store)
        and node.attr in PAIR_MARKET_FIELDS
    ]
    assert not offenders, offenders


def test_scanner_keeps_dex_market_cap_after_gmgn_deep(cfg, monkeypatch):
    class Rpc:
        async def mint_info(self, _mint):
            return None

        def unavailable(self, _method):
            return True

    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    created = int((time.time() - 300) * 1000)

    async def gmgn_market(_gcfg):
        return {
            "M": {
                "_sources": {"gmgn-signal"},
                "symbol": "STALE",
                "price_usd": 4.82,
                "liquidity_usd": 175_856.55,
                "fdv": 4_268_907_720.0,
                "vol_m5": 9_000,
                "vol_h1": 12_000,
                "buys_m5": 45,
                "sells_m5": 9,
                "chg_m5": 4.0,
                "pair_created_ms": created,
                "pair_address": "STALEPAIR",
            }
        }

    async def dex_pairs(_mints):
        return {
            "M": {
                "symbol": "LIVE",
                "price_usd": 0.00001,
                "liquidity_usd": 60_000,
                "fdv": 10_000.0,
                "vol_m5": 9_000,
                "vol_h1": 12_000,
                "buys_m5": 45,
                "sells_m5": 9,
                "chg_m5": 4.0,
                "pair_created_ms": created,
                "pair_address": "LIVEPAIR",
                "dex": "pumpfun",
            }
        }

    async def gmgn_deep(_mint, _gcfg):
        return {
            "price_usd": 4.82,
            "fdv": 4_268_907_720.0,
            "liquidity_usd": 175_856.55,
            "pair_address": "STALEPAIR",
            "dex": "raydium",
            "gmgn_holder_count": 888,
        }

    async def none(*_args, **_kwargs):
        return None

    async def no_trades(*_args):
        return []

    cfg._d["enrich_top_n"] = 1
    cfg.gmgn._d["deep_max_per_scan"] = 1
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", dex_pairs)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens",
                        gmgn_market)
    monkeypatch.setattr("memehound.safety.S.rug_summary", none)
    monkeypatch.setattr("memehound.safety.S.gmgn_token_deep", gmgn_deep)
    monkeypatch.setattr("memehound.safety.S.roundtrip_pct", none)
    monkeypatch.setattr("memehound.safety.S.gecko_trades", no_trades)

    scanner = Scanner(cfg, rpc=Rpc())
    ranked = asyncio.run(scanner.scan())

    assert ranked and ranked[0].mint == "M"
    assert ranked[0].symbol == "LIVE"
    assert ranked[0].price_usd == 0.00001
    assert ranked[0].fdv == 10_000.0
    assert ranked[0].liquidity_usd == 60_000
    assert ranked[0].pair_address == "LIVEPAIR"
    assert ranked[0].dex == "pumpfun"
    assert ranked[0].gmgn_holder_count == 888


def test_scanner_caps_gmgn_deep_checks_per_scan(cfg, monkeypatch):
    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    async def gmgn(_gcfg):
        created = int((time.time() - 300) * 1000)
        fields = {}
        for i in range(3):
            fields[f"GMGN{i}"] = {
                "_sources": {"gmgn-trending-5m"},
                "symbol": f"G{i}",
                "price_usd": 0.001 + i * 0.0001,
                "liquidity_usd": 60_000,
                "vol_m5": 8_000,
                "vol_h1": 12_000,
                "buys_m5": 40,
                "sells_m5": 8,
                "chg_m5": 6.0,
                "pair_created_ms": created,
                "pair_address": f"PAIR{i}",
            }
        return fields

    seen = []

    async def enrich(self, tok):
        seen.append((tok.mint, set(self.gmgn_deep_allowed or set())))

    cfg._d["enrich_top_n"] = 3
    cfg.gmgn._d["deep_max_per_scan"] = 1
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", gmgn)
    monkeypatch.setattr("memehound.safety.Enricher.enrich", enrich)

    scanner = Scanner(cfg, rpc=object())
    asyncio.run(scanner.scan())

    assert len(seen) == 3
    assert all(len(allowed) == 1 for _mint, allowed in seen)


def test_gmgn_cannot_vouch_for_authorities(cfg, monkeypatch):
    """Authorities are chain-only: gmgn saying 'renounced' during an RPC
    outage must not satisfy the fail-closed gates (review 2026-07-11)."""
    import asyncio
    from types import SimpleNamespace

    from memehound.safety import Enricher

    async def none(*_a, **_k):
        return None

    async def deep(*_a, **_k):
        return {"mint_renounced": True, "freeze_renounced": True,
                "gmgn_rug_ratio": 0.05}

    monkeypatch.setattr("memehound.safety.S.rug_summary", none)
    monkeypatch.setattr("memehound.safety.S.roundtrip_pct", none)
    monkeypatch.setattr("memehound.safety.S.gmgn_token_deep", deep)
    e = Enricher(SimpleNamespace(mint_info=none), cfg)
    tok = Token(mint="M", symbol="T")
    asyncio.run(e.enrich(tok))
    assert tok.mint_renounced is None            # gmgn can't vouch
    assert tok.freeze_renounced is None
    assert tok.gmgn_rug_ratio == 0.05            # other gmgn fields merge


def test_enricher_routes_honeypot_probe_to_candidate_organization(
        cfg, monkeypatch):
    from types import SimpleNamespace

    from memehound.jupiter_priority import FREE_CANDIDATES

    async def none(*_args, **_kwargs):
        return None

    seen = []

    async def roundtrip(_mint, _probe_sol, *, lane, priority, outcome=None):
        seen.append((lane, priority))
        return 98.0

    monkeypatch.setattr("memehound.safety.S.rug_summary", none)
    monkeypatch.setattr("memehound.safety.S.gmgn_token_deep", none)
    monkeypatch.setattr("memehound.safety.S.roundtrip_pct", roundtrip)
    enricher = safety.Enricher(SimpleNamespace(mint_info=none), cfg)
    tok = Token(mint="M", symbol="T")

    asyncio.run(enricher.enrich(tok))

    assert seen == [(FREE_CANDIDATES, "candidate_enrichment")]
    assert tok.roundtrip_pct == 98.0


# --------------------------------------------------- category 1C: parse-true


class _FakeProc:
    def __init__(self, stdout=b"", stderr=b"", returncode=0):
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode

    async def communicate(self):
        return self._stdout, self._stderr

    def kill(self):
        return None

    async def wait(self):
        return None


def _gmgn_call_with(monkeypatch, stdout=b"", stderr=b"", returncode=0,
                    args=("market", "trending")):
    async def ready():
        return True

    async def no_wait(_weight):
        return None

    async def fake_exec(*_args, **_kwargs):
        return _FakeProc(stdout, stderr, returncode)

    monkeypatch.setattr(S, "_gmgn_config_ok", ready)
    monkeypatch.setattr(S, "_gmgn_wait_for_budget", no_wait)
    monkeypatch.setattr(S.gmgn_budget, "should_refuse", lambda: False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return asyncio.run(S._gmgn_json(list(args)))


def test_gmgn_false_green_outputs_stay_invalid_not_successful(monkeypatch):
    """Exit zero proves only that the CLI returned. Invalid JSON, a JSON
    null, a wrong top-level type, an error envelope and a success envelope
    with its required data missing are all completed-but-invalid: the
    attempt clock advances, the success clock must not."""
    from memehound import gmgn_meter

    cases = [
        (b"not-json-at-all", "unparseable"),
        (b"null", "unparseable"),
        (b'"just a string"', "wrong-top-level"),
        (b"5", "wrong-top-level"),
        (b'{"code":403,"msg":"denied"}', "error-envelope"),
        (b'{"code":0,"msg":"success"}', "missing-data"),
        (b'{"code":0,"data":"not-a-container"}', "malformed-data"),
    ]
    for n, (stdout, _why) in enumerate(cases, start=1):
        assert _gmgn_call_with(monkeypatch, stdout=stdout) is None, stdout
        snapshot = gmgn_meter.snapshot()
        assert snapshot["outcomes"]["ok"] == 0, stdout
        assert snapshot["outcomes"]["failed"] == n, stdout
        assert snapshot["last_ok"] == 0, stdout
        assert snapshot["last_invalid"] > 0, stdout
        assert snapshot["last_outcome"] == "invalid", stdout
        assert snapshot["consecutive_failures"] == n, stdout
        assert snapshot["last_attempt"] > 0, stdout


def test_gmgn_empty_success_still_advances_liveness(monkeypatch):
    """A documented valid empty result IS success: the feed answered and
    honestly had nothing. Both the bare list and the code-0 envelope with
    an explicitly null/empty data container count."""
    from memehound import gmgn_meter

    assert _gmgn_call_with(monkeypatch, stdout=b"[]") == []
    assert _gmgn_call_with(
        monkeypatch, stdout=b'{"code":0,"data":[]}') == {"code": 0,
                                                         "data": []}
    assert _gmgn_call_with(
        monkeypatch, stdout=b'{"code":0,"data":null}') == {"code": 0,
                                                           "data": None}
    snapshot = gmgn_meter.snapshot()
    assert snapshot["outcomes"]["ok"] == 3
    assert snapshot["last_ok"] > 0
    assert snapshot["last_invalid"] == 0
    assert snapshot["consecutive_failures"] == 0
    assert snapshot["last_outcome"] == "ok"


def test_gmgn_valid_parse_resets_consecutive_failures(monkeypatch):
    from memehound import gmgn_meter

    assert _gmgn_call_with(monkeypatch, stdout=b"garbage") is None
    assert _gmgn_call_with(monkeypatch, stdout=b"more-garbage") is None
    assert _gmgn_call_with(
        monkeypatch, stdout=b'{"code":0,"data":[{"address":"M"}]}'
    ) is not None
    snapshot = gmgn_meter.snapshot()
    assert snapshot["consecutive_failures"] == 0
    assert snapshot["last_outcome"] == "ok"
    assert snapshot["last_ok"] >= snapshot["last_invalid"] > 0


def test_gmgn_transient_timeout_stays_unknown_not_invalid(monkeypatch):
    """A timeout is the provider never deciding: it advances the attempt
    clock and the failure streak but must not claim the output was
    invalid — unknown stays unknown."""
    from memehound import gmgn_meter

    async def ready():
        return True

    async def no_wait(_weight):
        return None

    class HangingProc(_FakeProc):
        async def communicate(self):
            await asyncio.sleep(30)

    async def fake_exec(*_args, **_kwargs):
        return HangingProc()

    monkeypatch.setattr(S, "_gmgn_config_ok", ready)
    monkeypatch.setattr(S, "_gmgn_wait_for_budget", no_wait)
    monkeypatch.setattr(S.gmgn_budget, "should_refuse", lambda: False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    assert asyncio.run(S._gmgn_json(["market", "trending"],
                                    timeout=0.01)) is None
    snapshot = gmgn_meter.snapshot()
    assert snapshot["outcomes"]["timeout"] == 1
    assert snapshot["last_ok"] == 0
    assert snapshot["last_invalid"] == 0
    assert snapshot["consecutive_failures"] == 1
    assert snapshot["last_outcome"] == "timeout"


def test_gmgn_reflected_secrets_never_reach_meter_state(monkeypatch,
                                                        tmp_path):
    """Server-reflected credentials in provider output must never survive
    into the persisted meter state or any retained error text."""
    from memehound import gmgn_meter

    secret = "sk-live-REFLECTED-SECRET-42"
    monkeypatch.setattr(S, "GMGN_KEY", secret)
    stderr = (f"denied for key {secret}: HTTP 429 RATE_LIMIT "
              f"~60s remaining").encode()
    was_backoff = S._gmgn_backoff_until
    try:
        assert _gmgn_call_with(monkeypatch, stdout=b"", stderr=stderr,
                               returncode=1) is None
        gmgn_meter.flush()
        state_text = (tmp_path / "gmgn-spent.json").read_text()
        assert secret not in state_text
        assert secret not in json.dumps(gmgn_meter.snapshot())
    finally:
        S._gmgn_backoff_until = was_backoff
