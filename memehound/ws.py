"""Real-time wallet feed: Solana WebSocket logsSubscribe, one sub per wallet.

The moment a tracked wallet lands in a confirmed transaction, the node pushes
us the signature — no polling delay. Signatures are handed to the tracker's
queue; transaction fetching/parsing happens off this loop so a slow HTTP call
can never stall the firehose. Auto-reconnects with backoff and resubscribes.
"""
from __future__ import annotations

import asyncio
import json


class WsFeed:
    def __init__(self, rpc_url: str, enqueue, say, max_subs: int = 25):
        self.url = (rpc_url.replace("https://", "wss://")
                    .replace("http://", "ws://"))
        self.enqueue = enqueue          # (wallet, signature) -> None, non-blocking
        self.say = say
        self.max_subs = max_subs
        self.wanted: set[str] = set()
        self.subscribed: set[str] = set()
        self.sub_wallet: dict[int, str] = {}   # subscription id -> wallet
        self.req_wallet: dict[int, str] = {}   # request id -> wallet
        self.connected = False
        self.notifications = 0
        self._req_id = 0

    def want(self, wallet: str):
        """Register a wallet; the top-up loop subscribes it when connected."""
        self.wanted.add(wallet)

    async def _subscribe(self, ws, wallet: str):
        self._req_id += 1
        self.req_wallet[self._req_id] = wallet
        await ws.send(json.dumps({
            "jsonrpc": "2.0", "id": self._req_id, "method": "logsSubscribe",
            "params": [{"mentions": [wallet]},
                       {"commitment": "confirmed"}],
        }))

    async def _topup(self, ws, stop: asyncio.Event):
        while not stop.is_set():
            todo = (self.wanted - self.subscribed
                    - set(self.req_wallet.values()))
            room = self.max_subs - len(self.subscribed) - len(self.req_wallet)
            for w in list(todo)[: max(0, min(room, 5))]:
                await self._subscribe(ws, w)
            await asyncio.sleep(3)

    async def _recv(self, ws, stop: asyncio.Event):
        async for raw in ws:
            if stop.is_set():
                return
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if "id" in msg and "result" in msg:          # subscription confirmed
                w = self.req_wallet.pop(msg["id"], None)
                if w is not None and isinstance(msg["result"], int):
                    self.sub_wallet[msg["result"]] = w
                    self.subscribed.add(w)
                continue
            if msg.get("method") != "logsNotification":
                continue
            p = msg.get("params") or {}
            val = ((p.get("result") or {}).get("value") or {})
            wallet = self.sub_wallet.get(p.get("subscription"))
            sig = val.get("signature")
            if wallet and sig and val.get("err") is None:
                self.notifications += 1
                self.enqueue(wallet, sig)

    async def run(self, stop: asyncio.Event):
        try:
            import websockets
        except ImportError:
            self.say("⚡ websockets not installed — falling back to polling")
            return
        backoff = 1.0
        while not stop.is_set():
            try:
                async with websockets.connect(
                        self.url, ping_interval=20, ping_timeout=20,
                        max_size=2 ** 22, open_timeout=15) as ws:
                    self.connected = True
                    self.subscribed.clear()
                    self.sub_wallet.clear()
                    self.req_wallet.clear()
                    backoff = 1.0
                    self.say(f"⚡ realtime feed up ({len(self.wanted)} wallets)")
                    recv = asyncio.create_task(self._recv(ws, stop))
                    top = asyncio.create_task(self._topup(ws, stop))
                    stopper = asyncio.create_task(stop.wait())
                    done, pending = await asyncio.wait(
                        {recv, top, stopper},
                        return_when=asyncio.FIRST_COMPLETED)
                    for t in pending:
                        t.cancel()
            except Exception as e:
                if not stop.is_set():
                    self.say(f"⚡ feed dropped ({type(e).__name__}), "
                             f"retry in {backoff:.0f}s — polling covers the gap")
            self.connected = False
            if stop.is_set():
                return
            try:
                await asyncio.wait_for(stop.wait(), timeout=backoff)
                return
            except asyncio.TimeoutError:
                backoff = min(backoff * 2, 60.0)
