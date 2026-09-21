"""memehound.http under a cancellation storm (audit 2026-09-21, record A).

The live daemon lost every outbound call for nine days: asyncio.wait_for
cancellations from the scan-stage/scan-cycle wrappers landed inside
httpcore's lock checkpoint and left connection objects in NEW/ACTIVE with
no owner. httpcore never evicts those, so 100 of them = every request
waits the pool timeout and dies. These tests inject exactly that fault
(a healthy local server, cancellation as the only fault) against the real
module and pin two contracts:

  1. self-heal: when the pool is full of phantoms the client is rebuilt
     and the very next logical call recovers inside one timeout window;
     ordinary timeouts on one dead host never trip it.
  2. shield: a caller's cancellation never reaches httpcore, so a storm
     of 2,000 cancelled stages leaves no phantom and no leaked socket.
"""
import asyncio
import collections
import os
import random
import time

import httpx

from memehound import http as H
from httpcore._async.http11 import HTTPConnectionState as ST


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


async def _shutdown(server):
    """Close the listener AND cancel every live handler: Python 3.12's
    Server.wait_closed() waits for handlers, and a hung-mode handler
    sleeps an hour."""
    server.close()
    for task in list(getattr(server, "_mh_handlers", ())):
        task.cancel()
    await asyncio.sleep(0)


async def _serve(mode):
    """HTTP/1.1 keep-alive server; mode["m"] is "ok" or "hang"."""
    handlers = set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        task.add_done_callback(handlers.discard)
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                if mode["m"] == "hang":
                    await asyncio.sleep(3600)
                body = b'{"ok":1}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: %d\r\nConnection: keep-alive\r\n\r\n"
                    % len(body) + body)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass
    # backlog: with the shield on, a storm keeps more requests alive than
    # there are keep-alive connections, so the pool opens new loopback
    # connections in bursts; the default backlog (100) drops SYNs, which
    # retransmit at 1s/3s and would turn a CPU-bound storm into a
    # kernel-timer one (measured 2026-09-21: median 2.0s per request).
    server = await asyncio.start_server(handle, "127.0.0.1", 0,
                                        backlog=1024)
    server._mh_handlers = handlers
    return server, server.sockets[0].getsockname()[1]


def _pool(h):
    return h._client._transport._pool


def _states(h):
    st = collections.Counter()
    for conn in _pool(h)._connections:
        inner = conn._connection
        st["CONNECTING" if inner is None else ST(inner._state).name] += 1
    return dict(st)


def _fds():
    return len(os.listdir("/proc/self/fd"))


async def _stage(h, port, n, timeout, host="127.0.0.1", tries=1):
    """One app.py scan stage: n concurrent calls under one wait_for."""
    coro = asyncio.gather(
        *(h.get_json(f"http://{host}:{port}/r{i}", pace=False, tries=tries)
          for i in range(n)), return_exceptions=True)
    try:
        return await asyncio.wait_for(coro, timeout=timeout)
    except asyncio.TimeoutError:
        return None


async def _drain(h, limit=10.0):
    """Wait for shielded inner requests to finish on their own."""
    t0 = time.monotonic()
    while h.inflight and time.monotonic() - t0 < limit:
        await asyncio.sleep(0.02)


async def _storm_to_full(h, port, n=40, cap=3000):
    rounds = 0
    while rounds < cap and len(_pool(h)._connections) < 100:
        rounds += 1
        await _stage(h, port, n, random.uniform(0.001, 0.03))
    return rounds


def test_phantom_pool_is_rebuilt_and_next_call_recovers(monkeypatch):
    """Fault: the pre-fix path (shield off) under a cancel storm until the
    pool holds 100 phantoms. Expected: one PoolTimeout trips a rebuild and
    the same logical call succeeds on its retry — bounded by one pool
    timeout window plus one retry backoff, not forever."""
    monkeypatch.setattr(H, "TIMEOUT",
                        httpx.Timeout(2.0, connect=2.0, pool=1.0))

    async def main():
        server, port = await _serve({"m": "ok"})
        h = H.Http()
        h.shield = False                      # the old, leaking path
        await _stage(h, port, 40, 30)
        rounds = await _storm_to_full(h, port)
        states = _states(h)
        assert len(_pool(h)._connections) >= 100, (rounds, states)
        assert states.get("IDLE", 0) == 0, states   # every slot a phantom
        assert h.phantom_count() >= 50
        print(f"\nstorm: {rounds} cancel rounds -> pool="
              f"{len(_pool(h)._connections)} {states}")
        t0 = time.monotonic()
        res = await h.get_json(f"http://127.0.0.1:{port}/fresh", pace=False)
        dt = time.monotonic() - t0
        print(f"fresh call after storm: {dt:.2f}s -> {res} "
              f"rebuilds={h.rebuilds}")
        assert res == {"ok": 1}
        assert h.rebuilds == 1
        assert dt < 1.0 + 1.0 + 2.0          # pool wait + backoff + request
        assert len(_pool(h)._connections) <= 1
        assert h.health()["rebuilds"] == 1
        await h.close()
        await _shutdown(server)
    run(main())


def test_single_dead_host_never_trips_the_rebuild(monkeypatch):
    """Fault: one host that accepts and never answers. Read timeouts and
    even genuine pool saturation on that one host are ordinary failures:
    the pool must NOT be rebuilt for them."""
    monkeypatch.setattr(H, "TIMEOUT",
                        httpx.Timeout(0.5, connect=0.5, pool=0.3))

    async def main():
        server, port = await _serve({"m": "hang"})
        h = H.Http()
        for i in range(12):
            got = await h.get_json(f"http://127.0.0.1:{port}/dead{i}",
                                   pace=False, tries=1)
            assert got is None
        assert h.rebuilds == 0
        # genuine saturation: 130 concurrent on one host, 30 PoolTimeouts
        res = await asyncio.gather(
            *(h.get_json(f"http://127.0.0.1:{port}/sat{i}", pace=False,
                         tries=1) for i in range(130)))
        assert all(r is None for r in res)
        await _drain(h)
        print(f"\ndead host: 12 read timeouts + 130 saturated -> "
              f"rebuilds={h.rebuilds} phantoms={h.phantom_count()}")
        assert h.rebuilds == 0
        assert h.phantom_count() == 0
        await h.close()
        await _shutdown(server)
    run(main())


def test_shielded_requests_leave_no_phantoms_and_no_fd_leak(monkeypatch):
    """Fault: 2,000 cancelled stages (5 concurrent calls each, 1-10 ms
    timeouts — the loop is CPU-bound at ~2.5 ms of httpx work per request,
    so wider stages only lengthen the run) against a healthy server, then
    150 cancelled stages of 20 against a hung server with short timeouts
    so every cancel lands mid-connect or mid-read. Expected: zero
    phantoms, pool back to idle, fd count back to its pre-storm baseline."""
    async def main():
        mode = {"m": "ok"}
        server, port = await _serve(mode)
        h = H.Http()
        await _stage(h, port, 20, 30)
        await asyncio.sleep(0.2)
        base_fds = _fds()
        t0 = time.monotonic()
        for _ in range(2000):
            await _stage(h, port, 5, random.uniform(0.001, 0.01))
        await _drain(h)
        states = _states(h)
        print(f"\n2000 cancel rounds in {time.monotonic() - t0:.1f}s -> "
              f"pool={len(_pool(h)._connections)} {states} "
              f"phantoms={h.phantom_count()} fds={_fds()} base={base_fds}")
        assert h.phantom_count() == 0
        assert h.inflight == 0
        assert set(states) <= {"IDLE"}
        assert len(_pool(h)._connections) <= 20
        assert _fds() <= base_fds + 2
        got = await h.get_json(f"http://127.0.0.1:{port}/after", pace=False,
                               tries=1)
        assert got == {"ok": 1}
        assert h.rebuilds == 0
        await h.close()
        await _shutdown(server)

    async def hung():
        """The hung-network phase. The shield keeps the lock-checkpoint
        class (NEW/ACTIVE) out, but a THIRD class appeared here and was
        confirmed with no cancellation anywhere (2026-09-21): a queued
        request's own pool-timeout deadline lands on the same checkpoint
        as its fresh connection assignment, httpcore drops the request and
        keeps the never-connected connection (CONNECTING, unowned). That
        one is internal to httpcore; the contract is that the self-heal
        clears it on the next call and no socket is left behind."""
        monkeypatch.setattr(H, "TIMEOUT",
                            httpx.Timeout(0.3, connect=0.3, pool=0.3))
        mode = {"m": "hang"}
        server, port = await _serve(mode)
        h = H.Http()
        base_fds = _fds()
        for _ in range(150):
            await _stage(h, port, 20, random.uniform(0.001, 0.02))
        await _drain(h)
        await asyncio.sleep(0.5)
        states = _states(h)
        phantoms = h.phantom_count()
        print(f"hung-server storm: 150 cancel rounds -> "
              f"pool={len(_pool(h)._connections)} {states} "
              f"phantoms={phantoms} rebuilds={h.rebuilds}")
        # the shield's own contract: no NEW/ACTIVE phantom from cancellation
        assert states.get("NEW", 0) == 0 and states.get("ACTIVE", 0) == 0
        # the network comes back: the next logical call must recover
        mode["m"] = "ok"
        before = h.rebuilds
        t0 = time.monotonic()
        res = await h.get_json(f"http://127.0.0.1:{port}/after", pace=False,
                               tries=3)
        print(f"call after the hung storm: {time.monotonic() - t0:.2f}s -> "
              f"{res} rebuilds={h.rebuilds} phantoms={h.phantom_count()} "
              f"reason={h.last_rebuild_reason!r}")
        assert res == {"ok": 1}
        assert h.phantom_count() == 0
        if phantoms:
            assert h.rebuilds > before          # the belt did the clearing
        # sockets: the harness server holds its accepted ends in THIS
        # process (handlers asleep), so cancel them before counting
        await _shutdown(server)
        if h._closers:
            await asyncio.gather(*h._closers, return_exceptions=True)
        await asyncio.sleep(0.3)
        print(f"fds after the hung storm: {_fds()} base={base_fds}")
        assert _fds() <= base_fds + 2
        await h.close()

    run(main())
    run(hung())


def test_health_reports_last_success_per_host_and_rebuilds():
    async def main():
        server, port = await _serve({"m": "ok"})
        h = H.Http()
        before = time.time()
        assert h.health()["last_success_at"] is None
        assert await h.get_json(f"http://127.0.0.1:{port}/x", pace=False,
                                tries=1) == {"ok": 1}
        doc = h.health()
        assert doc["hosts"]["127.0.0.1"] >= before
        assert doc["last_success_at"] == doc["hosts"]["127.0.0.1"]
        assert doc["rebuilds"] == 0
        assert doc["started_at"] <= before
        assert doc["inflight"] == 0
        await h.close()
        await _shutdown(server)
    run(main())
