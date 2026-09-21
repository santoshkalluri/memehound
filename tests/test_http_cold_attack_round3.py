"""Cold attack round 3 (2026-09-21, record H, C1-D D-3 / C1-E E-1):

  D-3 a market host answering 200 with an HTML body (captive portal / WAF
      page after a route flip) stamped `last_success_at` BEFORE the body
      was parsed, so the trading-dead probe read a dead market as
      answering. The stamp now lives after `r.json()` succeeds; the typed
      outcome stays `bad_json`.
  E-1 a host that trickles body bytes slower than the per-read timeout
      pinned all HOST_INFLIGHT_MAX per-host slots for good: the shielded
      inner request had no total deadline. The inner task now runs under
      `TOTAL_S` (derived from the read timeout) and fails typed
      `total_timeout`; the slots drain and the host recovers.

Real sockets on loopback, real httpx, the real Http class."""
import asyncio
import time

import httpx

from memehound import http as H


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


async def _serve(mode, drip_every=0.4):
    """mode["m"]: "html" -> 200 text/html page; "ok" -> 200 JSON;
    "drip" -> 200 chunked JSON that sends one chunk every `drip_every`
    seconds forever (under the read timeout, so httpx never times out)."""
    handlers = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        task.add_done_callback(handlers.discard)
        try:
            await reader.readuntil(b"\r\n\r\n")
            if mode["m"] == "html":
                body = b"<html><body>Sign in to the network</body></html>"
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                             b"Content-Length: %d\r\nConnection: close\r\n\r\n"
                             % len(body) + body)
                await writer.drain()
            elif mode["m"] == "drip":
                writer.write(b"HTTP/1.1 200 OK\r\n"
                             b"Content-Type: application/json\r\n"
                             b"Transfer-Encoding: chunked\r\n\r\n")
                await writer.drain()
                while True:
                    await asyncio.sleep(drip_every)
                    writer.write(b"1\r\n \r\n")
                    await writer.drain()
            else:
                body = b'{"ok":1}'
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             b"Content-Length: %d\r\nConnection: close\r\n\r\n"
                             % len(body) + body)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass
    server = await asyncio.start_server(handle, "127.0.0.1", 0, backlog=1024)
    server._mh_handlers = handlers
    return server, server.sockets[0].getsockname()[1]


async def _shutdown(server):
    server.close()
    for task in list(server._mh_handlers):
        task.cancel()
    await asyncio.sleep(0)


def test_d3_a_200_html_page_does_not_stamp_a_market_success():
    async def main():
        html, hp = await _serve({"m": "html"})
        good, gp = await _serve({"m": "ok"})
        h = H.Http()
        out = {}
        res = await h.get_json(f"http://127.0.0.1:{hp}/latest/dex/tokens/x",
                               pace=False, tries=2, outcome=out)
        assert res is None
        assert out["kind"] == "bad_json"
        doc = h.health()
        print(f"\n200 text/html -> outcome {out['kind']} hosts stamped "
              f"{doc['hosts']}")
        assert "127.0.0.1" not in doc["hosts"], doc["hosts"]
        assert doc["last_success_at"] is None
        # a real JSON 2xx from the same host still stamps
        before = time.time()
        assert await h.get_json(f"http://127.0.0.1:{gp}/x", pace=False,
                                tries=1) == {"ok": 1}
        assert h.health()["hosts"]["127.0.0.1"] >= before
        await h.close()
        for s in (html, good):
            await _shutdown(s)
    _run(main())


def test_e1_a_slow_drip_host_frees_its_slots_after_the_total_deadline(
        monkeypatch):
    # small clocks so the test runs in a few seconds: read timeout 1.0 s,
    # total deadline 2.5 s, one body chunk every 0.4 s (under the read
    # timeout, so httpx alone never ends the request)
    monkeypatch.setattr(H, "TIMEOUT", httpx.Timeout(1.0, connect=1.0))
    monkeypatch.setattr(H, "TOTAL_S", 2.5, raising=False)
    total_s = 2.5

    async def main():
        drip, dp = await _serve({"m": "drip"}, drip_every=0.4)
        good, gp = await _serve({"m": "ok"})
        h = H.Http()                       # built AFTER the patches
        url = f"http://127.0.0.1:{dp}/api"

        async def impatient():
            try:
                await asyncio.wait_for(h.get_json(url, tries=1, pace=False),
                                       timeout=0.3)
            except asyncio.TimeoutError:
                pass
        t0 = time.monotonic()
        await asyncio.gather(*(impatient()
                               for _ in range(H.HOST_INFLIGHT_MAX + 6)))
        pinned = h.host_inflight("127.0.0.1")
        print(f"\nafter {H.HOST_INFLIGHT_MAX + 6} impatient callers: "
              f"host_inflight={pinned} shielded inflight={h.inflight}")
        assert pinned == H.HOST_INFLIGHT_MAX
        await asyncio.sleep(total_s + 1.0)
        print(f"t+{time.monotonic() - t0:.1f}s: host_inflight="
              f"{h.host_inflight('127.0.0.1')} shielded inflight="
              f"{h.inflight} phantoms={h.phantom_count()} "
              f"total_timeouts={h.health().get('total_timeouts')}")
        assert h.host_inflight("127.0.0.1") == 0
        assert h.inflight == 0
        # the host is usable again: a healthy server on another port,
        # same host key, gets a slot at once
        t1 = time.monotonic()
        got = await h.get_json(f"http://127.0.0.1:{gp}/after", pace=False,
                               tries=1)
        assert got == {"ok": 1}, got
        assert time.monotonic() - t1 < 1.0
        assert h.host_saturated.get("127.0.0.1", 0) == 0
        # a patient caller sees the typed outcome
        out = {}
        t2 = time.monotonic()
        assert await h.get_json(url, tries=1, pace=False,
                                outcome=out) is None
        dt = time.monotonic() - t2
        print(f"patient call to the drip host: outcome {out['kind']} "
              f"after {dt:.1f}s (TOTAL_S {total_s})")
        assert out["kind"] == "total_timeout", out
        assert total_s - 0.2 <= dt < total_s + 2.0
        assert h.phantom_count() == 0
        assert h.rebuilds == 0
        await h.close()
        for s in (drip, good):
            await _shutdown(s)
    _run(main())
