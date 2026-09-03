"""A GeckoTerminal 429 must cost exactly ONE physical attempt.

Measured 2026-09-03 (last 6h, events stage='api'): 3,868 physical Gecko
attempts, 2,209 of them 429s; 824 physical attempts were in-call retries
fired 2.2s after a 429 on the same url (the pacer interval) and 695 of
those were 429 again. The host tolerates ~5 attempts per trailing minute,
so every retry lands in the minute that is already over budget.

Uses httpx.MockTransport — no network, no live data touched.
"""
import asyncio
import time

import httpx

from memehound import http as H
from memehound import sources

GECKO = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools?page=1"
JUP = "https://lite-api.jup.ag/price/v2?ids=X"
DEX = "https://api.dexscreener.com/latest/dex/tokens/X"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        coro)


def _http(handler):
    h = H.Http()
    h._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return h


def _counting(status, headers=None):
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(status, headers=headers or {}, json={})
    return handler, calls


def _no_sleep(monkeypatch):
    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)
    monkeypatch.setattr(H.asyncio, "sleep", sleep)
    monkeypatch.setattr(H.random, "random", lambda: 0.0)
    return sleeps


def test_gecko_is_a_single_try_host():
    assert "api.geckoterminal.com" in H.RATE_LIMIT_SINGLE_TRY_HOSTS


def test_gecko_429_costs_exactly_one_request_and_is_typed(monkeypatch):
    sleeps = _no_sleep(monkeypatch)
    # Retry-After 0 is the value that makes today's fast-fail path retry
    handler, calls = _counting(429, {"retry-after": "0"})
    h = _http(handler)
    hits = []
    oc: dict = {}
    res = run(h.get_json(GECKO, outcome=oc,
                         on_rate_limit=lambda: hits.append(1)))
    assert res is None
    assert calls["n"] == 1                    # ONE physical attempt
    assert oc["kind"] == "rate_limited"
    assert oc["status"] == 429
    assert hits == [1]                        # host hold still armed once
    assert h.rate_limits["api.geckoterminal.com"] == 1
    assert sleeps == [] or all(s <= 0 for s in sleeps)  # no in-call sleep


def test_gecko_429_without_outcome_is_still_one_request(monkeypatch):
    _no_sleep(monkeypatch)
    handler, calls = _counting(429, {"retry-after": "0"})
    assert run(_http(handler).get_json(GECKO)) is None
    assert calls["n"] == 1


def test_gecko_429_with_absent_header_is_one_request_and_pacer_untouched(
        monkeypatch):
    _no_sleep(monkeypatch)
    handler, calls = _counting(429)
    h = _http(handler)
    before = time.monotonic()
    run(h.get_json(GECKO))
    assert calls["n"] == 1
    # only the ordinary 1/rps spacing, no Retry-After hold
    assert h._pacer(GECKO).next_at <= before + 1.0 / H.HOST_RPS[
        "api.geckoterminal.com"] + 0.5


def test_gecko_429_with_date_header_is_one_request_not_a_crash(monkeypatch):
    _no_sleep(monkeypatch)
    handler, calls = _counting(
        429, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})
    oc: dict = {}
    run(_http(handler).get_json(GECKO, outcome=oc))
    assert calls["n"] == 1
    assert oc["kind"] == "rate_limited"


def test_gecko_retry_after_7_holds_the_host_pacer_for_at_least_7s(
        monkeypatch):
    _no_sleep(monkeypatch)
    handler, calls = _counting(429, {"retry-after": "7"})
    h = _http(handler)
    t0 = time.monotonic()
    run(h.get_json(GECKO))
    assert calls["n"] == 1
    pacer = h._pacer(GECKO)
    assert pacer.next_at >= t0 + 7.0       # every Gecko caller waits it out

    # the next call through the pacer actually sleeps >= ~7s
    sleeps = []

    async def sleep(delay):
        sleeps.append(delay)
    monkeypatch.setattr(H.asyncio, "sleep", sleep)
    run(pacer.wait())
    assert sleeps and sleeps[0] >= 6.9


def test_gecko_retry_after_7_keeps_backoff_active_for_at_least_7s(
        monkeypatch):
    _no_sleep(monkeypatch)
    monkeypatch.setattr(sources, "_gecko_backoff_until", 0.0)
    handler, _calls = _counting(429, {"retry-after": "7"})
    run(_http(handler).get_json(
        GECKO, on_rate_limit=sources._gecko_note_rate_limit))
    now = time.monotonic()
    assert sources.gecko_backoff_active(now)
    assert sources.gecko_backoff_active(now + 7.0)
    # the 60s hold is the backstop; a small header never shortens it
    assert sources.gecko_backoff_active(now + 59.0)


def test_gecko_5xx_keeps_todays_retries(monkeypatch):
    _no_sleep(monkeypatch)
    handler, calls = _counting(503)
    oc: dict = {}
    run(_http(handler).get_json(GECKO, outcome=oc))
    assert calls["n"] == 3
    assert oc["kind"] == "server_error"


def test_gecko_transport_error_keeps_todays_retries(monkeypatch):
    _no_sleep(monkeypatch)
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        raise httpx.ConnectTimeout("boom", request=req)
    oc: dict = {}
    run(_http(handler).get_json(GECKO, outcome=oc))
    assert calls["n"] == 3
    assert oc["kind"] == "transport"


def test_non_gecko_429_still_retries_as_today(monkeypatch):
    sleeps = _no_sleep(monkeypatch)
    # plain host (no fast-fail entry): 3 attempts, 1s then 2s backoff
    handler, calls = _counting(429, {"retry-after": "0"})
    run(_http(handler).get_json(DEX))
    assert calls["n"] == 3
    assert len([s for s in sleeps if s >= 0]) >= 2

    # fast-fail host with a tiny Retry-After: today also retries
    handler, calls = _counting(429, {"retry-after": "0"})
    run(_http(handler).get_json(JUP))
    assert calls["n"] == 3

    # fast-fail host with a long Retry-After: today breaks after one
    handler, calls = _counting(429, {"retry-after": "10"})
    run(_http(handler).get_json(JUP))
    assert calls["n"] == 1


def test_non_gecko_retry_after_does_not_touch_the_pacer(monkeypatch):
    _no_sleep(monkeypatch)
    handler, _calls = _counting(429, {"retry-after": "30"})
    h = _http(handler)
    t0 = time.monotonic()
    run(h.get_json(DEX))
    assert h._pacer(DEX).next_at < t0 + 5.0
