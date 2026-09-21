"""Cold attack 2026-09-21 (record F, B1(2)): a FAILED first signature
page was cached by wallet_history as "empty history, whole window
covered" (floor 0). Every later call was served warm: one 50-row page on
top of a floor that claimed everything, so a wallet with 120 in-window
transactions was graded on its newest 50 forever. Drives the real
wallet_history + WalletCache; only RPC I/O is stubbed."""
import asyncio
import os
import time

import memehound.tracker as T
from memehound.walletcache import WalletCache

A = "WALLET_B"
NOW = time.time()
DAY = 86400


def _row(sig, bt):
    return {"signature": sig, "blockTime": bt, "err": None}


class _PagedRpc:
    """Shaped like memehound.rpc.Rpc: signatures_page() is None when the
    call did not complete, signatures() collapses that to []."""

    def __init__(self, n):
        self.rows = [_row(f"S{i}", NOW - 60 * (i + 1)) for i in range(n)]
        self.page_dead = False

    async def signatures_page(self, addr, limit=20, before=None):
        if self.page_dead:
            return None
        rows = self.rows
        if before:
            rows = rows[[r["signature"] for r in rows].index(before) + 1:]
        return rows[:limit]

    async def signatures(self, addr, limit=20, before=None):
        return await self.signatures_page(addr, limit, before) or []

    async def transaction(self, sig):
        return {"sig": sig}

    async def transactions(self, sigs, chunk_size=20):
        return [await self.transaction(s) for s in sigs]


class _PlainRpc(_PagedRpc):
    """The attacker's double: only signatures(), [] on failure."""
    signatures_page = None

    async def signatures(self, addr, limit=20, before=None):
        if self.page_dead:
            return []
        rows = self.rows
        if before:
            rows = rows[[r["signature"] for r in rows].index(before) + 1:]
        return rows[:limit]


async def _sol_price():
    return 100.0


def _parse(tx, wallet, solp):
    if not tx:
        return []
    i = int(tx["sig"][1:])
    return [{"side": "BUY", "mint": f"M{i}", "token_amount": 1.0,
             "sol_amount": 1.0, "ts": NOW - 60 * (i + 1)}]


async def _hist(rpc, cache):
    return await T.wallet_history(rpc, A, max_swaps=200, max_tx=200,
                                  max_age_s=30 * DAY, cache=cache)


async def _attack(rpc, tmp_path):
    cache = WalletCache(os.path.join(str(tmp_path), "c.db"))
    rpc.page_dead = True
    during = await _hist(rpc, cache)
    recorded = cache.cursor(A)
    rpc.page_dead = False
    later = [len(await _hist(rpc, cache)) for _ in range(3)]
    full = len(await T.wallet_history(rpc, A, max_swaps=200, max_tx=200,
                                      max_age_s=30 * DAY, cache=None))
    return during, recorded, later, full


def test_failed_first_page_is_not_cached_as_covered_paged_rpc(tmp_path, monkeypatch):
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _parse)
    during, recorded, later, full = asyncio.run(_attack(_PagedRpc(120), tmp_path))
    assert during == []
    assert recorded is None, f"outage cached as coverage: {recorded}"
    assert later == [full] * 3, f"{later} served vs {full} on chain"


def test_failed_first_page_is_not_cached_as_covered_plain_rpc(tmp_path, monkeypatch):
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _parse)
    during, recorded, later, full = asyncio.run(_attack(_PlainRpc(120), tmp_path))
    assert during == []
    assert recorded is None, f"outage cached as coverage: {recorded}"
    assert later == [full] * 3, f"{later} served vs {full} on chain"


def test_proven_empty_history_is_still_cached(tmp_path, monkeypatch):
    """A provider that CAN tell failure from emptiness keeps the cheap
    warm path for a wallet with no history at all."""
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _parse)

    async def main():
        rpc = _PagedRpc(0)
        cache = WalletCache(os.path.join(str(tmp_path), "e.db"))
        assert await _hist(rpc, cache) == []
        cur = cache.cursor(A)
        assert cur is not None and cur[2] == 0.0
        assert await _hist(rpc, cache) == []
        assert cache.hits == 1
    asyncio.run(main())


def test_failed_later_page_caps_the_floor_above_the_hole(tmp_path, monkeypatch):
    monkeypatch.setattr(T.S, "sol_price", _sol_price)
    monkeypatch.setattr(T, "parse_swaps", _parse)

    async def main():
        rpc = _PagedRpc(120)
        calls = {"n": 0}
        real = rpc.signatures_page

        async def flaky(addr, limit=20, before=None):
            calls["n"] += 1
            if calls["n"] == 2:
                return None                 # second page fails
            return await real(addr, limit, before)
        rpc.signatures_page = flaky
        cache = WalletCache(os.path.join(str(tmp_path), "f.db"))
        first = await _hist(rpc, cache)
        assert len(first) == 50
        cur = cache.cursor(A)
        assert cur is not None and cur[2] >= NOW - 60 * 50 - 1, cur
        later = await _hist(rpc, cache)
        assert len(later) == 120
    asyncio.run(main())
