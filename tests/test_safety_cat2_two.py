"""audit-2026-09-21 Category 2, items 1 and 2 (Z-build-cat2-two).

1. A failed SELL quote in the honeypot probe must be unknown (None), never a
   fresh 0% round-trip: unknown does not hard-reject a candidate and does not
   force-close a held position. One audit row `safety/roundtrip-unknown`
   carries the outcome kind.
2. A fresh GMGN zero on a zero_valid field (rug_ratio 0 = clean) must reach
   the field writer and replace the older risk with the new stamp.
"""
import asyncio
import time

from memehound import safety, sources as S
from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


MINT = "MintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


class FakeRpc:
    async def mint_info(self, mint):
        return {"mint_renounced": True, "freeze_renounced": True, "decimals": 6,
                "supply": 10 ** 15, "token2022": False}

    def unavailable(self, name):
        return True

    async def top10_pct(self, *a):
        return None


class RecordingAudit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append((stage, action, fields))


def _enricher(cfg, monkeypatch, sell_kind):
    async def fake_jup_quote(in_mint, out_mint, amount_raw, slippage_bps=250, *,
                             lane=None, priority=None, outcome=None):
        if in_mint == S.SOL_MINT:
            return {"outAmount": "123456789"}
        if outcome is not None:
            outcome["kind"] = sell_kind
            outcome["status"] = 429 if sell_kind == "rate_limited" else 400
        return None

    async def none(*a, **k):
        return None

    async def empty(*a, **k):
        return {}

    async def zero(*a, **k):
        return 0.0

    monkeypatch.setattr(S, "jup_quote", fake_jup_quote)
    monkeypatch.setattr(S, "rug_summary", none)
    monkeypatch.setattr(S, "gmgn_token_deep", empty)
    monkeypatch.setattr(S, "sol_price", zero)
    audit = RecordingAudit()
    return safety.Enricher(FakeRpc(), cfg, audit=audit), audit


def test_sell_leg_rate_limit_is_unknown_not_a_zero_roundtrip(cfg, monkeypatch):
    enr, audit = _enricher(cfg, monkeypatch, "rate_limited")
    tok = Token(mint=MINT, symbol="AAA", liquidity_usd=50_000.0, price_usd=0.01)
    run(enr.enrich(tok))
    safety.score(tok, cfg)

    assert tok.roundtrip_pct is None
    assert tok.roundtrip_at is None
    assert enr._trip[MINT][1] is None
    assert tok.verdict != "🔴"          # unknown never hard-rejects
    assert Trader.hard_rug_reasons(
        type("T", (), {"cfg": cfg})(), tok) == []
    rows = [r for r in audit.rows if r[:2] == ("safety", "roundtrip-unknown")]
    assert len(rows) == 1
    assert rows[0][2]["mint"] == MINT
    assert rows[0][2]["reason"] == "rate_limited"
    assert rows[0][2]["evidence"]["kind"] == "rate_limited"


def test_sell_leg_no_route_is_still_a_zero_roundtrip(cfg, monkeypatch):
    enr, audit = _enricher(cfg, monkeypatch, "no_route")
    tok = Token(mint=MINT, symbol="AAA", liquidity_usd=50_000.0, price_usd=0.01)
    run(enr.enrich(tok))
    safety.score(tok, cfg)

    assert tok.roundtrip_pct == 0.0
    assert tok.verdict == "🔴"
    assert Trader.hard_rug_reasons(
        type("T", (), {"cfg": cfg})(), tok) == ["bad-roundtrip"]
    assert not [r for r in audit.rows if r[1] == "roundtrip-unknown"]


def test_enricher_without_audit_handle_still_enriches(cfg, monkeypatch):
    _enricher(cfg, monkeypatch, "server_error")
    enr = safety.Enricher(FakeRpc(), cfg)          # the old two-arg form
    tok = Token(mint=MINT, symbol="AAA", liquidity_usd=50_000.0, price_usd=0.01)
    run(enr.enrich(tok))
    assert tok.roundtrip_pct is None


# --- item 2: a fresh GMGN zero on a zero_valid field is a reading ------------

def test_fresh_gmgn_zero_risk_replaces_older_risk_with_new_stamp(cfg):
    now = time.time()
    t0, t1 = now - 600, now - 1
    tok = Token(mint="M")
    safety._apply_gmgn_deep(tok, {"gmgn_rug_ratio": 0.6, "gmgn_bundler_rate": 0.5}, t0, t0)
    assert tok.gmgn_rug_ratio == 0.6
    safety._apply_gmgn_deep(tok, {"gmgn_rug_ratio": 0.0, "gmgn_bundler_rate": 0.0}, t1, t1)
    assert tok.gmgn_rug_ratio == 0.0
    assert tok.gmgn_bundler_rate == 0.0
    assert tok._field_provenance["gmgn_rug_ratio"].receipt_ts == t1
    # the real consumers: the score veto (rug_ratio > 0.3) and the trader's
    # soft rug reason both read the fresh 0, not the superseded 0.6
    assert not (tok.gmgn_rug_ratio is not None and tok.gmgn_rug_ratio > 0.3)
    assert Trader.soft_rug_reasons(
        type("T", (), {"cfg": cfg})(), tok) == []


def test_gmgn_none_stays_missing():
    tok = Token(mint="M")
    safety._apply_gmgn_deep(tok, {"gmgn_rug_ratio": None}, 10_000, 10_000)
    assert tok.gmgn_rug_ratio is None
    assert "gmgn_rug_ratio" not in getattr(tok, "_field_provenance", {})


def test_gmgn_zero_on_zero_means_unknown_field_follows_its_contract():
    from memehound.source_contract import FIELD_CONTRACTS
    assert FIELD_CONTRACTS["gmgn_sniper_count"].zero_valid is False
    tok = Token(mint="M")
    safety._apply_gmgn_deep(tok, {"gmgn_sniper_count": 7}, 9_000, 9_000)
    safety._apply_gmgn_deep(tok, {"gmgn_sniper_count": 0}, 10_000, 10_000)
    assert tok.gmgn_sniper_count == 7                # zero = unknown there
    assert tok._field_provenance["gmgn_sniper_count"].receipt_ts == 9_000


def test_cache_fill_then_live_zero_clears_the_risk_and_the_cache_stamp(cfg, monkeypatch):
    from memehound.field_provenance import write_fields
    now = 100_000.0
    monkeypatch.setattr(safety.time, "time", lambda: now)
    tok = Token(mint="M")
    write_fields(tok, {"gmgn_rug_ratio": 0.6, "gmgn_rug_src": "cache", "gmgn_rug_age_h": 5.0},
                 source="gmgn-cache", received_at=now - 5 * 3600, now=now,
                 allow_zero=("gmgn_rug_age_h",))
    gmgn = {"gmgn_rug_ratio": 0.0}
    safety._apply_gmgn_deep(tok, gmgn, now - 1, now)
    write_fields(tok, {"gmgn_rug_src": "", "gmgn_rug_age_h": None},
                 source="gmgn-deep", received_at=now - 1,
                 allow_zero=("gmgn_rug_src",), clear_unknown=True)
    safety._rug_cache_fallback(tok, cfg, True, gmgn)
    assert tok.gmgn_rug_ratio == 0.0
    assert tok.gmgn_rug_src == ""
