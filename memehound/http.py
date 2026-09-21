"""Shared async HTTP layer: one client, per-host rate limiting, retries."""
from __future__ import annotations

import asyncio
import math
import random
import sys
import time
from collections import deque

import httpx

from .eventbus import publish_api_failure, publish_api_response

# 2026-09-21 (audit record A): the daemon's shared pool died for nine days.
# asyncio.wait_for cancellations from the scan-stage / scan-cycle wrappers
# landed inside httpcore's lock checkpoint and left connection objects in
# NEW/ACTIVE with no owner; httpcore never evicts those, so at 100 phantoms
# every request waited the pool timeout and died as "request-error".
# Two layers close it:
#   SHIELD_REQUESTS — a caller's cancellation never reaches httpcore: the
#     request runs in its own task, the caller waits on a shield, and the
#     inner request finishes on its own bounded timeouts (no new phantom,
#     no leaked socket).
#   pool self-heal — belt for a leak class the shield does not cover: when
#     PoolTimeouts pile up across hosts, or pool accounting shows busy
#     connections nobody owns, the client is rebuilt and the old one is
#     closed in the background (bounded; a hung aclose is dropped to GC).
SHIELD_REQUESTS = True
POOL_REBUILD_STREAK = 4          # PoolTimeouts with no response between...
POOL_REBUILD_WINDOW_S = 60.0     # ...inside this window, on >= 2 hosts
POOL_REBUILD_MIN_GAP_S = 30.0    # never rebuild more often than this
POOL_CLOSE_TIMEOUT_S = 5.0       # a hung aclose() is abandoned to GC
POOL_MAX_CONNECTIONS_FALLBACK = 100
# cold attack E1 (2026-09-21): one hung host called at the Helius pacer
# rate owned all 100 pool slots; healthy hosts PoolTimeout'd behind it and
# the streak rule rebuilt the pool for a single dead host. No host may hold
# more than this many requests in flight; a caller past the cap waits at
# most HOST_QUEUE_TIMEOUT_S for a slot and then fails typed
# (host-saturated) WITHOUT touching the pool.
HOST_INFLIGHT_MAX = 24
HOST_QUEUE_TIMEOUT_S = 8.0
# cold attack E2: a single-try host's Retry-After is fed into its pacer so
# every caller waits it out; one bogus header (Cloudflare sends 3600+)
# parked Gecko for 27.8 h. Never hold a host longer than this.
RETRY_AFTER_CAP_S = 120.0


class HostSaturated(httpx.TransportError):
    """Typed outcome for a request that never got a per-host slot: the
    host already has HOST_INFLIGHT_MAX requests in flight."""


class TotalTimeout(httpx.TimeoutException):
    """cold attack E-1 (2026-09-21): typed outcome for a request that ran
    past TOTAL_S end to end (a host that keeps trickling body bytes under
    the per-read timeout). Retried like any other timeout."""


def _discard_result(task: "asyncio.Task") -> None:
    """A shielded request whose caller gave up: retrieve the outcome so
    asyncio never logs 'exception was never retrieved'. A returned
    Response is fully read (client.request), so its connection is
    already back in the pool."""
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass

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
# cold attack E-1 (2026-09-21): httpx's timeout is PER READ, not per
# request. A host that trickles one body byte every few seconds never
# trips it; with the shield the inner task then runs as long as the
# server drips, its per-host slot stays taken, and after HOST_INFLIGHT_MAX
# of them the host is dead to the process for good. No single request may
# run longer than this, whatever the server sends: past it the task that
# OWNS the request cancels it (the response stream closes normally, the
# connection is not a phantom) and the call fails typed `total_timeout`.
TOTAL_S = 3.0 * TIMEOUT.read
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


def _retry_delay(value, attempt: int) -> float:
    """The wait before the next attempt after a 429 on a retrying host:
    the Retry-After header in seconds, else this attempt's own backoff
    (2 ** attempt). Cold attack E4.1 (round 5): a header that is not a
    finite non-negative number (nan, inf, -7, an HTTP-date) is ABSENT —
    nan slipped past both `retry > cap` and `min(retry, cap)` and reached
    asyncio.sleep(nan): three back-to-back attempts with no backoff."""
    fallback = float(2 ** attempt)
    try:
        secs = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(secs) or secs < 0:
        return fallback
    return secs


class Http:
    def __init__(self):
        self._client: httpx.AsyncClient | None = None
        self._pacers: dict[str, _Pacer] = {}
        self.errors: dict[str, int] = {}
        self.rate_limits: dict[str, int] = {}
        self.shield = SHIELD_REQUESTS
        # health, read by diagnostics.write_discovery_health_snapshot and
        # judged by pulsecheck's trading-dead probe
        self.started_at = time.time()
        self.last_success_at: dict[str, float] = {}   # host -> wall clock
        self.rebuilds = 0
        self.last_rebuild_at: float | None = None
        self.last_rebuild_reason = ""
        self._last_rebuild_mono: float | None = None
        self._pool_timeouts: deque[tuple[float, str]] = deque(maxlen=64)
        self._inflight: set[asyncio.Task] = set()
        self._closers: set[asyncio.Task] = set()
        self._host_slots: dict[str, asyncio.Semaphore] = {}
        self._host_inflight: dict[str, int] = {}
        self.host_saturated: dict[str, int] = {}      # host -> typed fails
        self.total_timeouts: dict[str, int] = {}      # E-1: host -> typed fails
        self._retry_after_capped: set[str] = set()   # logged once per host

    async def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=TIMEOUT, headers=UA,
                                             follow_redirects=True)
        return self._client

    async def close(self):
        client, self._client = self._client, None
        for task in list(self._inflight):
            task.cancel()
        if self._inflight:
            await asyncio.gather(*self._inflight, return_exceptions=True)
        if client is not None:
            await client.aclose()
        if self._closers:
            await asyncio.gather(*self._closers, return_exceptions=True)

    # -- health ---------------------------------------------------------

    @property
    def inflight(self) -> int:
        """Requests still running after their caller gave up (shielded)."""
        return len(self._inflight)

    def host_inflight(self, host: str) -> int:
        """Requests currently holding a slot on this host."""
        return self._host_inflight.get(host, 0)

    def health(self) -> dict:
        """JSON-safe view for the health file. `last_success_at` means the
        newest 2xx WITH A JSON BODY received from that host (cold attack
        D1.2, 2026-09-21: a 429/403 storm used to stamp it and read as
        "market reachable"; cold attack D-3 (2026-09-21): so did a 200
        captive-portal/WAF HTML page, because the stamp preceded the
        parse). The pool-timeout streak still resets on ANY response."""
        hosts = dict(self.last_success_at)
        return {
            "started_at": self.started_at,
            "rebuilds": self.rebuilds,
            "last_rebuild_at": self.last_rebuild_at,
            "last_rebuild_reason": self.last_rebuild_reason,
            "last_success_at": max(hosts.values()) if hosts else None,
            "hosts": hosts,
            "inflight": self.inflight,
            "phantoms": self.phantom_count(),
            "total_timeouts": dict(self.total_timeouts),   # E-1
        }

    def phantom_count(self) -> int:
        """Connections httpcore holds in a busy (not idle, not closed)
        state that no pool request owns. httpcore 1.0.9 keeps a request
        attached to its connection until the response stream closes, so
        an unowned busy connection is dead weight that will never be
        evicted. Private attributes, guarded: any surprise reads as 0."""
        client = self._client
        if client is None:
            return 0
        try:
            pool = client._transport._pool
            owned = {id(r.connection) for r in pool._requests
                     if r.connection is not None}
            return sum(1 for c in pool._connections
                       if id(c) not in owned
                       and not c.is_idle() and not c.is_closed())
        except Exception:
            return 0

    def _pool_max(self) -> int:
        try:
            return int(self._client._transport._pool._max_connections)
        except Exception:
            return POOL_MAX_CONNECTIONS_FALLBACK

    # -- self-heal ------------------------------------------------------

    def _note_response(self, host: str, status: int) -> None:
        self._pool_timeouts.clear()          # "consecutive" = no response between
        # cold attack D-3 (2026-09-21): a 2xx alone no longer stamps
        # last_success_at; see _note_success (called once the body parsed)

    def _note_success(self, host: str) -> None:
        """cold attack D-3 (2026-09-21): the market-reachable stamp needs a
        2xx AND a JSON body. A 200 text/html sign-in page is a WAF/captive
        portal, not the market answering."""
        self.last_success_at[host] = time.time()

    def _note_pool_timeout(self, host: str) -> bool:
        """Cheap, specific detection; True when the client was rebuilt."""
        now = time.monotonic()
        self._pool_timeouts.append((now, host))
        recent = [(t, h) for t, h in self._pool_timeouts
                  if now - t <= POOL_REBUILD_WINDOW_S]
        hosts = {h for _, h in recent}
        streak = (len(recent) >= POOL_REBUILD_STREAK and len(hosts) >= 2)
        if streak and self._host_inflight:
            # E1: while ONE host owns most of the busy slots the pool is
            # not sick, that host is — its timeouts are not a streak
            top = max(self._host_inflight.values())
            if top >= max(1, self._pool_max() // 2):
                streak = False
        phantoms = self.phantom_count()
        stuck = phantoms >= max(1, self._pool_max() // 2)
        if stuck:
            # exact evidence (busy connections no request owns) always
            # acts: measured 2026-09-21, a hung-network storm refills a
            # fresh pool with unowned CONNECTING connections in seconds
            # — httpcore's own pool-timeout deadline landing on the same
            # checkpoint as the connection assignment, no outside
            # cancellation needed — and a rate limit here only prolonged
            # the outage. The heuristic streak rule below stays limited.
            self._rebuild(f"{phantoms} phantom connections")
            return True
        if not streak:
            return False
        if (self._last_rebuild_mono is not None
                and now - self._last_rebuild_mono < POOL_REBUILD_MIN_GAP_S):
            return False
        self._rebuild(f"{len(recent)} pool timeouts on {len(hosts)} hosts "
                      f"in {POOL_REBUILD_WINDOW_S:.0f}s")
        return True

    def _rebuild(self, reason: str) -> None:
        """Drop the client so the next call builds a fresh pool; close the
        old one in the background, bounded — a hung aclose() must never
        block the loop, so after the timeout the reference is simply
        dropped and GC finishes the job."""
        old, self._client = self._client, None
        self.rebuilds += 1
        self.last_rebuild_at = time.time()
        self._last_rebuild_mono = time.monotonic()
        self.last_rebuild_reason = reason
        self._pool_timeouts.clear()
        line = (f"http: rebuilt the shared client ({reason}); "
                f"rebuild #{self.rebuilds}")
        print(line, file=sys.stderr, flush=True)
        publish_api_failure("POOL", "http://pool/rebuild", None,
                            f"pool-rebuild:{reason}")
        if old is not None:
            task = asyncio.ensure_future(self._close_old(old))
            self._closers.add(task)
            task.add_done_callback(self._closers.discard)

    @staticmethod
    async def _close_old(old: httpx.AsyncClient) -> None:
        try:
            await asyncio.wait_for(old.aclose(), timeout=POOL_CLOSE_TIMEOUT_S)
        except Exception:
            pass                             # hung or broken: GC owns it now

    # -- the one place a request is sent ---------------------------------

    async def _bounded_request(self, client: httpx.AsyncClient, method: str,
                               url: str, **kw):
        """cold attack E-1 (2026-09-21): client.request under a TOTAL
        deadline. This runs INSIDE the shielded task, so the deadline
        fires even after the caller has gone; the task owns the request,
        so its own cancellation closes the response stream and returns
        the connection whole (the phantom detector stays as the belt).
        A caller's cancellation (Http.close) passes through untouched."""
        try:
            return await asyncio.wait_for(client.request(method, url, **kw),
                                          timeout=TOTAL_S)
        except asyncio.TimeoutError:
            host = httpx.URL(url).host or "?"
            self.total_timeouts[host] = self.total_timeouts.get(host, 0) + 1
            raise TotalTimeout(
                f"{host}: request still streaming after {TOTAL_S:.0f}s "
                f"(read timeout {TIMEOUT.read}s per chunk)") from None

    async def _send(self, method: str, url: str, **kw):
        """client.request with the caller's cancellation kept OUT of
        httpcore. The request runs in its own task; the caller waits on a
        shield. If the caller is cancelled (a stage or scan deadline) the
        inner request finishes on its own bounded timeouts, its result is
        discarded, and the connection returns to the pool whole."""
        host = httpx.URL(url).host or "?"
        slots = self._host_slots.get(host)
        if slots is None:
            slots = self._host_slots[host] = asyncio.Semaphore(
                HOST_INFLIGHT_MAX)
        try:
            await asyncio.wait_for(slots.acquire(),
                                   timeout=HOST_QUEUE_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.host_saturated[host] = self.host_saturated.get(host, 0) + 1
            raise HostSaturated(
                f"{host}: {HOST_INFLIGHT_MAX} requests already in flight "
                f"for {HOST_QUEUE_TIMEOUT_S:.0f}s")
        self._host_inflight[host] = self._host_inflight.get(host, 0) + 1

        def release(_task=None) -> None:
            self._host_inflight[host] = max(
                0, self._host_inflight.get(host, 0) - 1)
            slots.release()

        try:
            client = await self.client()
            if not self.shield:
                try:
                    return await self._bounded_request(client, method, url,
                                                       **kw)
                finally:
                    release()
            task = asyncio.ensure_future(       # E-1: total deadline inside
                self._bounded_request(client, method, url, **kw))
        except BaseException:
            release()
            raise
        task.add_done_callback(release)      # the slot lives with the request
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(_discard_result)
            raise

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
        not_found | client_error | bad_json | total_timeout | transport
        (`total_timeout`: cold attack E-1, the request ran past TOTAL_S
        while the host kept trickling bytes). Only `no_route`/`ok`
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
        host = httpx.URL(url).host or "?"
        for attempt in range(tries):
            try:
                async def send():
                    if pace:
                        await self._pacer(url).wait()
                    # the client is looked up per attempt: a rebuild between
                    # attempts must not leave this call on a closed client
                    return await self._send(method, url, **kw)

                r = (await schedule_attempt(send)
                     if schedule_attempt is not None else await send())
                self._note_response(host, r.status_code)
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
                            if ra > RETRY_AFTER_CAP_S:
                                if host not in self._retry_after_capped:
                                    self._retry_after_capped.add(host)
                                    print(f"http: {host} sent Retry-After "
                                          f"{ra:.0f}s; holding "
                                          f"{RETRY_AFTER_CAP_S:.0f}s (cap)",
                                          file=sys.stderr, flush=True)
                                publish_api_failure(
                                    method, url, 429,
                                    f"retry-after-capped:{ra:.0f}")
                                ra = RETRY_AFTER_CAP_S
                            self._pacer(url).hold(ra)
                        break
                    cap = FAST_FAIL_429.get(host, 20.0)
                    retry = _retry_delay(r.headers.get("retry-after"), attempt)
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
                self._note_success(host)     # D-3: after the parse, not before
                publish_api_response(method, url, r.status_code, payload)
                if outcome is not None:
                    outcome["kind"] = "ok"
                    outcome["status"] = r.status_code
                return payload
            except (httpx.HTTPError, ValueError) as e:
                publish_api_failure(method, url, None,
                                    "host-saturated"
                                    if isinstance(e, HostSaturated)
                                    else "total-timeout"
                                    if isinstance(e, TotalTimeout)
                                    else "request-error")
                if isinstance(e, TotalTimeout) and outcome is not None:
                    # E-1: no response arrived whole this attempt, so no
                    # classification was made; this one is the truth
                    outcome["kind"] = "total_timeout"
                    outcome["status"] = None
                if isinstance(e, httpx.PoolTimeout):
                    # no socket was ever opened: the pool itself refused
                    # a slot — the phantom signature when it repeats
                    self._note_pool_timeout(host)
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
