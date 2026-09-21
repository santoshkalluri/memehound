"""Audit 2026-09-21 finding 2: the cold wallet_history walk recorded a
transiently-missing transaction as 'covered, no events' and committed the
cache cursor over it, so every later call served a history with a hole.
Drives the real wallet_history + WalletCache; only RPC I/O is stubbed."""
import time

import asyncio


import memehound.tracker as T
from memehound.walletcache import WalletCache

ADDR = "WALLET_B"
NOW = time.time()


class _Rpc:
    def __init__(self):
        self.miss_s2 = True
        self.tx_calls = []

    async def transactions_for_address(self, addr, limit=100,
                                       pagination_token=None):
        return None, None            # Helius fast path unavailable -> classic

    async def signatures(self, addr, limit=50, before=None):
        if before:
            return []
        return [{"signature": "S1", "blockTime": NOW - 100, "err": None},
                {"signature": "S2", "blockTime": NOW - 200, "err": None}]

    async def transactions(self, sigs, chunk_size=20):
        self.tx_calls.append(list(sigs))
        out = []
        for s in sigs:
            if s == "S2" and self.miss_s2:
                out.append(None)     # transient getTransaction miss
            else:
                out.append({"sig": s})
        return out


async def _sol_price():
    return 100.0


def _fake_parse(tx, wallet, solp):
    if not tx:
        return []                    # same as the real parse_swaps(None)
    ts = NOW - (100 if tx["sig"] == "S1" else 200)
    return [{"side": "BUY", "mint": "MINT_" + tx["sig"], "token_amount": 1.0,
             "sol_amount": 1.0, "ts": ts}]


def test_cold_walk_does_not_cache_a_fetch_miss_as_covered(tmp_path, monkeypatch):
    asyncio.run(_test_cold_walk_does_not_cache_a_fetch_miss_as_covered(tmp_path, monkeypatch))


async def _test_cold_walk_does_not_cache_a_fetch_miss_as_covered(tmp_path, monkeypatch):
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _fake_parse)
    rpc = _Rpc()
    cache = WalletCache(str(tmp_path / "wallet-events.db"))

    first = await T.wallet_history(rpc, ADDR, max_swaps=20, max_tx=30,
                                   cache=cache)
    assert [e.sig for e in first] == ["S1"]      # this call: honest miss
    cur = cache.cursor(ADDR)
    if cur is not None:
        assert cur[2] > NOW - 200, (
            "cache floor covers the missing tx S2: hole cached as complete")

    rpc.miss_s2 = False              # the RPC has recovered
    again = await T.wallet_history(rpc, ADDR, max_swaps=20, max_tx=30,
                                   cache=cache)
    assert sorted(e.sig for e in again) == ["S1", "S2"], (
        "S2's swap never came back: the hole was served from cache")
    # and once it is really covered, the cache serves it warm
    calls = len(rpc.tx_calls)
    third = await T.wallet_history(rpc, ADDR, max_swaps=20, max_tx=30,
                                   cache=cache)
    assert sorted(e.sig for e in third) == ["S1", "S2"]
    assert len(rpc.tx_calls) == calls


def test_cold_walk_without_a_miss_still_caches(tmp_path, monkeypatch):
    asyncio.run(_test_cold_walk_without_a_miss_still_caches(tmp_path, monkeypatch))


async def _test_cold_walk_without_a_miss_still_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _fake_parse)
    rpc = _Rpc()
    rpc.miss_s2 = False
    cache = WalletCache(str(tmp_path / "wallet-events.db"))
    first = await T.wallet_history(rpc, ADDR, max_swaps=20, max_tx=30,
                                   cache=cache)
    assert sorted(e.sig for e in first) == ["S1", "S2"]
    calls = len(rpc.tx_calls)
    again = await T.wallet_history(rpc, ADDR, max_swaps=20, max_tx=30,
                                   cache=cache)
    assert sorted(e.sig for e in again) == ["S1", "S2"]
    assert len(rpc.tx_calls) == calls       # served warm, no refetch
