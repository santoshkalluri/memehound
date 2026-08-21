import asyncio


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_latency_sensitive_hosts_fast_fail_429_by_default():
    from memehound.http import FAST_FAIL_429

    assert FAST_FAIL_429["lite-api.jup.ag"] <= 2.0
    assert FAST_FAIL_429["api.geckoterminal.com"] <= 2.0


def test_http_fast_fail_429_stops_after_short_retry(monkeypatch):
    from memehound import http as H

    calls = []
    sleeps = []
    rate_limits = []

    class Response:
        status_code = 429
        headers = {"retry-after": "10"}

    class Client:
        async def request(self, method, url, **_kw):
            calls.append((method, url))
            return Response()

    async def client():
        return Client()

    async def sleep(delay):
        sleeps.append(delay)

    h = H.Http()
    monkeypatch.setattr(h, "client", client)
    monkeypatch.setattr(H.asyncio, "sleep", sleep)
    monkeypatch.setattr(H.random, "random", lambda: 0.0)
    monkeypatch.setitem(H.FAST_FAIL_429, "api.geckoterminal.com", 0.5)

    got = run(h.get_json(
        "https://api.geckoterminal.com/api/v2/networks/solana",
        on_rate_limit=lambda: rate_limits.append("hit")))

    assert got is None
    assert len(calls) == 1
    assert sleeps == []
    assert rate_limits == ["hit"]
