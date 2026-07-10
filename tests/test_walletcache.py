"""Wallet event cache: warm reads must equal cold walks, top-ups must fetch
only new transactions, and deeper windows must fall back to a cold walk."""
import asyncio
import time

import pytest

from memehound import scout as scout_mod
from memehound.tracker import wallet_history
from memehound.walletcache import WalletCache

WALLET = "W" * 40
LAMPORTS = 1_000_000_000


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_tx(wallet: str, mint: str, side: str, sol: float, tok: float,
            ts: float, sig: str) -> dict:
    """Minimal jsonParsed tx that parse_swaps reads as one clean swap."""
    lam = int(sol * LAMPORTS)
    pre_sol, post_sol = (10 * LAMPORTS, 10 * LAMPORTS - lam) \
        if side == "BUY" else (10 * LAMPORTS, 10 * LAMPORTS + lam)
    pre_tok, post_tok = (0.0, tok) if side == "BUY" else (tok, 0.0)
    return {
        "blockTime": ts,
        "transaction": {"message": {"accountKeys": [
            {"pubkey": "feepayer1111", "signer": True}]},
            "signatures": [sig]},
        "meta": {
            "err": None, "fee": 5000,
            "preBalances": [10 * LAMPORTS, pre_sol],
            "postBalances": [10 * LAMPORTS, post_sol],
            "preTokenBalances": [{"owner": wallet, "mint": mint,
                                  "uiTokenAmount": {"uiAmount": pre_tok}}],
            "postTokenBalances": [{"owner": wallet, "mint": mint,
                                   "uiTokenAmount": {"uiAmount": post_tok}}],
        },
    }


def _fix_keys(tx: dict, wallet: str) -> dict:
    # wallet must be in accountKeys for parse_swaps; index 1 carries balances
    tx["transaction"]["message"]["accountKeys"] = [
        {"pubkey": "feepayer1111", "signer": True},
        {"pubkey": wallet, "signer": False},
    ]
    return tx


class FakeRpc:
    """Classic-walk provider: signatures + batched transactions only."""

    def __init__(self):
        self.txs: list[dict] = []      # newest first
        self.sig_calls = 0
        self.tx_fetches = 0

    def add_swap(self, mint, side, sol, tok, ts, sig):
        tx = _fix_keys(make_tx(WALLET, mint, side, sol, tok, ts, sig), WALLET)
        self.txs.insert(0, tx)         # keep newest first

    async def signatures(self, addr, limit=20, before=None):
        self.sig_calls += 1
        rows = [{"signature": t["transaction"]["signatures"][0],
                 "blockTime": t["blockTime"], "err": None} for t in self.txs]
        if before is not None:
            idx = next((i for i, r in enumerate(rows)
                        if r["signature"] == before), None)
            rows = rows[idx + 1:] if idx is not None else []
        return rows[:limit]

    async def transaction(self, sig):
        self.tx_fetches += 1
        return next((t for t in self.txs
                     if t["transaction"]["signatures"][0] == sig), None)

    async def transactions(self, sigs, chunk_size=20):
        return [await self.transaction(s) for s in sigs]


@pytest.fixture
def cache(tmp_path):
    return WalletCache(str(tmp_path / "wallet-events.db"))


def _seed(rpc, now):
    rpc.add_swap("MINTA", "BUY", 1.0, 100.0, now - 3000, "sig1")
    rpc.add_swap("MINTA", "SELL", 2.0, 100.0, now - 2000, "sig2")
    rpc.add_swap("MINTB", "BUY", 0.5, 50.0, now - 1000, "sig3")


def test_warm_grade_equals_cold_grade(cache):
    now = time.time()
    rpc = FakeRpc()
    _seed(rpc, now)
    cold = run(wallet_history(rpc, WALLET, 20, max_tx=30, cache=cache))
    cold_fetches = rpc.tx_fetches
    warm = run(wallet_history(rpc, WALLET, 20, max_tx=30, cache=cache))
    assert rpc.tx_fetches == cold_fetches       # zero new heavy fetches
    key = lambda e: (e.ts, e.mint, e.side)
    assert sorted(map(key, warm)) == sorted(map(key, cold))
    g_cold = {k: v for k, v in scout_mod.grade(cold, WALLET).as_dict().items()
              if k != "graded_at"}
    g_warm = {k: v for k, v in scout_mod.grade(warm, WALLET).as_dict().items()
              if k != "graded_at"}
    assert g_cold == g_warm
    assert cache.stats()["hits"] == 1 and cache.stats()["misses"] == 1


def test_incremental_top_up_fetches_only_new_txs(cache):
    now = time.time()
    rpc = FakeRpc()
    _seed(rpc, now)
    run(wallet_history(rpc, WALLET, 20, max_tx=30, cache=cache))
    fetches_after_cold = rpc.tx_fetches
    rpc.add_swap("MINTB", "SELL", 0.9, 50.0, now - 10, "sig4")
    warm = run(wallet_history(rpc, WALLET, 20, max_tx=30, cache=cache))
    assert rpc.tx_fetches == fetches_after_cold + 1   # only sig4 fetched
    assert any(e.sig == "sig4" and e.side == "SELL" for e in warm)
    assert len(warm) == 4


def test_deeper_window_falls_back_to_cold_walk(cache):
    now = time.time()
    rpc = FakeRpc()
    rpc.add_swap("MINTA", "BUY", 1.0, 100.0, now - 20 * 86400, "old1")
    rpc.add_swap("MINTA", "SELL", 3.0, 100.0, now - 100, "new1")
    # 3-day window first: coverage floor = 3d
    short = run(wallet_history(rpc, WALLET, 20, max_tx=30,
                               max_age_s=3 * 86400, cache=cache))
    assert [e.sig for e in short] == ["new1"]
    # 30-day window: cache can't serve, cold walk runs and deepens coverage
    deep = run(wallet_history(rpc, WALLET, 20, max_tx=30,
                              max_age_s=30 * 86400, cache=cache))
    assert {e.sig for e in deep} == {"old1", "new1"}
    # and now the deep window is warm too
    fetches = rpc.tx_fetches
    again = run(wallet_history(rpc, WALLET, 20, max_tx=30,
                               max_age_s=30 * 86400, cache=cache))
    assert rpc.tx_fetches == fetches
    assert {e.sig for e in again} == {"old1", "new1"}


def test_dormant_wallet_serves_empty_from_cursor(cache):
    now = time.time()
    rpc = FakeRpc()
    rpc.add_swap("MINTA", "BUY", 1.0, 100.0, now - 10 * 86400, "old1")
    first = run(wallet_history(rpc, WALLET, 20, max_tx=30,
                               max_age_s=3 * 86400, cache=cache))
    assert first == []
    fetches = rpc.tx_fetches
    second = run(wallet_history(rpc, WALLET, 20, max_tx=30,
                                max_age_s=3 * 86400, cache=cache))
    assert second == [] and rpc.tx_fetches == fetches
    assert cache.stats()["hits"] == 1


def test_dust_filter_parity(cache):
    now = time.time()
    rpc = FakeRpc()
    rpc.add_swap("MINTA", "BUY", 0.001, 1.0, now - 500, "dust1")  # dust
    rpc.add_swap("MINTA", "BUY", 1.0, 100.0, now - 400, "real1")
    cold = run(wallet_history(rpc, WALLET, 20, max_tx=30, cache=cache))
    warm = run(wallet_history(rpc, WALLET, 20, max_tx=30, cache=cache))
    assert [e.sig for e in cold] == ["real1"]
    assert [e.sig for e in warm] == ["real1"]


def test_burst_beyond_one_page_falls_back_to_cold(cache):
    now = time.time()
    rpc = FakeRpc()
    _seed(rpc, now)
    run(wallet_history(rpc, WALLET, 200, max_tx=300, cache=cache))
    for i in range(60):                     # > FRESH_SIG_PAGE new txs
        rpc.add_swap("MINTC", "BUY", 1.0, 10.0, now - 5 + i * 0.01, f"b{i}")
    out = run(wallet_history(rpc, WALLET, 200, max_tx=300, cache=cache))
    assert len(out) == 63                   # everything present, no gaps
    assert cache.stats()["misses"] == 2     # cold, then cold again (burst)


def test_cache_persists_across_instances(tmp_path):
    now = time.time()
    rpc = FakeRpc()
    _seed(rpc, now)
    path = str(tmp_path / "wallet-events.db")
    c1 = WalletCache(path)
    run(wallet_history(rpc, WALLET, 20, max_tx=30, cache=c1))
    c1.close()
    c2 = WalletCache(path)
    fetches = rpc.tx_fetches
    warm = run(wallet_history(rpc, WALLET, 20, max_tx=30, cache=c2))
    assert rpc.tx_fetches == fetches
    assert len(warm) == 3
