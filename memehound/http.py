"""Shared async HTTP layer: one client, per-host rate limiting, retries."""
from __future__ import annotations

import asyncio
import random
import time

import httpx

from .eventbus import publish_api_failure, publish_api_response

# polite requests-per-second per host; public APIs ban the greedy
HOST_RPS = {
    "api.dexscreener.com": 4.0,
    "api.geckoterminal.com": 0.45,     # 30/min hard cap
    "api.rugcheck.xyz": 1.0,
    "lite-api.jup.ag": 3.0,
    "api.jup.ag": 0.9,                 # free portal key: 1 rps / 60 rpm hard
                                       # (app raises to 1.8 when TWO keys
                                       # round-robin — 0.9 rps each)
    "data.solanatracker.io": 2.5,      # free tier: 3 rps hard; dashboard
                                       # meters 2.5k req/mo (docs' 10k stale)
    "bundles.jito.wtf": 1.0,           # tip_floor poll; sendBundle is 5 rps
    "api.mainnet-beta.solana.com": 3.0,
    "mainnet.helius-rpc.com": 35.0,    # Developer plan (50 RPS) since 07-07;
                                       # headroom left for WSS + failover keys
    "frontend-api.pump.fun": 1.0,
    "public-api.birdeye.so": 0.8,      # 1 rps hard cap on standard keys
}
DEFAULT_RPS = 2.0
TIMEOUT = httpx.Timeout(12.0, connect=8.0)
UA = {"User-Agent": "memehound/0.1 (research tool)"}

# hosts whose 429s don't recover quickly: fail fast instead of honoring
# 20-second retry-after headers (callers have their own fallbacks)
FAST_FAIL_429 = {
    "api.mainnet-beta.solana.com": 2.5,
    "lite-api.jup.ag": 1.0,
    "api.jup.ag": 1.0,
    "api.geckoterminal.com": 0.5,
}


class _Pacer:
    """Minimal token bucket: one request every 1/rps seconds per host."""

    def __init__(self, rps: float):
        self.interval = 1.0 / rps
        self.next_at = 0.0
        self.lock = asyncio.Lock()

    async def wait(self):
        async with self.lock:
            now = time.monotonic()
            delay = self.next_at - now
            self.next_at = max(now, self.next_at) + self.interval
        if delay > 0:
            await asyncio.sleep(delay)


class Http:
    def __init__(self):
        self._client: httpx.AsyncClient | None = None
        self._pacers: dict[str, _Pacer] = {}
        self.errors: dict[str, int] = {}

    async def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=TIMEOUT, headers=UA,
                                             follow_redirects=True)
        return self._client

    async def close(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _pacer(self, url: str) -> _Pacer:
        host = httpx.URL(url).host or "?"
        if host not in self._pacers:
            self._pacers[host] = _Pacer(HOST_RPS.get(host, DEFAULT_RPS))
        return self._pacers[host]

    async def _request(self, method: str, url: str, *, tries: int = 3, **kw):
        client = await self.client()
        host = httpx.URL(url).host or "?"
        for attempt in range(tries):
            await self._pacer(url).wait()
            try:
                r = await client.request(method, url, **kw)
                if r.status_code == 429:
                    publish_api_failure(method, url, r.status_code, "rate-limit")
                    cap = FAST_FAIL_429.get(host, 20.0)
                    retry = float(r.headers.get("retry-after") or 2 ** attempt)
                    if retry > cap and host in FAST_FAIL_429:
                        break  # not recovering in useful time; caller falls back
                    await asyncio.sleep(min(retry, cap) + random.random())
                    continue
                if r.status_code >= 500:
                    publish_api_failure(method, url, r.status_code, "server-error")
                    await asyncio.sleep(0.7 * 2 ** attempt)
                    continue
                if r.status_code == 404:
                    publish_api_failure(method, url, r.status_code, "not-found")
                    return None
                r.raise_for_status()
                try:
                    payload = r.json()
                except ValueError as e:
                    publish_api_failure(method, url, r.status_code,
                                        f"bad-json:{e}")
                    raise
                publish_api_response(method, url, r.status_code, payload)
                return payload
            except (httpx.HTTPError, ValueError):
                publish_api_failure(method, url, None, "request-error")
                await asyncio.sleep(0.7 * 2 ** attempt + random.random() * 0.3)
        self.errors[host] = self.errors.get(host, 0) + 1
        return None

    async def get_json(self, url: str, **kw):
        return await self._request("GET", url, **kw)

    async def post_json(self, url: str, payload, **kw):
        return await self._request("POST", url, json=payload, **kw)


HTTP = Http()  # module-level singleton; one connection pool for the app
