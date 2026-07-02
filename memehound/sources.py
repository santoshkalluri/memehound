"""External data sources: DexScreener, GeckoTerminal, RugCheck, Jupiter, Pump.fun.

Every function degrades to None/empty on failure — the app never dies because
one feed is down. Pump.fun in particular hides behind Cloudflare and is treated
as a bonus source.
"""
from __future__ import annotations

import time
from datetime import datetime

from .http import HTTP
from .models import SOL_MINT

DEX = "https://api.dexscreener.com"
GECKO = "https://api.geckoterminal.com/api/v2"
RUG = "https://api.rugcheck.xyz/v1"
JUP = "https://lite-api.jup.ag"
PUMP = "https://frontend-api.pump.fun"

_sol_price_cache: tuple[float, float] = (0.0, 0.0)  # (price, fetched_at)


def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- DexScreener

async def dex_profile_mints() -> list[str]:
    """Latest paid token profiles — teams spending on visibility."""
    rows = await HTTP.get_json(f"{DEX}/token-profiles/latest/v1") or []
    return [r["tokenAddress"] for r in rows
            if isinstance(r, dict) and r.get("chainId") == "solana"
            and r.get("tokenAddress")]


async def dex_boosted_mints() -> dict[str, int]:
    """Actively boosted tokens -> boost units bought."""
    rows = await HTTP.get_json(f"{DEX}/token-boosts/latest/v1") or []
    return {r["tokenAddress"]: int(_f(r.get("totalAmount"), 0)) for r in rows
            if isinstance(r, dict) and r.get("chainId") == "solana"
            and r.get("tokenAddress")}


def _best_pair(pairs: list[dict]) -> dict | None:
    sol_pairs = [p for p in pairs if p.get("chainId") == "solana"]
    if not sol_pairs:
        return None
    return max(sol_pairs, key=lambda p: _f((p.get("liquidity") or {}).get("usd")))


def pair_to_fields(p: dict) -> dict:
    """Map a DexScreener pair object onto Token kwargs."""
    info = p.get("info") or {}
    txns = p.get("txns") or {}
    vol = p.get("volume") or {}
    chg = p.get("priceChange") or {}
    return {
        "symbol": (p.get("baseToken") or {}).get("symbol") or "?",
        "name": (p.get("baseToken") or {}).get("name") or "",
        "price_usd": _f(p.get("priceUsd")),
        "liquidity_usd": _f((p.get("liquidity") or {}).get("usd")),
        "fdv": _f(p.get("fdv")),
        "vol_m5": _f(vol.get("m5")), "vol_h1": _f(vol.get("h1")),
        "vol_h24": _f(vol.get("h24")),
        "buys_m5": int(_f((txns.get("m5") or {}).get("buys"))),
        "sells_m5": int(_f((txns.get("m5") or {}).get("sells"))),
        "buys_h1": int(_f((txns.get("h1") or {}).get("buys"))),
        "sells_h1": int(_f((txns.get("h1") or {}).get("sells"))),
        "chg_m5": _f(chg.get("m5")), "chg_h1": _f(chg.get("h1")),
        "chg_h24": _f(chg.get("h24")),
        "pair_created_ms": int(_f(p.get("pairCreatedAt"))),
        "pair_address": p.get("pairAddress") or "",
        "dex": p.get("dexId") or "",
        "socials": len(info.get("socials") or []),
        "websites": len(info.get("websites") or []),
        "boosts": int(_f((p.get("boosts") or {}).get("active"))),
    }


async def dex_token_pairs(mints: list[str]) -> dict[str, dict]:
    """mint -> best (deepest) pair fields, batched 20 mints per request."""
    out: dict[str, dict] = {}
    for i in range(0, len(mints), 20):
        batch = mints[i:i + 20]
        res = await HTTP.get_json(f"{DEX}/latest/dex/tokens/{','.join(batch)}")
        for p in (res or {}).get("pairs") or []:
            mint = (p.get("baseToken") or {}).get("address")
            if not mint:
                continue
            cur = out.get(mint)
            liq = _f((p.get("liquidity") or {}).get("usd"))
            if p.get("chainId") == "solana" and (cur is None or liq > cur["liquidity_usd"]):
                out[mint] = pair_to_fields(p)
    return out


# -------------------------------------------------------------- GeckoTerminal

def _iso_ms(s) -> int:
    try:
        return int(datetime.fromisoformat(str(s).replace("Z", "+00:00"))
                   .timestamp() * 1000)
    except (ValueError, TypeError):
        return 0


async def gecko_pools(kind: str = "new_pools") -> dict[str, dict]:
    """kind: new_pools | trending_pools. Returns mint -> partial Token fields."""
    res = await HTTP.get_json(f"{GECKO}/networks/solana/{kind}?page=1")
    out: dict[str, dict] = {}
    for row in (res or {}).get("data") or []:
        a = row.get("attributes") or {}
        rel = row.get("relationships") or {}
        base = ((rel.get("base_token") or {}).get("data") or {}).get("id") or ""
        mint = base.removeprefix("solana_")
        if not mint or mint == SOL_MINT:
            continue
        tx = a.get("transactions") or {}
        vol = a.get("volume_usd") or {}
        chg = a.get("price_change_percentage") or {}
        name = (a.get("name") or "?").split(" / ")[0].strip()
        out[mint] = {
            "symbol": name, "name": name,
            "price_usd": _f(a.get("base_token_price_usd")),
            "liquidity_usd": _f(a.get("reserve_in_usd")),
            "fdv": _f(a.get("fdv_usd")),
            "vol_m5": _f(vol.get("m5")), "vol_h1": _f(vol.get("h1")),
            "vol_h24": _f(vol.get("h24")),
            "buys_m5": int(_f((tx.get("m5") or {}).get("buys"))),
            "sells_m5": int(_f((tx.get("m5") or {}).get("sells"))),
            "buys_h1": int(_f((tx.get("h1") or {}).get("buys"))),
            "sells_h1": int(_f((tx.get("h1") or {}).get("sells"))),
            "chg_m5": _f(chg.get("m5")), "chg_h1": _f(chg.get("h1")),
            "chg_h24": _f(chg.get("h24")),
            "pair_created_ms": _iso_ms(a.get("pool_created_at")),
            "pair_address": (a.get("address") or ""),
            "dex": "gecko",
        }
    return out


async def gecko_trades(pool: str) -> list[dict]:
    """Last ~300 trades for a pool: wallet, side, USD size, SOL-in leg, ts.
    One call feeds the whole tape-forensics fingerprint — no RPC needed."""
    res = await HTTP.get_json(f"{GECKO}/networks/solana/pools/{pool}/trades")
    out = []
    for row in (res or {}).get("data") or []:
        a = row.get("attributes") or {}
        out.append({"wallet": a.get("tx_from_address") or "",
                    "side": a.get("kind") or "",
                    "usd": _f(a.get("volume_in_usd")),
                    "amt": _f(a.get("from_token_amount")),
                    "ts": _iso_ms(a.get("block_timestamp")) / 1000.0})
    return out


# -------------------------------------------------------------------- Birdeye

BIRDEYE = "https://public-api.birdeye.so"
BIRDEYE_KEY = ""     # set from config at app startup; empty = channel disabled


def _bd_headers() -> dict:
    return {"X-API-KEY": BIRDEYE_KEY, "x-chain": "solana"}


def filter_gainers(items: list[dict]) -> list[str]:
    """Wallets with POSITIVE REALIZED PnL only. Birdeye's headline "pnl" is
    mostly unrealized mark-to-market — a bag-holder of an illiquid token can
    show +$300M while being down cash. Realized is the only claim our chain
    grader can confirm, so it's the only one worth nominating."""
    out = []
    for it in items:
        if not isinstance(it, dict) or not it.get("address"):
            continue
        if _f(it.get("realized_pnl")) <= 0:
            continue
        trades = int(_f(it.get("trade_count")))
        if not 5 <= trades <= 5000:        # too few = luck, too many = MEV bot
            continue
        out.append(it["address"])
    return out


async def birdeye_gainers(limit: int = 10) -> list[str]:
    """Chain-wide weekly top gainers — birdeye's nomination, our verification."""
    if not BIRDEYE_KEY:
        return []
    res = await HTTP.get_json(
        f"{BIRDEYE}/trader/gainers-losers?type=1W&sort_by=PnL&sort_type=desc"
        f"&offset=0&limit={limit}", headers=_bd_headers(), tries=1)
    return filter_gainers(((res or {}).get("data") or {}).get("items") or [])


async def birdeye_top_traders(mint: str, limit: int = 10) -> list[str]:
    """Top traders on one token by volume over 24h."""
    if not BIRDEYE_KEY:
        return []
    res = await HTTP.get_json(
        f"{BIRDEYE}/defi/v2/tokens/top_traders?address={mint}&time_frame=24h"
        f"&sort_type=desc&sort_by=volume&offset=0&limit={limit}",
        headers=_bd_headers(), tries=1)
    items = ((res or {}).get("data") or {}).get("items") or []
    return [it["owner"] for it in items
            if isinstance(it, dict) and it.get("owner")]


# ------------------------------------------------------------------- Pump.fun

async def pump_recent() -> list[str]:
    """Fresh pump.fun launches. Cloudflare often blocks datacenter IPs; bonus only."""
    res = await HTTP.get_json(
        f"{PUMP}/coins?limit=30&sort=created_timestamp&order=DESC", tries=1)
    if not isinstance(res, list):
        return []
    return [c.get("mint") for c in res if isinstance(c, dict) and c.get("mint")]


# ------------------------------------------------------------------- RugCheck

async def rug_summary(mint: str) -> dict | None:
    res = await HTTP.get_json(f"{RUG}/tokens/{mint}/report/summary")
    if not isinstance(res, dict):
        return None
    score = res.get("score_normalised")
    if score is None:
        score = min(100.0, _f(res.get("score")) / 100.0)
    risks = [r.get("name") for r in res.get("risks") or [] if r.get("name")]
    return {"score": _f(score), "risks": risks}


# -------------------------------------------------------------------- Jupiter

async def jup_prices(mints: list[str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for i in range(0, len(mints), 50):
        batch = mints[i:i + 50]
        res = await HTTP.get_json(f"{JUP}/price/v3?ids={','.join(batch)}")
        for mint, row in (res or {}).items():
            if isinstance(row, dict):
                out[mint] = _f(row.get("usdPrice"))
    return out


async def sol_price() -> float:
    global _sol_price_cache
    price, at = _sol_price_cache
    if time.time() - at < 60 and price:
        return price
    p = (await jup_prices([SOL_MINT])).get(SOL_MINT, 0.0)
    if p:
        _sol_price_cache = (p, time.time())
    return p or price


async def jup_quote(in_mint: str, out_mint: str, amount_raw: int,
                    slippage_bps: int = 250) -> dict | None:
    return await HTTP.get_json(
        f"{JUP}/swap/v1/quote?inputMint={in_mint}&outputMint={out_mint}"
        f"&amount={amount_raw}&slippageBps={slippage_bps}")


async def roundtrip_pct(mint: str, probe_sol: float = 0.05) -> float | None:
    """Honeypot probe using quotes only (nothing is traded, nothing is signed).

    Returns % of SOL retained after a hypothetical instant buy+sell.
    None = token not routable yet (unknown), 0 = you could buy but NOT sell.
    """
    lamports = int(probe_sol * 1e9)
    buy = await jup_quote(SOL_MINT, mint, lamports)
    out_amount = int(_f((buy or {}).get("outAmount")))
    if not out_amount:
        return None
    sell = await jup_quote(mint, SOL_MINT, out_amount)
    back = int(_f((sell or {}).get("outAmount")))
    if not back:
        return 0.0
    return 100.0 * back / lamports
