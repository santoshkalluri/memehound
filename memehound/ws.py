"""Real-time wallet feed: Solana WebSocket logsSubscribe, one sub per wallet.

The moment a tracked wallet lands in a confirmed transaction, the node pushes
us the signature — no polling delay. Signatures are handed to the tracker's
queue; transaction fetching/parsing happens off this loop so a slow HTTP call
can never stall the firehose. Auto-reconnects with backoff and resubscribes.
"""
from __future__ import annotations

import asyncio
import json
import time


class WsFeed:
    def __init__(self, rpc_url: str, enqueue, say, max_subs: int = 25,
                 logs_cb=None, name: str = "realtime feed"):
        self.url = (rpc_url.replace("https://", "wss://")
                    .replace("http://", "ws://"))
        self.enqueue = enqueue          # (wallet, signature) -> None, non-blocking
        self.logs_cb = logs_cb          # optional (addr, sig, logs) -> None
        self.say = say
        self.name = name
        self.max_subs = max_subs
        self.wanted: set[str] = set()
        self.priority: dict[str, int] = {}
        self.wanted_generation: dict[str, int | None] = {}
        self.subscribed: set[str] = set()
        self.sub_wallet: dict[int, str] = {}   # subscription id -> wallet
        self.sub_generation: dict[int, int | None] = {}
        self.req_wallet: dict[int, str] = {}   # request id -> wallet
        self.req_generation: dict[int, int | None] = {}
        self.connected = False
        self.notifications = 0
        self.bytes_in = 0            # streamed volume is metered (20 cr/MB)
        self._req_id = 0
        # -- gap lifecycle (category 1D): losing an ESTABLISHED stream opens
        # exactly one gap until the next successful connect; every connect
        # increments the generation. Callbacks are synchronous, non-blocking
        # and never awaited by this loop — consumers enqueue and return.
        # gap_feed "" keeps the whole seam inert (legacy behavior).
        self.generation = 0          # successful connects, monotonic
        self.gap_feed = ""           # e.g. "wallet-ws" — "" = no reporting
        self.gap_shard = ""          # defaults to the feed's display name
        self.on_gap_open = None      # cb(feed, shard, generation, boundary)
        self.on_gap_reconnected = None
        self._gap_open = False
        # -- liveness (category 1E, 2026-09-09): every received frame is
        # stamped so an OPEN but silent socket is visible. silent_gap_s > 0
        # makes connected-but-silent past that threshold open one gap via
        # the same callbacks as a disconnect (the next frame reconnects
        # it); 0 keeps the watch off. The app sets it from
        # pulsecheck.wallet_ws_silent_s so the ledger and the pulse alert
        # agree on one number.
        self.last_message_mono = 0.0     # last DATA push (logsNotification)
        self.last_message_at = 0.0
        # K4 (2026-09-10): liveness is DATA. A socket that returns only
        # acks / error frames is silent, not alive: those stamp
        # last_frame_* (exposed for the record) and never the anchor
        # that check_silence and the health block judge.
        self.last_frame_mono = 0.0
        self.last_frame_at = 0.0
        self.connected_mono = 0.0
        self.connected_at = 0.0
        self.silent_gap_s = 0.0
        self._silent_gap = False

    def want(self, wallet: str, priority: int = 100,
             generation: int | None = None):
        """Register an address; the top-up loop subscribes it when connected."""
        self.wanted.add(wallet)
        self.priority[wallet] = priority
        self.wanted_generation[wallet] = generation

    def unwant(self, wallet: str):
        """Deregister; the top-up loop unsubscribes it on its next pass."""
        self.wanted.discard(wallet)
        self.priority.pop(wallet, None)
        self.wanted_generation.pop(wallet, None)

    def _ordered(self, wallets) -> list[str]:
        return sorted(wallets, key=lambda w: (self.priority.get(w, 100), w))

    # ------------------------------------------------------- gap lifecycle

    def _emit_gap(self, callback, boundary: dict):
        if callback is None or not self.gap_feed:
            return
        try:
            callback(self.gap_feed, self.gap_shard or self.name,
                     self.generation, boundary)
        except Exception:
            pass                     # a listener bug never kills the feed

    def _note_connected(self):
        """A session is established: new generation; a pending gap becomes
        transport-recovered — which is NOT event recovery (the consumer's
        ledger keeps owing the missed span)."""
        self.connected = True
        self.generation += 1
        self.connected_mono = time.monotonic()
        self.connected_at = time.time()
        self._silent_gap = False
        if self._gap_open:
            self._gap_open = False
            self._emit_gap(self.on_gap_reconnected, {
                "reconnected_at": time.time(),
                "reconnected_mono": time.monotonic()})

    def _note_disconnected(self, intentional: bool):
        """The session ended. Only losing an ESTABLISHED stream opens a gap
        (a failed reconnect attempt during an outage is the same outage),
        and an intentional shutdown creates no recovery obligation."""
        if self.connected and not intentional and not self._gap_open:
            self._gap_open = True
            self._emit_gap(self.on_gap_open, {
                "disconnected_at": time.time(),
                "disconnected_mono": time.monotonic(),
                "generation": self.generation})
        self.connected = False
        self._silent_gap = False     # a silent gap stays open as the SAME
                                     # outage; the next connect heals it

    # ------------------------------------------------------------ liveness

    def liveness(self, now_mono: float | None = None) -> dict:
        """Secret-free liveness for the health snapshot. last_push_age_s
        (= last_message_age_s, kept for older readers) is seconds since
        the last DATA push, since the connect when none has arrived yet,
        None when the socket was never up; last_frame_age_s counts any
        frame (acks, errors) and is evidence only (K4)."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        anchor = max(self.last_message_mono, self.connected_mono)
        age = (max(0.0, now - anchor) if anchor > 0
               and (self.connected or self.last_message_mono > 0) else None)
        frame_anchor = max(self.last_frame_mono, self.connected_mono)
        frame_age = (max(0.0, now - frame_anchor) if frame_anchor > 0
                     and (self.connected or self.last_frame_mono > 0)
                     else None)
        return {"connected": bool(self.connected),
                "notifications": int(self.notifications),
                "generation": int(self.generation),
                "bytes_in": int(self.bytes_in),
                "last_message_age_s": age,
                "last_push_age_s": age,
                "last_frame_age_s": frame_age}

    def _note_frame(self) -> None:
        self.last_frame_mono = time.monotonic()
        self.last_frame_at = time.time()

    def _note_message(self) -> None:
        """A DATA push arrived: the liveness stamp (K4)."""
        self._note_frame()
        self.last_message_mono = time.monotonic()
        self.last_message_at = time.time()
        if self._silent_gap:
            # the stream speaks again: transport recovery for the silent
            # gap — the consumer's ledger still owes the silent span
            self._silent_gap = False
            self._gap_open = False
            self._emit_gap(self.on_gap_reconnected, {
                "reconnected_at": self.last_message_at,
                "reconnected_mono": self.last_message_mono,
                "silent": True})

    def check_silence(self, now_mono: float | None = None) -> bool:
        """Connected but no DATA push for silent_gap_s (K4: acks and
        error frames do not count): open ONE gap whose boundary is the
        last push (the span we may have missed starts there). Returns
        True only when a gap was opened by this call."""
        if (self.silent_gap_s <= 0 or not self.connected
                or self._gap_open):
            return False
        now = time.monotonic() if now_mono is None else float(now_mono)
        anchor = max(self.last_message_mono, self.connected_mono)
        if anchor <= 0 or now - anchor <= self.silent_gap_s:
            return False
        self._gap_open = True
        self._silent_gap = True
        self._emit_gap(self.on_gap_open, {
            "disconnected_at": (self.last_message_at
                                if self.last_message_mono >= self.connected_mono
                                else self.connected_at),
            "disconnected_mono": anchor,
            "generation": self.generation,
            "silent": True})
        return True

    async def _subscribe(self, ws, wallet: str):
        self._req_id += 1
        self.req_wallet[self._req_id] = wallet
        self.req_generation[self._req_id] = self.wanted_generation.get(wallet)
        await ws.send(json.dumps({
            "jsonrpc": "2.0", "id": self._req_id, "method": "logsSubscribe",
            "params": [{"mentions": [wallet]},
                       {"commitment": "confirmed"}],
        }))

    async def _topup(self, ws, stop: asyncio.Event):
        while not stop.is_set():
            desired = set(self._ordered(self.wanted)[: self.max_subs])
            # drop subscriptions that are no longer wanted (closed positions)
            # or no longer fit the priority window (copy wallets outrank
            # watch-only sensors when the feed is full)
            for sub_id, w in list(self.sub_wallet.items()):
                owner_changed = (self.sub_generation.get(sub_id)
                                 != self.wanted_generation.get(w))
                if w not in self.wanted or w not in desired or owner_changed:
                    self._req_id += 1
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0", "id": self._req_id,
                        "method": "logsUnsubscribe", "params": [sub_id]}))
                    del self.sub_wallet[sub_id]
                    self.sub_generation.pop(sub_id, None)
                    self.subscribed.discard(w)
            todo = (desired - self.subscribed
                    - set(self.req_wallet.values()))
            room = self.max_subs - len(self.subscribed) - len(self.req_wallet)
            for w in self._ordered(todo)[: max(0, min(room, 5))]:
                await self._subscribe(ws, w)
            self.check_silence()         # open-but-silent watch (1E)
            await asyncio.sleep(3)

    async def _recv(self, ws, stop: asyncio.Event):
        async for raw in ws:
            if stop.is_set():
                return
            self.bytes_in += len(raw)
            self._note_frame()
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                w = self.req_wallet.pop(msg["id"], None)   # pop even on error:
                generation = self.req_generation.pop(msg["id"], None)
                if w is not None and isinstance(msg.get("result"), int):
                    self.sub_wallet[msg["result"]] = w
                    self.sub_generation[msg["result"]] = generation
                    self.subscribed.add(w)
                    self._backoff = 1.0        # confirmed sub = healthy session
                elif w is not None and "error" in msg:
                    # a leaked pending entry would block this wallet's slot
                    # forever; popped above, _topup retries it later
                    self.say(f"⚡ {self.name} sub rejected for {w[:6]}… "
                             f"({(msg.get('error') or {}).get('message', '?')})")
                continue
            if msg.get("method") != "logsNotification":
                continue
            self._note_message()         # real data: the liveness stamp
            p = msg.get("params") or {}
            val = ((p.get("result") or {}).get("value") or {})
            wallet = self.sub_wallet.get(p.get("subscription"))
            sig = val.get("signature")
            if wallet and sig and val.get("err") is None:
                self.notifications += 1
                if self.logs_cb is not None:
                    self.logs_cb(wallet, sig, val.get("logs") or [])
                else:
                    generation = self.sub_generation.get(
                        p.get("subscription"))
                    if generation is None:
                        self.enqueue(wallet, sig)
                    else:
                        self.enqueue(wallet, sig, generation)

    async def run(self, stop: asyncio.Event):
        try:
            import websockets
        except ImportError:
            self.say(f"⚡ {self.name}: websockets not installed — "
                     "falling back to polling")
            return
        self._backoff = 1.0
        while not stop.is_set():
            try:
                async with websockets.connect(
                        self.url, ping_interval=20, ping_timeout=60,
                        close_timeout=5,
                        max_size=2 ** 22, open_timeout=15) as ws:
                    self._note_connected()
                    self.subscribed.clear()
                    self.sub_wallet.clear()
                    self.sub_generation.clear()
                    self.req_wallet.clear()
                    self.req_generation.clear()
                    # backoff resets on first CONFIRMED subscription, not on
                    # connect — accept-then-drop servers must not cause a storm
                    unit = "wallets" if "wallet" in self.name else "subscriptions"
                    self.say(f"⚡ {self.name} up ({len(self.wanted)} {unit})")
                    recv = asyncio.create_task(self._recv(ws, stop))
                    top = asyncio.create_task(self._topup(ws, stop))
                    stopper = asyncio.create_task(stop.wait())
                    done, pending = await asyncio.wait(
                        {recv, top, stopper},
                        return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
                    # consume every task's outcome — an unretrieved exception
                    # (recv dying on a closed socket) spams the log via
                    # asyncio's "Task exception was never retrieved" forever
                    results = await asyncio.gather(recv, top, stopper,
                                                   return_exceptions=True)
                    err = next((r for r in results
                                if isinstance(r, Exception)), None)
                    if err is not None and not stop.is_set():
                        raise err          # one unified drop-and-retry path
            except Exception as e:
                # a REJECTED handshake (InvalidStatus: 429 capped key, 401)
                # won't heal in a minute — back off to 15 min, not 60 s
                cap = (900.0 if type(e).__name__.startswith("InvalidStatus")
                       else 60.0)
                if not stop.is_set():
                    self.say(f"⚡ {self.name} dropped ({type(e).__name__}), "
                             f"retry in {self._backoff:.0f}s — polling covers the gap")
            else:
                cap = 60.0
            self._note_disconnected(intentional=stop.is_set())
            if stop.is_set():
                return
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._backoff)
                return
            except asyncio.TimeoutError:
                self._backoff = min(self._backoff * 2, cap)


class MirrorFeed:
    """Two WsFeeds — the paid primary plus a free second-provider mirror —
    watching the SAME subscriptions in parallel. Whichever provider pushes
    an event first wins; downstream dedup (tracker sig-claims, pool tick
    throttle) absorbs the double sightings. A provider flap stops costing
    copy latency. Attribute reads (bytes_in, connected, ...) transparently
    come from the primary so budgets/diagnostics meter Helius only."""

    def __init__(self, primary: WsFeed, mirror: WsFeed):
        self._primary = primary
        self._mirror = mirror

    def want(self, wallet: str, priority: int = 100,
             generation: int | None = None):
        self._primary.want(wallet, priority, generation)
        self._mirror.want(wallet, priority, generation)

    def unwant(self, wallet: str):
        self._primary.unwant(wallet)
        self._mirror.unwant(wallet)

    @property
    def max_subs(self) -> int:
        return self._primary.max_subs

    @max_subs.setter
    def max_subs(self, value: int):
        """Both legs resize together. Without this setter the assignment
        would land on the wrapper and the two real feeds would silently keep
        their old window — the mirror exists to watch the SAME set."""
        self._primary.max_subs = self._mirror.max_subs = int(value)

    async def run(self, stop):
        import asyncio
        await asyncio.gather(self._primary.run(stop), self._mirror.run(stop))

    def __getattr__(self, name):
        return getattr(self._primary, name)
