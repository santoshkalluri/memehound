"""The root-cause layer: `http._request` must tell a genuine no-route (Jupiter
answered HTTP 400 + errorCode) apart from a transport/server failure (5xx,
timeout, 429). Before 2026-08-09 every one of these collapsed to the same
`None`, so a transient 503 on a sell quote was booked as a dead coin at $0
(LARP, 2026-08-06). These tests pin the `outcome` side-channel that fixes it.

Uses httpx.MockTransport — no network, no live data touched.
"""
import asyncio

import httpx
import pytest

from memehound.http import Http
from memehound import sources

Q = ("https://api.jup.ag/swap/v1/quote?inputMint=X&outputMint="
     "So11111111111111111111111111111111111111112&amount=1&slippageBps=250")


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        coro)


def _http(handler, **client_kw):
    h = Http()
    h._client = httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                  **client_kw)
    return h


def _get(h, url=Q):
    oc: dict = {}
    res = run(h.get_json(url, outcome=oc))
    return res, oc


def test_genuine_no_route_400_is_typed_no_route():
    def handler(req):
        return httpx.Response(
            400, json={"error": "The token X is not tradable",
                       "errorCode": "TOKEN_NOT_TRADABLE"})
    res, oc = _get(_http(handler))
    assert res is None
    assert oc["kind"] == "no_route"          # the discriminating fact survives
    assert oc["status"] == 400
    assert oc["error_code"] == "TOKEN_NOT_TRADABLE"


@pytest.mark.parametrize("error_code", [
    "TOKEN_NOT_TRADABLE",
    "NO_ROUTES_FOUND",
    "COULD_NOT_FIND_ANY_ROUTE",
])
def test_only_documented_quote_route_errors_are_typed_no_route(error_code):
    def handler(req):
        return httpx.Response(400, json={"errorCode": error_code})

    _res, oc = _get(_http(handler))
    assert oc["kind"] == "no_route"


@pytest.mark.parametrize("body", [
    {
        "error": "Input and output mints are not allowed to be equal",
        "errorCode": "CIRCULAR_ARBITRAGE_IS_DISABLED",
    },
    {"error": "Legacy route error", "errorCode": "ROUTE_NOT_FOUND"},
    {"error": "The token is not tradable"},
    {"error": "No route parameter was supplied", "errorCode": "BAD_REQUEST"},
])
def test_non_authoritative_4xx_never_proves_a_dead_token(body):
    def handler(req):
        return httpx.Response(400, json=body)

    _res, oc = _get(_http(handler))
    assert oc["kind"] == "client_error"


def test_renamed_route_code_defers_even_when_message_looks_familiar():
    """A renamed code is new evidence, not permission to book a total loss."""
    def handler(req):
        return httpx.Response(
            400, json={"error": "Could not find any route", "errorCode": "X9"})
    _res, oc = _get(_http(handler))
    assert oc["kind"] == "client_error"


def test_server_error_never_looks_like_no_route():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(503, text="upstream")
    res, oc = _get(_http(handler))
    assert res is None
    assert oc["kind"] == "server_error"      # NOT no_route -> caller defers
    assert oc["status"] == 503
    assert calls["n"] >= 2                    # 5xx is retried, unlike a 4xx


def test_rate_limited_is_typed_rate_limited():
    def handler(req):
        return httpx.Response(429, headers={"retry-after": "0"})
    _res, oc = _get(_http(handler))
    assert oc["kind"] == "rate_limited"
    assert oc["status"] == 429


def test_timeout_is_typed_transport_not_no_route():
    def handler(req):
        raise httpx.ConnectTimeout("boom", request=req)
    _res, oc = _get(_http(handler))
    assert oc["kind"] == "transport"         # unknown failure, must defer


def test_success_is_typed_ok():
    def handler(req):
        return httpx.Response(200, json={"outAmount": "123"})
    res, oc = _get(_http(handler))
    assert res == {"outAmount": "123"}
    assert oc["kind"] == "ok"
    assert oc["status"] == 200


def test_other_4xx_is_client_error_not_no_route():
    """A malformed request (bad param) is our fault, not a dead coin — must
    NOT be dead-eligible."""
    def handler(req):
        return httpx.Response(400, json={"error": "amount must be positive",
                                         "errorCode": "BAD_REQUEST"})
    _res, oc = _get(_http(handler))
    assert oc["kind"] == "client_error"      # defers, never books $0


def test_4xx_does_not_burn_the_retry_budget_for_instrumented_callers():
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(400, json={"errorCode": "TOKEN_NOT_TRADABLE"})
    _get(_http(handler))
    assert calls["n"] == 1                    # a 4xx will not recover on retry


def test_uninstrumented_caller_is_unchanged_no_outcome():
    """The 16 non-Jupiter call sites pass no `outcome`: behavior identical,
    a 4xx still raises->retries->None the old way (never returns early)."""
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        return httpx.Response(400, json={"errorCode": "TOKEN_NOT_TRADABLE"})
    h = _http(handler)
    res = run(h.get_json(Q))                  # no outcome kwarg
    assert res is None
    assert calls["n"] == 3                    # unchanged: retried, not short-cut


@pytest.mark.parametrize("payload", [
    {},
    {"outAmount": "0"},
    {"outAmount": "-1"},
    {"outAmount": "not-a-number"},
    {"outAmount": True},
    {"outAmount": 0},
    {"outAmount": "²"},
    {"outAmount": "9" * 5000},
    [],
])
def test_jup_quote_rejects_malformed_200_payloads(payload, monkeypatch):
    async def fake_get(path, **kw):
        if kw.get("outcome") is not None:
            kw["outcome"].update(kind="ok", status=200)
        return payload

    monkeypatch.setattr(sources, "_jup_get", fake_get)
    monkeypatch.setattr(sources.jupiter_meter, "record", lambda *a, **kw: None)
    outcome = {}

    result = run(sources.jup_quote("TOKEN", "SOL", 1, outcome=outcome))

    assert result is None
    assert outcome["kind"] == "bad_payload"


@pytest.mark.parametrize("out_amount", ["1", "001", 1])
def test_jup_quote_accepts_positive_integer_out_amount(out_amount, monkeypatch):
    payload = {"outAmount": out_amount, "routePlan": []}

    async def fake_get(path, **kw):
        if kw.get("outcome") is not None:
            kw["outcome"].update(kind="ok", status=200)
        return payload

    monkeypatch.setattr(sources, "_jup_get", fake_get)
    monkeypatch.setattr(sources.jupiter_meter, "record", lambda *a, **kw: None)
    outcome = {}

    result = run(sources.jup_quote("TOKEN", "SOL", 1, outcome=outcome))

    assert result is payload
    assert outcome["kind"] == "ok"
