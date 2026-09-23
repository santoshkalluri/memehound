import asyncio


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_dex_token_pairs_fetches_batches_concurrently(monkeypatch):
    from memehound import sources as S

    inflight = 0
    max_inflight = 0
    calls = []

    async def get_json(url, **_kw):
        nonlocal inflight, max_inflight
        calls.append(url)
        inflight += 1
        max_inflight = max(max_inflight, inflight)
        await asyncio.sleep(0)
        inflight -= 1
        return {"pairs": []}

    monkeypatch.setattr(S.HTTP, "get_json", get_json)

    run(S.dex_token_pairs([f"M{i}" for i in range(45)]))

    assert len(calls) == 3
    assert max_inflight > 1


def test_dex_pair_market_cap_separates_fdv_from_reliable_mcap():
    from memehound import sources as S

    normal = S.pair_to_fields({
        "chainId": "solana",
        "dexId": "pumpswap",
        "baseToken": {"symbol": "OK", "name": "OK"},
        "priceUsd": "0.001",
        "fdv": 1_000_000,
        "marketCap": 950_000,
        "liquidity": {"usd": 50_000},
    })
    virtual_curve = S.pair_to_fields({
        "chainId": "solana",
        "dexId": "meteora",
        "labels": ["DYN2"],
        "baseToken": {"symbol": "BAD", "name": "BAD"},
        "priceUsd": "8.52",
        "fdv": 8_524_338_020,
        "marketCap": 8_524_338_020,
        "liquidity": {"usd": 167_375.35},
    })

    assert normal["fdv"] == 1_000_000
    assert normal["market_cap_usd"] == 950_000
    assert virtual_curve["fdv"] == 8_524_338_020
    assert virtual_curve["market_cap_usd"] == 0.0


# --- audit-2026-09-21 Category 2 item 1: the sell leg of the honeypot probe ---
# A Jupiter 429 / 5xx / transport failure on the SELL quote is "Jupiter never
# decided", not "you cannot sell". Only the server's own no_route is a 0%.

def _probe_legs(sell_kind=None, sell_payload=None, buy_payload=None):
    from memehound import sources as S
    legs = []

    async def fake_jup_quote(in_mint, out_mint, amount_raw, slippage_bps=250, *,
                             lane=None, priority=None, outcome=None):
        if in_mint == S.SOL_MINT:
            legs.append("buy")
            return buy_payload if buy_payload is not None else {"outAmount": "123456789"}
        legs.append("sell")
        if sell_kind is not None and outcome is not None:
            outcome["kind"] = sell_kind
        return sell_payload
    return fake_jup_quote, legs


def test_roundtrip_sell_leg_non_route_failures_are_unknown(monkeypatch):
    from memehound import sources as S
    for kind in ("rate_limited", "server_error", "transport", "total_timeout",
                 "bad_payload"):
        fake, legs = _probe_legs(sell_kind=kind)
        monkeypatch.setattr(S, "jup_quote", fake)
        seen = {}
        got = run(S.roundtrip_pct("MINT", 0.1, lane="x", priority="y", outcome=seen))
        assert got is None, kind
        assert legs == ["buy", "sell"]
        assert seen.get("kind") == kind


def test_roundtrip_sell_leg_no_route_is_a_real_zero(monkeypatch):
    from memehound import sources as S
    fake, _legs = _probe_legs(sell_kind="no_route")
    monkeypatch.setattr(S, "jup_quote", fake)
    seen = {}
    assert run(S.roundtrip_pct("MINT", 0.1, lane="x", priority="y", outcome=seen)) == 0.0
    assert seen.get("kind") == "no_route"


def test_roundtrip_real_near_zero_quote_is_still_a_reading(monkeypatch):
    from memehound import sources as S
    fake, _legs = _probe_legs(sell_payload={"outAmount": "1"})
    monkeypatch.setattr(S, "jup_quote", fake)
    got = run(S.roundtrip_pct("MINT", 0.1, lane="x", priority="y"))
    assert got is not None and 0.0 < got < 1.0


def test_roundtrip_buy_leg_failure_stays_unknown(monkeypatch):
    from memehound import sources as S
    fake, legs = _probe_legs(buy_payload={})
    monkeypatch.setattr(S, "jup_quote", fake)
    assert run(S.roundtrip_pct("MINT", 0.1, lane="x", priority="y")) is None
    assert legs == ["buy"]
