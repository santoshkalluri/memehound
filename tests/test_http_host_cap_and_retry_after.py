"""Cold attack 2026-09-21 (record F, E1 / E2 / D1.2):

  E1 one hung host, called at the Helius pacer rate, owned every pool
     slot; healthy hosts then PoolTimeout'd and the streak rule rebuilt
     the pool for a single dead host. A per-host in-flight cap keeps one
     host from owning the pool; callers past the cap fail typed instead
     of queueing on the pool.
  E2 a single 429 with a huge Retry-After parked a single-try host
     (Gecko) for 27.8 h. The hold is capped.
  D1 `last_success_at` was stamped by any response; a 429/403 storm read
     as "market reachable". Only a 2xx stamps it.

Real sockets, real httpx, the real Http class."""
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


async def _serve(mode, addr="127.0.0.1"):
    handlers = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        task.add_done_callback(handlers.discard)
        try:
            await reader.readuntil(b"\r\n\r\n")
            if mode["m"] == "hang":
                await asyncio.sleep(3600)
            elif mode["m"] == "429":
                writer.write(b"HTTP/1.1 429 Too Many Requests\r\n"
                             b"Retry-After: 100000\r\nContent-Length: 0\r\n"
                             b"Connection: close\r\n\r\n")
            elif mode["m"] == "403":
                writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n"
                             b"Connection: close\r\n\r\n")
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
    server = await asyncio.start_server(handle, addr, 0, backlog=1024)
    server._mh_handlers = handlers
    return server, server.sockets[0].getsockname()[1]


async def _shutdown(server):
    server.close()
    for task in list(server._mh_handlers):
        task.cancel()
    await asyncio.sleep(0)


def test_e1_one_hung_host_cannot_own_the_pool_or_trip_a_rebuild(monkeypatch):
    monkeypatch.setattr(H, "TIMEOUT", httpx.Timeout(1.0, connect=1.0, pool=0.5))
    monkeypatch.setattr(H, "HOST_QUEUE_TIMEOUT_S", 0.3)

    async def main():
        hung, hp = await _serve({"m": "hang"}, "127.0.0.1")
        ok1, p1 = await _serve({"m": "ok"}, "127.0.0.2")
        ok2, p2 = await _serve({"m": "ok"}, "127.0.0.3")
        h = H.Http()
        peak = {"hung": 0}
        stop = asyncio.Event()

        async def hung_stream():
            tasks = set()
            i = 0
            while not stop.is_set():
                t = asyncio.create_task(h.get_json(
                    f"http://127.0.0.1:{hp}/rpc{i}", pace=False, tries=1))
                tasks.add(t)
                t.add_done_callback(tasks.discard)
                peak["hung"] = max(peak["hung"],
                                   h.host_inflight("127.0.0.1"))
                i += 1
                await asyncio.sleep(0.01)
            for t in list(tasks):
                await t
        stream = asyncio.create_task(hung_stream())
        await asyncio.sleep(0.4)          # let the hung host fill its cap
        probes = []
        for _ in range(8):
            r1, r2 = await asyncio.gather(
                h.get_json(f"http://127.0.0.2:{p1}/a", pace=False, tries=1),
                h.get_json(f"http://127.0.0.3:{p2}/b", pace=False, tries=1))
            probes.append(r1 is not None and r2 is not None)
            await asyncio.sleep(0.25)
        stop.set()
        await stream
        print(f"\nhung host peak in-flight {peak['hung']} (cap "
              f"{H.HOST_INFLIGHT_MAX}); healthy probes ok "
              f"{sum(probes)}/{len(probes)}; rebuilds={h.rebuilds}")
        assert peak["hung"] <= H.HOST_INFLIGHT_MAX
        assert all(probes), probes
        assert h.rebuilds == 0, h.last_rebuild_reason
        t0 = time.monotonic()
        while h.inflight and time.monotonic() - t0 < 5:
            await asyncio.sleep(0.02)
        assert h.phantom_count() == 0
        assert h.host_inflight("127.0.0.1") == 0
        await h.close()
        for s in (hung, ok1, ok2):
            await _shutdown(s)
    _run(main())


def test_e2_retry_after_on_a_single_try_host_is_capped(monkeypatch):
    async def main():
        srv, port = await _serve({"m": "429"}, "127.0.0.4")
        monkeypatch.setattr(H, "RATE_LIMIT_SINGLE_TRY_HOSTS",
                            set(H.RATE_LIMIT_SINGLE_TRY_HOSTS) | {"127.0.0.4"})
        h = H.Http()
        out = {}
        url = f"http://127.0.0.4:{port}/x"
        assert await h.get_json(url, outcome=out) is None
        assert out["kind"] == "rate_limited"
        held = h._pacer(url).next_at - time.monotonic()
        print(f"\nRetry-After 100000 -> pacer held {held:.0f}s "
              f"(cap {H.RETRY_AFTER_CAP_S:.0f}s)")
        assert 0 < held <= H.RETRY_AFTER_CAP_S
        await h.close()
        await _shutdown(srv)
    _run(main())


def test_only_2xx_stamps_last_success(monkeypatch):
    async def main():
        bad, bp = await _serve({"m": "403"}, "127.0.0.5")
        lim, lp = await _serve({"m": "429"}, "127.0.0.6")
        good, gp = await _serve({"m": "ok"}, "127.0.0.7")
        monkeypatch.setattr(H, "FAST_FAIL_429", {"127.0.0.6": 0.01})
        h = H.Http()
        await h.get_json(f"http://127.0.0.5:{bp}/x", pace=False, tries=1)
        await h.get_json(f"http://127.0.0.6:{lp}/x", pace=False, tries=1)
        assert await h.get_json(f"http://127.0.0.7:{gp}/x", pace=False,
                                tries=1) == {"ok": 1}
        assert "127.0.0.5" not in h.last_success_at
        assert "127.0.0.6" not in h.last_success_at
        assert "127.0.0.7" in h.last_success_at
        await h.close()
        for s in (bad, lim, good):
            await _shutdown(s)
    _run(main())
