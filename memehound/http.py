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
    "api.mainnet-beta.solana.com": 3.0,
    "mainnet.helius-rpc.com": 35.0,    # Developer plan (50 RPS) since 07-07;
                                       # headroom left for WSS + failover keys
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
    "api.geckoterminal.com": 0.5,       # unreachable while Gecko is in
                                       # RATE_LIMIT_SINGLE_TRY_HOSTS; kept
                                       # as the fallback policy
}

# hosts whose 429 means "this process is over its trailing-minute budget".
# A retry inside the same logical call is one more physical attempt in the
# minute that is already over budget, so it mostly 429s again and makes the
# next minute worse. Measured 2026-09-03 (6h, events stage='api'): Gecko
# tolerates ~5 attempts/min; 824 of 3,868 physical attempts were in-call
# retries fired 2.2s (the pacer interval) after a 429 on the same url, 695
# of them 429 again, 128 recovered. Fast-fail above only breaks when
# Retry-After > cap; Gecko's header is <= 0.5s, so the sleep+retry branch
# ran. For these hosts one 429 ends the logical call at once: no sleep, no
# second attempt, typed `rate_limited` outcome. A numeric Retry-After is fed
# into the host pacer so EVERY caller waits it out; the 60s host hold armed
# through `on_rate_limit` (sources._gecko_note_rate_limit) is the backstop
# when the header is absent or unparsable. 5xx/transport keep their retries.
RATE_LIMIT_SINGLE_TRY_HOSTS = {"api.geckoterminal.com"}

# Jupiter (and most DEX aggregators) answer a genuine "this token cannot be
# swapped" with HTTP 400 + one of these errorCodes. That is a DEFINITIVE
# no-route answer, categorically different from a 5xx/timeout/429 where the
# server never decided. Booking the two the same is how a transient failure was
# written off at $0 (LARP, 2026-08-06). Keep this allowlist exact: a new or
# renamed code must degrade to "defer", never to "book a total loss".
NO_ROUTE_ERROR_CODES = {
    "TOKEN_NOT_TRADABLE",
    "COULD_NOT_FIND_ANY_ROUTE",
    "NO_ROUTES_FOUND",
    # Jupiter cannot derive a minimum-out for the sale: the route returns
    # nothing to threshold. Measured 2026-09-03 (events stage='api', 72h):
    # 12 mints answered it on 917 quote attempts and NOT ONE of the 12
    # ever returned an ok quote afterwards (5 had quoted ok earlier in the
    # window and then died into this code). Untyped it was the immortal
    # class — three live positions pending on it at 612 / 369 / 23
    # attempts. The exit ladder still steps down four rungs and checks the
    # SOL->USDC control before any $0 booking.
    "CANNOT_COMPUTE_OTHER_AMOUNT_THRESHOLD",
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

    def hold(self, seconds: float) -> None:
        """Push the next slot out to at least `seconds` from now (server
        Retry-After): every caller on this host waits, not just the one
        that saw the 429. Never pulls an already later slot earlier."""
        self.next_at = max(self.next_at, time.monotonic() + seconds)


def _retry_after_seconds(value) -> float | None:
    """Retry-After as seconds, or None when absent / an HTTP-date / junk."""
    try:
        secs = float(value)
    except (TypeError, ValueError):
        return None
    return secs if secs >= 0 else None


class Http:
    def __init__(self):
        self._client: httpx.AsyncClient | None = None
        self._pacers: dict[str, _Pacer] = {}
        self.errors: dict[str, int] = {}
        self.rate_limits: dict[str, int] = {}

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

    async def _request(self, method: str, url: str, *, tries: int = 3,
                       pace: bool = True, on_rate_limit=None,
                       outcome: dict | None = None, schedule_attempt=None,
                       **kw):
        """`outcome`, when supplied, is a side-channel the caller reads to learn
        WHY the request produced nothing — the information this layer otherwise
        destroys by collapsing every failure to `None`. It is NEVER the return
        value (that stays `dict | None`), so the 16 `get_json`/`post_json` call
        sites are untouched; only the caller that passes `outcome` sees it.

        `outcome["kind"]` ∈ ok | no_route | server_error | rate_limited |
        not_found | client_error | bad_json | transport. Only `no_route`/`ok`
        mean "the server actually answered"; everything else means "we never
        got a decision" and callers must defer, not book a result.

        `schedule_attempt`, when supplied, runs every physical HTTP attempt
        through the caller's scheduler. Retries therefore re-enter its pacing
        and priority queue instead of bursting inside one logical request."""
        if outcome is not None:
            # default until proven otherwise: a failure we could not classify
            outcome["kind"] = "transport"
            outcome["status"] = None
            outcome["error_code"] = None
        client = await self.client()
        host = httpx.URL(url).host or "?"
        for attempt in range(tries):
            try:
                async def send():
                    if pace:
                        await self._pacer(url).wait()
                    return await client.request(method, url, **kw)

                r = (await schedule_attempt(send)
                     if schedule_attempt is not None else await send())
                if r.status_code == 429:
                    self.rate_limits[host] = self.rate_limits.get(host, 0) + 1
                    if on_rate_limit is not None:
                        on_rate_limit()
                    publish_api_failure(method, url, r.status_code, "rate-limit")
                    if outcome is not None:
                        outcome["kind"] = "rate_limited"
                        outcome["status"] = 429
                    if host in RATE_LIMIT_SINGLE_TRY_HOSTS:
                        # one physical attempt per logical call; the host
                        # hold (on_rate_limit) and the pacer carry the wait
                        ra = _retry_after_seconds(r.headers.get("retry-after"))
                        if ra is not None:
                            self._pacer(url).hold(ra)
                        break
                    cap = FAST_FAIL_429.get(host, 20.0)
                    retry = float(r.headers.get("retry-after") or 2 ** attempt)
                    if retry > cap and host in FAST_FAIL_429:
                        break  # not recovering in useful time; caller falls back
                    await asyncio.sleep(min(retry, cap) + random.random())
                    continue
                if r.status_code >= 500:
                    publish_api_failure(method, url, r.status_code, "server-error")
                    if outcome is not None:
                        outcome["kind"] = "server_error"
                        outcome["status"] = r.status_code
                    await asyncio.sleep(0.7 * 2 ** attempt)
                    continue
                if r.status_code == 404:
                    publish_api_failure(method, url, r.status_code, "not-found")
                    if outcome is not None:
                        outcome["kind"] = "not_found"
                        outcome["status"] = 404
                    return None
                if outcome is not None and 400 <= r.status_code < 500:
                    # A 4xx is the SERVER deciding. Parse its body so a genuine
                    # no-route ("token not tradable") is told apart from a
                    # generic client error — the whole point of the fix.
                    ec, kind = self._classify_client_error(r)
                    outcome["kind"] = kind
                    outcome["status"] = r.status_code
                    outcome["error_code"] = ec
                    publish_api_failure(method, url, r.status_code,
                                        f"client-error:{ec or kind}")
                    # instrumented callers: 4xx never recovers on retry — return
                    # immediately with the classification instead of burning the
                    # retry budget on raise_for_status → except → retry.
                    return None
                r.raise_for_status()
                try:
                    payload = r.json()
                except ValueError as e:
                    publish_api_failure(method, url, r.status_code,
                                        f"bad-json:{e}")
                    if outcome is not None:
                        outcome["kind"] = "bad_json"
                        outcome["status"] = r.status_code
                    raise
                publish_api_response(method, url, r.status_code, payload)
                if outcome is not None:
                    outcome["kind"] = "ok"
                    outcome["status"] = r.status_code
                return payload
            except (httpx.HTTPError, ValueError):
                publish_api_failure(method, url, None, "request-error")
                # do NOT clobber a classification already made this attempt
                # (e.g. bad_json above): only a genuinely unclassified failure
                # stays "transport".
                await asyncio.sleep(0.7 * 2 ** attempt + random.random() * 0.3)
        self.errors[host] = self.errors.get(host, 0) + 1
        return None

    @staticmethod
    def _classify_client_error(r) -> tuple[str | None, str]:
        """(errorCode, kind) for a 4xx. `no_route` only when the server's own
        error names an untradable token / missing route; every other 4xx is a
        `client_error` the caller must treat as 'unknown', never as 'dead'."""
        body = None
        try:
            body = r.json()
        except ValueError:
            body = None
        ec = None
        if isinstance(body, dict):
            ec = body.get("errorCode") or body.get("error_code")
        if ec in NO_ROUTE_ERROR_CODES:
            return ec, "no_route"
        return ec, "client_error"

    async def get_json(self, url: str, **kw):
        return await self._request("GET", url, **kw)

    async def post_json(self, url: str, payload, **kw):
        return await self._request("POST", url, json=payload, **kw)


HTTP = Http()  # module-level singleton; one connection pool for the app
