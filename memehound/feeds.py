"""The ingest layer: chain data enters the app through one metered seam.

Sources emit NORMALIZED events to a single callback — consumers never touch
raw transport payloads, so swapping providers (Helius WSS today, PumpPortal
or a filtered gRPC stream later) is a transport swap, not a rewrite.

Event shapes (dict with "kind"):
  create     {mint, creator, curve, symbol, dev_buy_sol}
  trade      {mint, user, sol, tok, is_buy}
  create_sig {sig}   — decode fallback; downstream pays one tx fetch

Streamed bytes are billed (20 credits/MB since 2026-05), so every source
meters itself and reports hourly: the meter IS the invoice.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import time

from .ws import WsFeed

CREDITS_PER_MB = 20.0
PUMPPORTAL_URL = "wss://pumpportal.fun/api/data"


async def _meter(src, stop: asyncio.Event):
    """Hourly streamed-volume report for any source with bytes_in + say."""
    last = src.bytes_in
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=3600)
            return
        except asyncio.TimeoutError:
            pass
        mb = (src.bytes_in - last) / 1e6
        last = src.bytes_in
        src.say(f"📊 {src.name}: {mb:,.0f} MB streamed this hour "
                f"(~{mb * CREDITS_PER_MB:,.0f} credits if metered)")


class PumpPortalCreates:
    """Pump.fun creates via PumpPortal's free subscribeNewToken stream.

    Creates only, on purpose: their per-token trade subs are metered
    (0.01 SOL / 10k events — dollars a day at launch-tape volume), so the
    tape must come from an RPC-side source or stay dark. ~20k creates/day
    at ~700B each is ~15 MB/day: free tier forever.
    """
    name = "pumpportal"

    def __init__(self, on_event, say, url: str = PUMPPORTAL_URL):
        self.on_event = on_event
        self.say = say
        self.url = url
        self.connected = False
        self.bytes_in = 0
        self.events: dict[str, int] = {}
        self.last_event = 0.0
        self.odd_shapes = 0
        self._warned_shape = False

    def _normalize(self, msg: dict) -> dict | None:
        if msg.get("txType") != "create":
            return None                    # sub acks, migrations, etc.
        if msg.get("pool") not in (None, "pump"):
            return None                    # other launchpads share the stream
        mint = msg.get("mint")
        curve = msg.get("bondingCurveKey")
        creator = msg.get("traderPublicKey")
        if mint and creator and not curve:
            try:                           # thin creates: curve is a PDA of
                from .launch import curve_address     # the mint — derive it
                curve = curve_address(mint)
            except Exception:
                curve = None
        if not (mint and curve and creator):
            self.odd_shapes += 1
            if not self._warned_shape:     # one sample, not a firehose of them
                self._warned_shape = True
                self.say(f"🛰 pumpportal create missing fields: "
                         f"keys={sorted(msg)}")
            return None
        return {"kind": "create", "mint": mint, "creator": creator,
                "curve": curve, "symbol": msg.get("symbol") or "",
                "dev_buy_sol": float(msg.get("solAmount") or 0.0),
                "mayhem": bool(msg.get("is_mayhem_mode"))}

    def stats(self) -> dict:
        return {"source": self.name, "bytes_in": self.bytes_in,
                "events": dict(self.events), "odd_shapes": self.odd_shapes,
                "last_event_age_s": (round(time.time() - self.last_event, 1)
                                     if self.last_event else None)}

    async def run(self, stop: asyncio.Event):
        try:
            import websockets
        except ImportError:
            self.say("🛰 websockets not installed — pumpportal feed off")
            return
        import json
        meter = asyncio.create_task(_meter(self, stop))
        backoff = 1.0
        try:
            while not stop.is_set():
                try:
                    async with websockets.connect(
                            self.url, ping_interval=20, ping_timeout=60,
                            close_timeout=5, max_size=2 ** 20,
                            open_timeout=15) as ws:
                        self.connected = True
                        await ws.send(json.dumps(
                            {"method": "subscribeNewToken"}))
                        self.say("🛰 pumpportal creates feed up")
                        async for raw in ws:
                            if stop.is_set():
                                return
                            self.bytes_in += len(raw)
                            try:
                                msg = json.loads(raw)
                            except ValueError:
                                continue
                            ev = self._normalize(msg)
                            if ev is None:
                                continue
                            self.events["create"] = (
                                self.events.get("create", 0) + 1)
                            self.last_event = time.time()
                            self.on_event(ev)
                            backoff = 1.0
                except Exception as e:
                    if not stop.is_set():
                        self.say(f"🛰 pumpportal dropped ({type(e).__name__}),"
                                 f" retry in {backoff:.0f}s")
                self.connected = False
                if stop.is_set():
                    return
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                    return
                except asyncio.TimeoutError:
                    backoff = min(backoff * 2, 60.0)
        finally:
            meter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await meter


class HeliusFirehose:
    """Pump.fun creates + trades via Helius logsSubscribe program mentions.

    Heavy by construction: logsSubscribe can't filter below program level,
    so every pump.fun transaction streams in and most is discarded AFTER
    being paid for. This seam exists so that transport can be replaced.
    """
    name = "helius-wss"

    def __init__(self, rpc_url: str, program: str, on_event, say):
        from .launch import decode_create_logs, parse_trade_event
        self._decode_create = decode_create_logs
        self._parse_trade = parse_trade_event
        self.on_event = on_event
        self.say = say
        self.events: dict[str, int] = {}
        self.last_event = 0.0
        self.ws = WsFeed(rpc_url, lambda *_: None, say, max_subs=2,
                         logs_cb=self._on_logs)
        self.ws.want(program)

    # ------------------------------------------------ normalization

    def _on_logs(self, _addr: str, sig: str, logs: list[str]):
        if any("Instruction: Create" in ln for ln in logs):
            ev = self._decode_create(logs)
            self._emit({"kind": "create", **ev} if ev
                       else {"kind": "create_sig", "sig": sig})
            return
        for ln in logs:
            if not ln.startswith("Program data: "):
                continue
            try:
                raw = base64.b64decode(ln[14:])
            except Exception:
                continue
            tr = self._parse_trade(raw)
            if tr:
                self._emit({"kind": "trade", **tr})

    def _emit(self, ev: dict):
        self.events[ev["kind"]] = self.events.get(ev["kind"], 0) + 1
        self.last_event = time.time()
        self.on_event(ev)

    # ------------------------------------------------ health & billing

    @property
    def connected(self) -> bool:
        return self.ws.connected

    @property
    def bytes_in(self) -> int:
        return self.ws.bytes_in

    def stats(self) -> dict:
        return {"source": self.name, "bytes_in": self.bytes_in,
                "events": dict(self.events),
                "last_event_age_s": (round(time.time() - self.last_event, 1)
                                     if self.last_event else None)}

    async def run(self, stop: asyncio.Event):
        meter = asyncio.create_task(_meter(self, stop))
        try:
            await self.ws.run(stop)
        finally:
            meter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await meter
