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
        # sensor-tier getTransaction budget (tracker.sensor_tx_per_day):
        # watch-only wallets (priority >= 50: own-ws sensors + 500-strong
        # watch tier) drive ~7.5k audited tx fetches/day; copy tiers
        # (priority < 50) are never capped. Day spend survives restarts
        # (governor doctrine).
        import os
        self._sensor_spent_path = os.path.join(
            getattr(cfg, "data_dir", "data"), "sensor-fetch-spent.json")
        self._sensor_day: int | None = None
        self._sensor_count = 0
        self._sensor_persisted = 0.0
        # overflow ladder (tracker.sensor_ladder, [] = off): once the paid
        # ration is spent, sensor-tier fetches ride idle free keys instead
        # of dropping; every rung is its own restart-proof day governor
        from .sensorladder import SensorLadder
        self.ladder = SensorLadder(cfg)
        # per-wallet fairness (tracker.sensor_wallet_tx_per_day, 0 = off):
        # the top-20 bot wallets are 57% of sensor demand — one daily map
        # caps any single wallet so the gluttons can't drink the ladder
        self._wallet_spent_path = os.path.join(
            getattr(cfg, "data_dir", "data"), "sensor-wallet-spent.json")
        self._wallet_day: int | None = None
        self._wallet_counts: dict[str, int] = {}
        self._wallet_persisted = 0.0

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

    # ------------------------------------------------ sensor fetch budget

    def _sensor_allowance(self, now: float | None = None) -> float:
        """Fetches spendable so far today: hourly pro-rata through the UTC
        day with a one-hour headstart (the governors' shared ration shape),
        so bursts shed instead of the tail hours going dark."""
        per_day = int(getattr(self.cfg.tracker, "sensor_tx_per_day", 0) or 0)
        g = time.gmtime(time.time() if now is None else now)
        utc_s = g.tm_hour * 3600 + g.tm_min * 60 + g.tm_sec
        return per_day * min(1.0, (utc_s + 3600) / 86400.0)

    def _sensor_fetch_ok(self, wallet: str, now: float | None = None) -> bool:
        """Charge one tx fetch to the sensor budget; False = over ration.

        Unknown wallets default to priority 0 (copy tier) — the cap must
        fail OPEN for anything that can move money."""
        per_day = int(getattr(self.cfg.tracker, "sensor_tx_per_day", 0) or 0)
        if per_day <= 0 or self.priorities.get(wallet, 0) < 50:
            return True
        import json
        import os
        t = time.time() if now is None else now
        day = time.gmtime(t).tm_yday
        if day != self._sensor_day:
            self._sensor_day = day
            self._sensor_count = 0
            try:                       # restart carry: never refund the day
                with open(self._sensor_spent_path, encoding="utf-8") as fh:
                    row = json.load(fh)
                if int(row.get("day", -1)) == day:
                    self._sensor_count = int(row.get("calls", 0) or 0)
            except (OSError, ValueError, KeyError):
                pass
        if self._sensor_count >= self._sensor_allowance(now):
            return False
        self._sensor_count += 1
        if t - self._sensor_persisted >= 30:
            self._sensor_persisted = t
            try:
                tmp = self._sensor_spent_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"day": day, "calls": self._sensor_count}, fh)
                os.replace(tmp, self._sensor_spent_path)
            except OSError:
                pass
        return True

    def _sensor_wallet_ok(self, wallet: str, now: float | None = None) -> bool:
        """Per-wallet fairness inside the sensor tier: charge one fetch
        attempt to the wallet's daily count; False = this wallet is over
        tracker.sensor_wallet_tx_per_day. Copy tiers and unknown wallets
        fail OPEN, same as the tier cap. One map, pruned at day roll."""
        per_day = int(getattr(self.cfg.tracker,
                              "sensor_wallet_tx_per_day", 0) or 0)
        if per_day <= 0 or self.priorities.get(wallet, 0) < 50:
            return True
        import json
        import os
        t = time.time() if now is None else now
        day = time.gmtime(t).tm_yday
        if day != self._wallet_day:
            self._wallet_day = day
            self._wallet_counts = {}
            try:                   # restart carry: never refund the day
                with open(self._wallet_spent_path, encoding="utf-8") as fh:
                    row = json.load(fh)
                if int(row.get("day", -1)) == day:
                    self._wallet_counts = {
                        str(w): int(n) for w, n in
                        (row.get("wallets") or {}).items()}
            except (OSError, ValueError, KeyError):
                pass
        if self._wallet_counts.get(wallet, 0) >= per_day:
            return False
        self._wallet_counts[wallet] = self._wallet_counts.get(wallet, 0) + 1
        if t - self._wallet_persisted >= 30:
            self._wallet_persisted = t
            try:
                tmp = self._wallet_spent_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"day": day, "wallets": self._wallet_counts}, fh)
                os.replace(tmp, self._wallet_spent_path)
            except OSError:
                pass
        return True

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
        if not self._sensor_wallet_ok(wallet):
            # sensor-tier glutton over its personal ration: dropped before
            # any budget (paid or ladder) is spent on it
            self.audit.write(
                "ingest", "drop",
                wallet=wallet,
                decision="drop",
                reason="sensor-wallet-cap",
                evidence={"sig": sig,
                          "count": self._wallet_counts.get(wallet, 0)},
            )
            return []
        rpc, rung = self.rpc, None
        if not self._sensor_fetch_ok(wallet):
            # watch-only tier over the paid ration: overflow rides the
            # free-key ladder; only when THAT is spent too does the
            # legacy drop happen — sig stays marked seen so the poll
            # sweep doesn't spend the same fetch later (that IS the
            # saving)
            rung = self.ladder.pick()
            if rung is None:
                self.audit.write(
                    "ingest", "drop",
                    wallet=wallet,
                    decision="drop",
                    reason="sensor-fetch-cap",
                    evidence={"sig": sig, "count": self._sensor_count,
                              "ladder": ("spent" if self.ladder.enabled
                                         else "off")},
                )
                return []
            rpc = rung.rpc
        tx = await rpc.transaction(sig)
        if tx is None:                             # confirmed-commitment lag
            await asyncio.sleep(1.2)
            tx = await rpc.transaction(sig)
        if rung is not None:
            rung.note_result(tx is not None)       # dead keys get benched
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

    def poll_pace(self, n_wallets: int, ws_live: bool) -> float:
        """Seconds between sweep polls. The floor binds once the roster is
        bigger than interval/floor wallets (608 tracked as of 2026-07-28:
        180/608 << floor, so the floor IS the sweep rate — 1.2s = 72k
        getSignaturesForAddress/day). tracker.poll_floor_s raises it; the
        WS feed is realtime and this sweep only catches its misses."""
        interval = float(self.cfg.tracker.fallback_poll_s if ws_live
                         else self.cfg.tracker.poll_interval_s)
        floor = float(getattr(self.cfg.tracker, "poll_floor_s", 1.2) or 1.2)
        return max(interval / max(n_wallets, 1), floor)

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
                per = self.poll_pace(len(wallets), ws_live)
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


async def _cache_serve(rpc: Rpc, cache, addr: str, horizon: float,
                       max_swaps: int, solp: float,
                       tx_chunk_size: int) -> list[WalletEvent] | None:
    """Serve a wallet's history from the event cache after a cheap top-up.

    None = cache can't serve (never walked, window deeper than coverage,
    or too much new activity since the cursor) — caller does the cold walk,
    which itself repopulates the cache.
    """
    from .walletcache import FRESH_SIG_PAGE
    cur = cache.cursor(addr)
    if cur is None:
        return None
    newest_sig, _newest_ts, floor_ts = cur
    if floor_ts > horizon:
        return None                    # caller wants deeper than we covered
    sigs = await rpc.signatures(addr, limit=FRESH_SIG_PAGE)
    fresh: list[dict] = []
    found = not newest_sig             # empty-history cursor: all rows fresh
    if newest_sig:
        for row in sigs:
            if row.get("signature") == newest_sig:
                found = True
                break
            fresh.append(row)
    else:
        fresh = list(sigs)
    if not found:
        return None                    # >1 page of new activity: cold rewalk
    good = [r["signature"] for r in fresh if r.get("err") is None]
    if good:
        txs = await transactions_for_signatures(rpc, good,
                                                chunk_size=tx_chunk_size)
        if any(tx is None for tx in txs):
            return None    # transient fetch miss: don't advance the cursor
                           # past a tx we never parsed — cold walk recovers
        for sig, tx in zip(good, txs):
            cache.add_events(addr, sig, parse_swaps(tx, addr, solp))
    if sigs:
        cache.set_cursor(addr, sigs[0].get("signature") or newest_sig,
                         float(sigs[0].get("blockTime") or 0), floor_ts)
    cache.hits += 1
    return cache.read_events(addr, horizon, max_swaps)


async def wallet_history(rpc: Rpc, addr: str, max_swaps: int = 20,
                         max_tx: int = 30,
                         max_age_s: float = HISTORY_MAX_AGE_S,
                         tx_chunk_size: int = 20,
                         cache=None,
                         ) -> list[WalletEvent]:
    """Recent swaps for one wallet (powers the `wallet` command and the scout).

    Pages signatures newest-first, skips failed txs without fetching them,
    stops at max_swaps swaps / max_tx fetches / the lookback horizon
    (default 3 days: recent form. Position graders pass ~30 days: a slow
    wallet's round-trips simply don't exist on a scalper's ruler).

    With a WalletCache, a previously-walked wallet is served from cache
    after one cheap signatures call (chain history is immutable); cold
    walks record events + coverage so the next call is warm.
    """
    solp = await S.sol_price()
    horizon = time.time() - max_age_s
    if cache is not None:
        served = await _cache_serve(rpc, cache, addr, horizon, max_swaps,
                                    solp, tx_chunk_size)
        if served is not None:
            return served
    from .walletcache import Recorder
    rec = Recorder(cache, addr)
    out: list[WalletEvent] = []

    def done(reached_horizon: bool) -> list[WalletEvent]:
        rec.commit(horizon, reached_horizon)
        return out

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
                sigs_ = (item.get("transaction") or {}).get("signatures") or []
                sig = sigs_[0] if sigs_ else "?"
                bt = float(item.get("blockTime") or 0)
                rec.note_sig(sig, bt)
                if bt < horizon:
                    return done(True)
                rec.note_covered(bt)
                taken += 1
                evs = parse_swaps(item, addr, solp)
                rec.add(sig, evs)
                for e in evs:
                    if e["sol_amount"] >= 0.02:
                        out.append(WalletEvent(wallet=addr, sig=sig, **e))
                        if len(out) >= max_swaps:
                            return done(False)
                if taken >= max_tx:
                    return done(False)
            if not token or not items:
                rec.hit_bottom = True
                return done(False)
        if page_ok:
            return done(False)            # partial fast result beats rewalking
    before: str | None = None
    fetched = 0
    while len(out) < max_swaps and fetched < max_tx:
        sigs = await rpc.signatures(addr, limit=50, before=before)
        if not sigs:
            if before is None:
                rec.hit_bottom = True     # empty history (or dead RPC — the
                                          # cache self-heals on the next call)
            break
        todo: list[str] = []
        reached = False
        capped = False
        for row in sigs:
            before = row["signature"]
            bt = float(row.get("blockTime") or 0)
            rec.note_sig(row["signature"], bt)
            if bt < horizon:
                reached = True
                break
            if fetched >= max_tx or len(out) >= max_swaps:
                capped = True
                break
            if row.get("err") is not None:
                rec.note_covered(bt)   # failed tx = provably no events
                continue
            rec.note_covered(bt)
            todo.append(row["signature"])
            fetched += 1
        txs = await transactions_for_signatures(
            rpc, todo, chunk_size=tx_chunk_size)
        for sig, tx in zip(todo, txs):
            evs = parse_swaps(tx, addr, solp)
            rec.add(sig, evs)
            for e in evs:
                if e["sol_amount"] >= 0.02:            # drop dust spam
                    out.append(WalletEvent(wallet=addr, sig=sig, **e))
                    if len(out) >= max_swaps:
                        return done(reached)
        if reached:
            return done(True)
        if capped:
            return done(False)
        if len(sigs) < 50:
            rec.hit_bottom = True
            break
    return done(rec.hit_bottom)
