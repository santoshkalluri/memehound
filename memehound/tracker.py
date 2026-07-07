"""Wallet tracker: turns raw transactions into WalletEvents.

Two intake paths share one dedupe set and one processing pipeline:
  fast path — WebSocket notifications land in a queue, workers fetch+parse
  safe path — polling sweeps each wallet (relaxed cadence while WS is live)

First sighting of a wallet only sets the cursor — history is never replayed
into the copy engine, so restarts can't trigger stale trades.
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict, deque

from . import sources as S
from .audit import NullAudit
from .models import WalletEvent
from .rpc import Rpc, parse_swaps

FEED_MAX = 200
SEEN_MAX = 800
WORKERS = 2
HISTORY_MAX_AGE_S = 3 * 24 * 3600  # grading looks at recent form, not ancient glory


async def transactions_for_signatures(rpc: Rpc, sigs: list[str],
                                      chunk_size: int = 20) -> list:
    if not sigs:
        return []
    batch = getattr(rpc, "transactions", None)
    if callable(batch):
        try:
            return await batch(sigs, chunk_size=chunk_size)
        except TypeError:
            return await batch(sigs)
    return await asyncio.gather(*(rpc.transaction(sig) for sig in sigs))


class Tracker:
    def __init__(self, cfg, rpc: Rpc, audit=None):
        self.cfg = cfg
        self.rpc = rpc
        self.audit = audit or NullAudit()
        self.wallets: dict[str, str] = {}      # addr -> label ("scout:A …" / "manual")
        self.priorities: dict[str, int] = {}   # lower = subscribed first
        self.cursor: dict[str, str] = {}       # addr -> newest seen signature
        self.feed: list[WalletEvent] = []
        self.listeners: list = []              # async or sync callbacks(event)
        self.polls = 0
        self.ws = None                         # WsFeed, set by the app when enabled
        self.hold_check = lambda mint: False   # app wires: "do we hold this?"
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.sigq: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._burst: dict[str, deque] = {}     # wallet -> recent enqueue times

    # ------------------------------------------------------------ membership

    def track(self, addr: str, label: str = "manual", priority: int = 100):
        self.wallets[addr] = label
        self.priorities[addr] = priority
        if self.ws is not None:
            self.ws.want(addr, priority=priority)

    def untrack(self, addr: str):
        self.wallets.pop(addr, None)
        self.priorities.pop(addr, None)
        self.cursor.pop(addr, None)
        if self.ws is not None:
            self.ws.unwant(addr)      # topup loop unsubscribes on its next pass

    # ------------------------------------------------------------ pipeline

    def _mark_seen(self, sig: str) -> bool:
        """True if sig was already processed."""
        if sig in self.seen:
            return True
        self.seen[sig] = None
        while len(self.seen) > SEEN_MAX:
            self.seen.popitem(last=False)
        return False

    def enqueue_sig(self, wallet: str, sig: str):
        """Non-blocking intake for the WebSocket feed.

        Flood guard: a hyperactive wallet (MEV bot doing 4 tx/s) must not
        monopolize the rate-limited fetch workers — past 12 sigs/min it is
        demoted to polling pace and everyone else stays realtime.
        """
        if sig in self.seen or wallet not in self.wallets:
            return
        now = time.monotonic()
        burst = self._burst.setdefault(wallet, deque(maxlen=12))
        if len(burst) == burst.maxlen and now - burst[0] < 60:
            self.audit.write(
                "ingest", "drop",
                wallet=wallet,
                decision="drop",
                reason="wallet-burst-guard",
                evidence={"sig": sig, "window_s": 60,
                          "max_sigs": burst.maxlen},
            )
            return
        burst.append(now)
        try:
            self.sigq.put_nowait((wallet, sig))
        except asyncio.QueueFull:
            self.audit.write(
                "ingest", "drop",
                wallet=wallet,
                decision="drop",
                reason="signature-queue-full",
                evidence={"sig": sig},
            )
            pass                                   # polling will catch it

    async def _emit(self, ev: WalletEvent):
        self.feed.append(ev)
        del self.feed[:-FEED_MAX]
        for cb in self.listeners:
            res = cb(ev)
            if asyncio.iscoroutine(res):
                await res

    async def process_sig(self, wallet: str, sig: str) -> list[WalletEvent]:
        """Fetch one tx, parse the wallet's swaps, emit events past the dust bar."""
        if self._mark_seen(sig):
            return []
        tx = await self.rpc.transaction(sig)
        if tx is None:                             # confirmed-commitment lag
            await asyncio.sleep(1.2)
            tx = await self.rpc.transaction(sig)
        if tx is None:
            # transient fetch failure: release the claim so polling retries,
            # otherwise the event is lost forever
            self.seen.pop(sig, None)
            self.audit.write(
                "ingest", "miss",
                wallet=wallet,
                decision="retry-later",
                reason="transaction-fetch-miss",
                evidence={"sig": sig},
            )
            return []
        solp = await S.sol_price()
        min_sol = self.cfg.tracker.min_sol_amount
        events = []
        for e in parse_swaps(tx, wallet, solp):
            # exits are often sliced small, and exits of mints we HOLD matter
            # at any size — the dust bar is asymmetric on purpose
            bar = min_sol * (0.4 if e["side"] == "SELL" else 1.0)
            if (e["sol_amount"] >= bar
                    or (e["side"] == "SELL" and self.hold_check(e["mint"]))):
                events.append(WalletEvent(wallet=wallet, sig=sig, **e))
            else:
                self.audit.write(
                    "ingest", "drop",
                    wallet=wallet,
                    mint=e["mint"],
                    decision="drop",
                    reason="dust-filter",
                    evidence={"sig": sig, "side": e["side"],
                              "sol_amount": e["sol_amount"],
                              "min_sol": bar},
                )
        for ev in events:
            await self._emit(ev)
        return events

    async def _worker(self, stop: asyncio.Event):
        while not stop.is_set():
            try:
                wallet, sig = await asyncio.wait_for(self.sigq.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            try:
                await self.process_sig(wallet, sig)
            except Exception:
                pass

    # ------------------------------------------------------------ polling

    async def poll_wallet(self, addr: str) -> list[WalletEvent]:
        sigs = await self.rpc.signatures(addr, limit=25)
        if not sigs:
            return []
        last = self.cursor.get(addr)
        self.cursor[addr] = sigs[0]["signature"]
        if last is None:
            return []
        fresh = []
        for row in sigs:
            if row["signature"] == last:
                break
            if row.get("err") is None and row["signature"] not in self.seen:
                fresh.append(row["signature"])
        events: list[WalletEvent] = []
        # keep the OLDEST of a burst: the leader's first entry is the copy
        # signal that matters; the tail of the pump is noise
        for sig in reversed(fresh[-self.cfg.tracker.max_tx_per_poll:]):
            events += await self.process_sig(addr, sig)
        return events

    async def run(self, stop: asyncio.Event):
        """Workers for the fast path + a round-robin polling sweep. The sweep
        relaxes to fallback cadence while the WebSocket is healthy."""
        workers = [asyncio.create_task(self._worker(stop))
                   for _ in range(WORKERS)]
        try:
            while not stop.is_set():
                wallets = list(self.wallets)
                if not wallets:
                    await asyncio.sleep(2)
                    continue
                ws_live = self.ws is not None and self.ws.connected
                interval = float(self.cfg.tracker.fallback_poll_s if ws_live
                                 else self.cfg.tracker.poll_interval_s)
                per = max(interval / len(wallets), 1.2)
                for addr in wallets:
                    if stop.is_set():
                        return
                    try:
                        await self.poll_wallet(addr)
                    except Exception:
                        pass                       # one bad wallet never kills the loop
                    self.polls += 1
                    await asyncio.sleep(per)
        finally:
            for w in workers:
                w.cancel()


async def wallet_history(rpc: Rpc, addr: str, max_swaps: int = 20,
                         max_tx: int = 30,
                         max_age_s: float = HISTORY_MAX_AGE_S,
                         tx_chunk_size: int = 20,
                         ) -> list[WalletEvent]:
    """Recent swaps for one wallet (powers the `wallet` command and the scout).

    Pages signatures newest-first, skips failed txs without fetching them,
    stops at max_swaps swaps / max_tx fetches / the lookback horizon
    (default 3 days: recent form. Position graders pass ~30 days: a slow
    wallet's round-trips simply don't exist on a scalper's ruler).
    """
    solp = await S.sol_price()
    horizon = time.time() - max_age_s
    out: list[WalletEvent] = []
    # fast path (Helius keys): full txs newest-first, paginated until the
    # horizon/depth caps — matches the classic walk's coverage instead of
    # truncating deep-history graders at 100 txs (audit finding #7). Any
    # first-page failure (other providers, public RPC) falls through to
    # the classic path below.
    fast = getattr(rpc, "transactions_for_address", None)
    if fast is not None:
        token = None
        taken = 0
        page_ok = False
        while taken < max_tx:
            items, token = await fast(addr, limit=min(max_tx - taken, 100),
                                      pagination_token=token)
            if items is None:
                break                     # endpoint unavailable / errored
            page_ok = True
            for item in items:
                if float(item.get("blockTime") or 0) < horizon:
                    return out
                taken += 1
                sigs_ = (item.get("transaction") or {}).get("signatures") or []
                for e in parse_swaps(item, addr, solp):
                    if e["sol_amount"] >= 0.02:
                        out.append(WalletEvent(wallet=addr,
                                               sig=sigs_[0] if sigs_ else "?",
                                               **e))
                        if len(out) >= max_swaps:
                            return out
                if taken >= max_tx:
                    return out
            if not token or not items:
                return out
        if page_ok:
            return out                    # partial fast result beats rewalking
    before: str | None = None
    fetched = 0
    while len(out) < max_swaps and fetched < max_tx:
        sigs = await rpc.signatures(addr, limit=50, before=before)
        if not sigs:
            break
        todo: list[str] = []
        for row in sigs:
            before = row["signature"]
            if float(row.get("blockTime") or 0) < horizon:
                break
            if fetched >= max_tx or len(out) >= max_swaps:
                break
            if row.get("err") is not None:
                continue
            todo.append(row["signature"])
            fetched += 1
        txs = await transactions_for_signatures(
            rpc, todo, chunk_size=tx_chunk_size)
        for sig, tx in zip(todo, txs):
            for e in parse_swaps(tx, addr, solp):
                if e["sol_amount"] >= 0.02:            # drop dust spam
                    out.append(WalletEvent(wallet=addr, sig=sig, **e))
                    if len(out) >= max_swaps:
                        return out
        if before and sigs and float(sigs[-1].get("blockTime") or 0) < horizon:
            return out
        if len(sigs) < 50:
            break
    return out
