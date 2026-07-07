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
