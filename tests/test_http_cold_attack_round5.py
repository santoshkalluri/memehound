"""Cold attack round 4 → build round 5 (2026-09-21, record L, E4.1(1)):

`Retry-After: nan` on a FAST_FAIL host: float('nan') passed both
`retry > cap` and `min(retry, cap)` and reached asyncio.sleep(nan), which
returns at the next loop timer — three back-to-back attempts with no
backoff (e2_2 in round 2 saw the same value hang a bare loop for 45 s).
A non-finite (or negative) header is treated as absent: the attempt's
own exponential backoff applies, and the fast-fail rule judges it.

Real sockets, real httpx, the real Http class."""
import asyncio
import math

from memehound import http as H


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


async def _serve(header_value, hits):
    async def handle(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            hits.append(1)
            writer.write(b"HTTP/1.1 429 Too Many\r\nRetry-After: "
                         + header_value + b"\r\nContent-Length: 0\r\n"
                         b"Connection: close\r\n\r\n")
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass
    return await asyncio.start_server(handle, "127.0.0.1", 0)


def _fast_fail_429(monkeypatch, header_value: bytes, cap: float) -> int:
    """How many physical attempts a 3-try get_json makes against a host
    whose cap is ``cap`` seconds and whose 429 carries ``header_value``."""
    async def go():
        hits = []
        srv = await _serve(header_value, hits)
        port = srv.sockets[0].getsockname()[1]
        monkeypatch.setitem(H.HOST_RPS, "127.0.0.1", 1000.0)
        monkeypatch.setitem(H.FAST_FAIL_429, "127.0.0.1", cap)
        http = H.Http()
        try:
            out = await http.get_json(f"http://127.0.0.1:{port}/x", tries=3)
        finally:
            await http.close()
            srv.close()
            await srv.wait_closed()
        assert out is None
        return len(hits)
    return _run(go())


def test_e4_1_nan_retry_after_is_absent_so_the_fast_fail_rule_judges_it(
        monkeypatch):
    # cap 0.5 s: attempt 0's own backoff (1 s) is past the cap, so the
    # caller falls back after ONE attempt — exactly what a numeric header
    # of 1 s does. nan used to slip past the cap and burst all three.
    assert _fast_fail_429(monkeypatch, b"1", 0.5) == 1
    assert _fast_fail_429(monkeypatch, b"nan", 0.5) == 1, (
        "nan Retry-After: three back-to-back attempts with no backoff")
    assert _fast_fail_429(monkeypatch, b"inf", 0.5) == 1
    assert _fast_fail_429(monkeypatch, b"-7", 0.5) == 1


def test_e4_1_retry_delay_helper():
    assert H._retry_delay("3", 0) == 3.0
    assert H._retry_delay(None, 2) == 4.0
    assert H._retry_delay("nan", 1) == 2.0
    assert H._retry_delay("inf", 1) == 2.0
    assert H._retry_delay("-7", 1) == 2.0
    assert H._retry_delay("Wed, 21 Oct 2015 07:28:00 GMT", 0) == 1.0
    assert math.isfinite(H._retry_delay("1e999", 0))
