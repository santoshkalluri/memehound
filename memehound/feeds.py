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
from collections import deque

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


class HeliusMintTape:
    """Per-mint trade tape: logsSubscribe(mentions=[mint]) on the mints that
    deserve it, instead of the whole-program firehose that cost 26 GB/day.

    A daily byte budget governs spending: when today's stream crosses it,
    everything but the critical set (open positions) is shed until the UTC
    day rolls — the meter doesn't just report the invoice, it enforces it.
    """
    def __init__(self, rpc_url: str, on_event, say,
                 max_subs: int = 45, mb_per_day: float = 400.0,
                 spent_path: str | None = None, ration: str = "daily",
                 name: str | None = None):
        from .launch import parse_trade_event   # lazy: pulls solders
        self._parse_trade = parse_trade_event
        self.name = name or "helius-tape"
        self.on_event = on_event
        self.say = say
        self.mb_per_day = mb_per_day
        self.ration = str(ration or "daily")
        self.events: dict[str, int] = {}
        self.last_event = 0.0
        self.shedding = False
        self._day = None
        self._day_start_bytes = 0
        # the day-spend must survive restarts: 8 same-day restarts on
        # 2026-07-07 each granted a fresh daily budget and the cap never
        # actually bound. The carry file is the fix.
        self.spent_path = spent_path
        self._carry_mb = 0.0
        self._persisted = 0.0
        self.ws = WsFeed(rpc_url, lambda *_: None, say, max_subs=max_subs,
                         logs_cb=self._on_logs,
                         name=("tape feed" if self.name == "helius-tape"
                               else f"tape feed ({self.name})"))
        # gap lifecycle identity (category 1D): shard = this keyed feed.
        # Reporting stays inert until the app attaches ws.on_gap_* callbacks.
        self.ws.gap_feed = "tape"
        self.ws.gap_shard = self.name

    def _load_carry(self, day: int) -> float:
        if not self.spent_path:
            return 0.0
        try:
            import json
            with open(self.spent_path, encoding="utf-8") as fh:
                d = json.load(fh)
            return float(d["mb"]) if int(d.get("day", -1)) == day else 0.0
        except (OSError, ValueError, KeyError):
            return 0.0

    def _persist_spend(self, now: float):
        if not self.spent_path or now - self._persisted < 30:
            return
        self._persisted = now
        try:
            import json
            tmp = self.spent_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"day": self._day,
                           "mb": round(self.spent_today_mb(), 2)}, fh)
            import os
            os.replace(tmp, self.spent_path)
        except OSError:
            pass

    def _on_logs(self, _mint: str, sig: str, logs: list[str]):
        for ln in logs:
            if not ln.startswith("Program data: "):
                continue
            try:
                raw = base64.b64decode(ln[14:])
            except Exception:
                continue
            tr = self._parse_trade(raw)
            if tr:
                self.events["trade"] = self.events.get("trade", 0) + 1
                self.last_event = time.time()
                self.on_event({"kind": "trade", **tr})

    def spent_today_mb(self) -> float:
        day = time.gmtime().tm_yday
        if day != self._day:
            self._day = day
            self._day_start_bytes = self.ws.bytes_in
            self._carry_mb = self._load_carry(day)
        return (self._carry_mb
                + (self.ws.bytes_in - self._day_start_bytes) / 1e6)

    def allowed_mb(self, now: float | None = None) -> float:
        """Spendable so far. daily = the whole ration up front (legacy);
        hourly = pro-rata through the UTC day with a one-hour headstart, so
        the ration lasts all day instead of a 50-minute binge (2026-07-07:
        894MB streamed in the first hour, dark for the next 23)."""
        if self.ration != "hourly":
            return self.mb_per_day
        now = time.time() if now is None else now
        g = time.gmtime(now)
        utc_s = g.tm_hour * 3600 + g.tm_min * 60 + g.tm_sec
        return self.mb_per_day * min(1.0, (utc_s + 3600) / 86400.0)

    # hysteresis: once shedding, re-arm only when spend falls this far under
    # the accrued allowance. Without the band, spend rides the hourly pro-rata
    # line and sync toggles shed/re-arm every pass (243 flips/day measured) —
    # each re-arm resubscribing up to max_subs mints, burning the ration on
    # subscribe churn instead of trade data.
    REARM_FRAC = 0.9

    def sync(self, wanted: list[str], critical: set[str] = frozenset()):
        """Reconcile subscriptions to `wanted` (priority order, critical
        first); over budget, only the critical set stays subscribed."""
        allowed = self.allowed_mb()
        if self.shedding:
            allowed *= self.REARM_FRAC
        over = self.spent_today_mb() >= allowed
        self._persist_spend(time.time())
        if over != self.shedding:
            self.shedding = over
            label = "" if self.name == "helius-tape" else f" ({self.name})"
            if over:
                self.say(f"🌧 tape budget{label} spent — critical subs only "
                         + ("until the ration re-accrues"
                            if self.ration == "hourly" else "until UTC midnight"))
            else:
                self.say(f"☀ tape budget{label} re-armed — full "
                         "subscriptions resume")
        keep = ([m for m in wanted if m in critical] if over
                else wanted[: self.ws.max_subs])
        keepset = set(keep)
        for m in list(self.ws.wanted):
            if m not in keepset:
                self.ws.unwant(m)
        for m in keep:
            self.ws.want(m)

    @property
    def connected(self) -> bool:
        return self.ws.connected

    @property
    def bytes_in(self) -> int:
        return self.ws.bytes_in

    def stats(self) -> dict:
        return {"source": self.name, "bytes_in": self.bytes_in,
                "events": dict(self.events), "subs": len(self.ws.subscribed),
                "spent_today_mb": round(self.spent_today_mb(), 1),
                "allowed_mb": round(self.allowed_mb(), 1),
                "shedding": self.shedding}

    async def run(self, stop: asyncio.Event):
        meter = asyncio.create_task(_meter(self, stop))
        try:
            await self.ws.run(stop)
        finally:
            meter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await meter


class PoolFeedGovernor:
    """Daily byte budget for the pool feed (tick-level exit subscriptions) —
    the tape governor's sibling, for the last unbudgeted WSS consumer
    (measured 2026-07-28: 125 MB/h average over 93 logged hours ≈ 3,000
    MB/day ≈ 60k credits/day, bursts to 839 MB/h; the tape and wallet
    feeds were already governed).

    Wraps an existing feed (WsFeed or MirrorFeed — bytes_in meters the
    Helius primary only) instead of owning one. sync() reconciles the
    wanted set; over the hourly pro-rata ration only the critical set
    (REAL live positions) stays subscribed — paper/ghost pairs shed first
    and always, live exits never go blind. Day spend persists across
    restarts (governor doctrine since the 2026-07-07 burn: 8 same-day
    restarts each granted a fresh budget and the cap never bound)."""

    # hysteresis, same band as the tape: once shedding, re-arm only when
    # spend falls 10% under the accrued allowance — without it, spend rides
    # the pro-rata line and every sync flips shed/re-arm (243 flips/day
    # measured on the tape before its band).
    REARM_FRAC = 0.9

    def __init__(self, feed, mb_per_day: float, spent_path: str, say):
        self.feed = feed
        self.mb_per_day = float(mb_per_day)
        self.spent_path = spent_path
        self.say = say
        self.shedding = False
        self._day = None
        self._day_start_bytes = 0
        self._carry_mb = 0.0
        self._persisted = 0.0

    def _load_carry(self, day: int) -> float:
        if not self.spent_path:
            return 0.0
        try:
            import json
            with open(self.spent_path, encoding="utf-8") as fh:
                d = json.load(fh)
            return float(d["mb"]) if int(d.get("day", -1)) == day else 0.0
        except (OSError, ValueError, KeyError):
            return 0.0

    def _persist_spend(self, now: float):
        if not self.spent_path or now - self._persisted < 30:
            return
        self._persisted = now
        try:
            import json
            import os
            tmp = self.spent_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"day": self._day,
                           "mb": round(self.spent_today_mb(), 2)}, fh)
            os.replace(tmp, self.spent_path)
        except OSError:
            pass

    def spent_today_mb(self) -> float:
        day = time.gmtime().tm_yday
        if day != self._day:
            self._day = day
            self._day_start_bytes = self.feed.bytes_in
            self._carry_mb = self._load_carry(day)
        return (self._carry_mb
                + (self.feed.bytes_in - self._day_start_bytes) / 1e6)

    def allowed_mb(self, now: float | None = None) -> float:
        """Hourly pro-rata through the UTC day with a one-hour headstart
        (the tape's ration shape): the budget lasts all day instead of the
        burstiest hours draining it before the US session."""
        now = time.time() if now is None else now
        g = time.gmtime(now)
        utc_s = g.tm_hour * 3600 + g.tm_min * 60 + g.tm_sec
        return self.mb_per_day * min(1.0, (utc_s + 3600) / 86400.0)

    def sync(self, want: dict[str, str], critical: set[str],
             now: float | None = None,
             priority: dict[str, int] | None = None):
        """Reconcile subscriptions to `want` (pair -> mint); over budget,
        only the critical pairs (real open positions) stay subscribed.

        `priority` (pair -> rank, lower wins) is handed straight to the feed,
        which subscribes the best `max_subs` of what it wants. It is how the
        position tier outranks the bag tier INSIDE the feed as well as here:
        if the slots ever run short, the shortage lands on bags."""
        allowed = self.allowed_mb(now)
        if self.shedding:
            allowed *= self.REARM_FRAC
        over = self.spent_today_mb() >= allowed
        self._persist_spend(time.time() if now is None else now)
        if over != self.shedding:
            self.shedding = over
            if over:
                self.say("🌧 pool feed budget spent — live-position subs "
                         "only until the ration re-accrues")
            else:
                self.say("☀ pool feed budget re-armed — full pool "
                         "subscriptions resume")
        keep = set(p for p in want if p in critical) if over else set(want)
        for pair in list(self.feed.wanted):
            if pair not in keep:
                self.feed.unwant(pair)
        for pair in keep:
            self.feed.want(pair, **({"priority": priority[pair]}
                                    if priority and pair in priority else {}))


class TapeFleet:
    """N mint-tape feeds on separate keyed pools, one logical tape.

    Each feed keeps its own byte governor and spent file; the fleet shards
    the wanted mints across non-shedding feeds (sticky assignment — a mint
    stays on its feed so trades never double-count during a reshard) and
    presents the single-tape interface LaunchLane already speaks
    (.ws.want / .sync / .shedding / .stats / .run)."""

    name = "tape-fleet"

    def __init__(self, feeds: list):
        assert feeds, "fleet needs at least one feed"
        self.feeds = feeds
        self.ws = self                # LaunchLane calls tape.ws.want(mint)
        self._assigned: dict[str, object] = {}
        # category 1D (recovery.tape_migration): critical assignments leave
        # a DISCONNECTED shard when a connected one has room. Migration is
        # sticky — the mint stays on its living shard even after the old
        # one heals (flapping back would double-subscribe during the
        # reshard window and double-count trades) and moves again only when
        # its current shard dies. False = legacy: critical always primary.
        self.migrate_on_disconnect = False

    # -------------------------------------------------- tape interface
    @property
    def shedding(self) -> bool:
        return all(f.shedding for f in self.feeds)

    @property
    def connected(self) -> bool:
        return any(f.connected for f in self.feeds)

    @property
    def bytes_in(self) -> int:
        return sum(f.bytes_in for f in self.feeds)

    @property
    def wanted(self) -> set:
        out: set = set()
        for f in self.feeds:
            out |= set(f.ws.wanted)
        return out

    @property
    def max_subs(self) -> int:
        return sum(f.ws.max_subs for f in self.feeds)

    def _pick(self):
        """Feed for a new mint: non-shedding, most free slots."""
        live = [f for f in self.feeds if not f.shedding]
        if not live:
            return None
        return min(live, key=lambda f: len(f.ws.wanted) / max(1, f.ws.max_subs))

    def want(self, mint: str, priority: int = 100):
        f = self._assigned.get(mint)
        if f is None or f.shedding:
            f = self._pick()
        if f is None:
            return
        self._assigned[mint] = f
        f.ws.want(mint, priority=priority)

    def unwant(self, mint: str):
        f = self._assigned.pop(mint, None)
        if f is not None:
            f.ws.unwant(mint)

    def sync(self, wanted: list[str], critical: set = frozenset()):
        """Shard the priority-ordered wanted list. Critical mints ride the
        primary feed (its governor keeps them streaming even while over
        budget); the rest fill feeds by free capacity, sticky-first."""
        keep: dict[int, list[str]] = {id(f): [] for f in self.feeds}
        room: dict[int, int] = {id(f): f.ws.max_subs for f in self.feeds}
        primary = self.feeds[0]
        assigned: dict[str, object] = {}
        for mint in wanted:
            if mint in critical:
                feed = primary
                if self.migrate_on_disconnect:
                    feed = self._assigned.get(mint) or primary
                    if not feed.connected:
                        live = [f for f in self.feeds
                                if f.connected and not f.shedding
                                and room[id(f)] > 0]
                        if live:
                            feed = min(live, key=lambda f:
                                       (f.ws.max_subs - room[id(f)])
                                       / max(1, f.ws.max_subs))
                        # no living shard with room: the assignment stays
                        # where it is and shows as uncovered in health()
            else:
                feed = self._assigned.get(mint)
                if feed is None or feed.shedding or room[id(feed)] <= 0:
                    live = [f for f in self.feeds
                            if not f.shedding and room[id(f)] > 0]
                    if not live:
                        continue
                    feed = min(live, key=lambda f:
                               (f.ws.max_subs - room[id(f)]) / max(1, f.ws.max_subs))
            if room[id(feed)] <= 0 and mint not in critical:
                continue
            keep[id(feed)].append(mint)
            room[id(feed)] -= 1
            assigned[mint] = feed
        self._assigned = assigned
        for f in self.feeds:
            f.sync(keep[id(f)],
                   critical={m for m in keep[id(f)] if m in critical})

    def spent_today_mb(self) -> float:
        return sum(f.spent_today_mb() for f in self.feeds)

    # ------------------------------------------- per-shard truth (cat. 1D)
    # fleet-level any(connected) is the pinned legacy interface; these rows
    # exist so one healthy shard can never make a dead one look healthy.

    def coverage(self) -> dict[str, dict]:
        """mint -> {shard, connected}: which keyed feed carries each
        assignment and whether that feed is actually streaming."""
        return {mint: {"shard": feed.name, "connected": bool(feed.connected)}
                for mint, feed in self._assigned.items()}

    def uncovered(self) -> list[str]:
        """Assignments currently riding a disconnected shard — subscribed on
        paper, receiving nothing."""
        return sorted(mint for mint, feed in self._assigned.items()
                      if not feed.connected)

    def health(self) -> list[dict]:
        """One honest row per shard."""
        rows = []
        for feed in self.feeds:
            assigned = sum(1 for f in self._assigned.values() if f is feed)
            rows.append({
                "shard": feed.name,
                "connected": bool(feed.connected),
                "shedding": bool(feed.shedding),
                "wanted": len(feed.ws.wanted),
                "assigned": assigned,
                "uncovered": 0 if feed.connected else assigned,
            })
        return rows

    def stats(self) -> dict:
        return {"source": self.name,
                "bytes_in": self.bytes_in,
                "shedding": self.shedding,
                "shards_down": sum(1 for f in self.feeds if not f.connected),
                "uncovered": len(self.uncovered()),
                "spent_today_mb": round(self.spent_today_mb(), 1),
                "feeds": [f.stats() for f in self.feeds]}

    async def run(self, stop: asyncio.Event):
        await asyncio.gather(*(f.run(stop) for f in self.feeds))


class PumpPortalCreates:
    """Pump.fun events via PumpPortal's WebSocket — ONE connection (their
    hard limit), several subscriptions.

    Always on: free subscribeNewToken (creates). Opt-in on the same socket
    (research 2026-07-11, https://pumpportal.fun/data-api/real-time/):

      migrations      — free subscribeMigration; redundant graduation ear
                        beside the Helius mint tape (dedupe downstream).
      account_trades  — subscribeAccountTrade on the tracked-wallet roster,
                        a watch-only mirror of the Helius wallet WS. Events
                        arrive pre-parsed; we hand (wallet, sig) to
                        tracker.enqueue_sig, whose shared seen-set dedupes
                        against the on-chain feed. Bonding-curve trades are
                        free; PumpSwap trades are metered 0.01 SOL / 10k
                        events, so a daily EVENT cap + carry file governs it
                        (visible cap, not a silent drop). Needs an api key
                        AND a linked wallet holding >= 0.02 SOL — a refused
                        sub is logged and retried hourly, never a crash.

    Per-token trade subs stay off, on purpose: dollars a day at launch-tape
    volume; the tape comes from an RPC-side source or stays dark. ~20k
    creates/day at ~700B each is ~15 MB/day: free tier forever.
    """
    name = "pumpportal"

    # ≤5,000 addresses per subscribe message (documented limit); the roster
    # is ~60 wallets, the slice is a seatbelt, not a policy
    MAX_KEYS_PER_MSG = 5000
    REFUSAL_RETRY_S = 3600.0

    def __init__(self, on_event, say, url: str = PUMPPORTAL_URL,
                 api_key: str = "", migrations: bool = False,
                 account_trades: bool = False, roster=None,
                 roster_generation=None, enqueue_sig=None,
                 trade_events_per_day: int = 20000,
                 spent_path: str | None = None, roster_sync_s: float = 60.0,
                 audit=None):
        self.on_event = on_event
        self.say = say
        self.audit = audit             # P3: displaced births get a row
        self.foreign_displaced_total = 0
        self._displaced_said = 0.0
        self.url = url + (f"?api-key={api_key}" if api_key else "")
        self.has_key = bool(api_key)
        self.connected = False
        self.bytes_in = 0
        self.events: dict[str, int] = {}
        self.last_event = 0.0
        self.odd_shapes = 0
        self._warned_shape = False
        # foreign-launchpad births (bonk/moonshot/... on the same stream):
        # queued for radar nomination, never for the pump-only launch lane
        self._foreign_queue: deque = deque(maxlen=2000)
        self._foreign_seen: dict[str, float] = {}
        self.foreign_counts: dict[str, int] = {}   # venue -> today's births
        self._foreign_day = ""
        self._foreign_said = 0.0
        # ---- optional subscriptions (flags default OFF in config.py)
        self.migrations = bool(migrations)
        self.account_trades = bool(account_trades) and self.has_key
        if account_trades and not self.has_key:
            say("🛰 pumpportal account-trade mirror needs pumpportal_key — off")
        self._roster = roster or (lambda: set())
        self._roster_generation = roster_generation
        self._enqueue_sig = enqueue_sig
        self.roster_sync_s = max(5.0, float(roster_sync_s))
        # ---- account-trade budget governor (events/day, carry file)
        self.trade_events_per_day = int(trade_events_per_day)
        self.spent_path = spent_path
        self.trade_capped = False
        self.trade_refused_until = 0.0
        self._trade_subs: set[str] = set()   # wallets subscribed on THIS socket
        self._trade_generations: dict[str, int | None] = {}
        self._reconnect_requested = False
        self._day = None
        self.day_events = 0
        self.day_metered = 0       # PumpSwap-pool events: the 0.01 SOL/10k ones
        self.mirror_enqueued = 0
        self._persisted = 0.0
        # gap lifecycle (category 1D), the WsFeed shape: one gap per lost
        # established session, a generation per successful connect, and an
        # intentional stop creates no recovery obligation
        self.generation = 0
        self.on_gap_open = None      # cb(feed, shard, generation, boundary)
        self.on_gap_reconnected = None
        self._gap_open = False

    # ------------------------------------------------------- gap lifecycle

    def _emit_gap(self, callback, boundary: dict):
        if callback is None:
            return
        try:
            callback("pumpportal", "primary", self.generation, boundary)
        except Exception:
            pass                     # a listener bug never kills the feed

    def _note_connected(self):
        self.connected = True
        self.generation += 1
        if self._gap_open:
            self._gap_open = False
            self._emit_gap(self.on_gap_reconnected, {
                "reconnected_at": time.time(),
                "reconnected_mono": time.monotonic()})

    def _note_disconnected(self, intentional: bool):
        if self.connected and not intentional and not self._gap_open:
            self._gap_open = True
            self._emit_gap(self.on_gap_open, {
                "disconnected_at": time.time(),
                "disconnected_mono": time.monotonic(),
                "generation": self.generation})
        self.connected = False

    # ------------------------------------------- account-trade budget

    def _load_spent(self, day: int) -> tuple[int, int]:
        if not self.spent_path:
            return 0, 0
        try:
            import json
            with open(self.spent_path, encoding="utf-8") as fh:
                d = json.load(fh)
            if int(d.get("day", -1)) == day:
                return int(d.get("events", 0)), int(d.get("metered", 0))
        except (OSError, ValueError, KeyError):
            pass
        return 0, 0

    def _persist_spent(self, now: float):
        # same restart-survivor doctrine as the tape governor: 8 same-day
        # restarts on 2026-07-07 each granted a fresh budget until the
        # carry file existed
        if not self.spent_path or now - self._persisted < 30:
            return
        self._persisted = now
        try:
            import json
            import os
            tmp = self.spent_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"day": self._day, "events": self.day_events,
                           "metered": self.day_metered}, fh)
            os.replace(tmp, self.spent_path)
        except OSError:
            pass

    def _roll_day(self, now: float):
        day = time.gmtime(now).tm_yday
        if day == self._day:
            return
        first = self._day is None
        self._day = day
        self.day_events, self.day_metered = self._load_spent(day)
        if not first and self.trade_capped:
            self.say("☀ pumpportal account-trade budget re-armed — "
                     "mirror resubscribes")
        self.trade_capped = self.day_events >= self.trade_events_per_day > 0

    def _count_trade(self, metered: bool, now: float):
        self._roll_day(now)
        self.day_events += 1
        self.day_metered += int(metered)
        self._persist_spent(now)
        if (not self.trade_capped and self.trade_events_per_day > 0
                and self.day_events >= self.trade_events_per_day):
            self.trade_capped = True
            self.say(f"🌧 pumpportal account-trade budget "
                     f"({self.trade_events_per_day:,} events/day) spent — "
                     f"mirror unsubscribes until UTC midnight "
                     f"({self.day_metered:,} were metered PumpSwap events)")

    # ------------------------------------------- roster reconciliation

    def _wanted_trade_subs(self, now: float) -> set[str]:
        if (not self.account_trades or self.trade_capped
                or now < self.trade_refused_until):
            return set()
        return set(self._roster() or ())

    def _roster_msgs(self, now: float | None = None) -> list[dict]:
        """Control messages that reconcile the socket's account-trade subs
        to the tracked-wallet roster. ≤2 messages per pass — far inside the
        documented 200 subscribe msgs/s ceiling."""
        now = time.time() if now is None else now
        self._roll_day(now)
        if self._reconnect_requested:
            return []
        want = self._wanted_trade_subs(now)
        out: list[dict] = []
        changed = set()
        if self._roster_generation is not None:
            changed = {
                wallet for wallet in want & self._trade_subs
                if self._trade_generations.get(wallet)
                != self._roster_generation(wallet)}
        if changed:
            # PumpPortal notifications carry no subscription id or ack that
            # could prove which roster generation owned an in-flight frame.
            # Close this socket instead of relabeling old frames as the new
            # generation; the fresh connection subscribes current ownership.
            self._trade_subs.clear()
            self._trade_generations.clear()
            self._reconnect_requested = True
            return []
        add = sorted(want - self._trade_subs)[: self.MAX_KEYS_PER_MSG]
        drop = sorted(self._trade_subs - want)[: self.MAX_KEYS_PER_MSG]
        if drop:
            out.append({"method": "unsubscribeAccountTrade", "keys": drop})
        if add:
            out.append({"method": "subscribeAccountTrade", "keys": add})
        self._trade_subs = (self._trade_subs | set(add)) - set(drop)
        self._trade_subs.update(set(add) & set(drop))
        for wallet in drop:
            self._trade_generations.pop(wallet, None)
        for wallet in add:
            self._trade_generations[wallet] = (
                self._roster_generation(wallet)
                if self._roster_generation is not None else None)
        return out

    def _note_refusal(self, text: str) -> bool:
        """Server pushback on the account-trade sub (metered feature): the
        linked wallet 3cUE… holds < 0.02 SOL, so PumpPortal may refuse the
        subscription outright. Back off an hour, keep the free subs alive."""
        if not self.account_trades:
            return False
        low = text.lower()
        if not any(w in low for w in ("insufficient", "balance", "0.02",
                                      "payment", "unauthorized", "api key",
                                      "not authorized", "denied")):
            return False
        first = time.time() >= self.trade_refused_until
        self.trade_refused_until = time.time() + self.REFUSAL_RETRY_S
        self._trade_subs.clear()          # server holds no subs for us now
        self._trade_generations.clear()
        if first:
            self.say("🛰 pumpportal refused the account-trade sub "
                     f"({text[:120]}) — wallet likely under the 0.02 SOL "
                     "floor; mirror retries hourly, creates/migrations "
                     "unaffected")
        self.events["trade_sub_refused"] = (
            self.events.get("trade_sub_refused", 0) + 1)
        return True

    # ------------------------------------------- message dispatch

    def _handle(self, msg: dict, now: float | None = None):
        """Route one decoded frame. Sync + transport-free so tests exercise
        the seam without a socket (the ears doctrine)."""
        now = time.time() if now is None else now
        tx_type = msg.get("txType")
        if tx_type == "create":
            ev = self._normalize(msg)
            if ev is not None:
                self._emit("create", ev, now)
            return
        if tx_type == "migrate":
            if not self.migrations:
                return
            mint = msg.get("mint")
            if not mint:
                self.odd_shapes += 1
                return
            self._emit("migration", {"kind": "migration", "mint": mint,
                                     "pool": msg.get("pool") or "",
                                     "sig": msg.get("signature") or ""}, now)
            return
        if tx_type in ("buy", "sell"):
            self._on_account_trade(msg, now)
            return
        # acks / errors / unknown shapes: check for a trade-sub refusal
        text = " ".join(str(msg.get(k) or "") for k in ("message", "errors"))
        if text.strip():
            self._note_refusal(text)

    def _emit(self, kind: str, ev: dict, now: float):
        self.events[kind] = self.events.get(kind, 0) + 1
        self.last_event = now
        self.on_event(ev)

    def _on_account_trade(self, msg: dict, now: float):
        wallet = msg.get("traderPublicKey")
        sig = msg.get("signature")
        if not (self.account_trades and wallet and sig):
            self.odd_shapes += int(bool(self.account_trades))
            return
        # bonding-curve trades are free; anything routed through a
        # post-migration pool (pump-amm/PumpSwap) is the metered kind
        metered = str(msg.get("pool") or "pump") != "pump"
        self.events["account_trade"] = self.events.get("account_trade", 0) + 1
        self.last_event = now
        self._count_trade(metered, now)
        if self.trade_capped or self._enqueue_sig is None:
            return                      # counted (visible in stats), not fed
        if wallet in (self._roster() or ()):   # watch-only mirror: roster only
            generation = self._trade_generations.get(wallet)
            if (self._roster_generation is not None
                    and wallet not in self._trade_generations):
                return
            self.mirror_enqueued += 1
            if self._roster_generation is None:
                self._enqueue_sig(wallet, sig)
            else:
                self._enqueue_sig(wallet, sig, generation)

    def _normalize(self, msg: dict) -> dict | None:
        if msg.get("txType") != "create":
            return None                    # sub acks, migrations, etc.
        if msg.get("pool") not in (None, "pump"):
            # other launchpads share the free stream. Their curve mechanics
            # aren't ours (no launch-lane watch), but throwing the BIRTH
            # away made a growing slice of the market invisible (EVE 35x /
            # HOOD / poopfart, 2026-07-22): queue the mint for the radar.
            self._note_foreign(msg)
            return None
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

    def _note_foreign(self, msg: dict):
        mint = msg.get("mint")
        if not mint:
            return
        now = time.time()
        day = time.strftime("%F", time.localtime(now))
        if day != self._foreign_day:
            self._foreign_day = day
            self.foreign_counts = {}
        venue = str(msg.get("pool") or "other")[:16]
        self.foreign_counts[venue] = self.foreign_counts.get(venue, 0) + 1
        if now - self._foreign_seen.get(mint, 0.0) < 6 * 3600:
            return
        self._foreign_seen[mint] = now
        if len(self._foreign_seen) > 20000:
            cutoff = now - 6 * 3600
            self._foreign_seen = {m: t for m, t in self._foreign_seen.items()
                                  if t > cutoff}
        if len(self._foreign_queue) == self._foreign_queue.maxlen:
            # P3 (2026-09-10): the bounded buffer is about to displace its
            # oldest birth (the scanner's drain has not kept up — a locked
            # inbox, a long stall): never in silence — one row per coin
            # and a counter, so "lost" is always a number with names
            old_mint, old_venue = self._foreign_queue[0]
            self.foreign_displaced_total += 1
            if self.audit is not None:
                self.audit.write(
                    "ingest", "foreign-birth", mint=old_mint,
                    decision="drop", reason="producer-buffer-full",
                    evidence={"venue": old_venue,
                              "limit": self._foreign_queue.maxlen,
                              "displaced_total":
                                  self.foreign_displaced_total})
            if now - self._displaced_said >= 3600:
                self._displaced_said = now
                self.say(f"⚠ foreign-birth buffer full: "
                         f"{self.foreign_displaced_total} births displaced "
                         "so far (drain not keeping up)")
        self._foreign_queue.append((mint, venue))
        if now - self._foreign_said >= 3600:      # 1 count line per hour
            self._foreign_said = now
            total = sum(self.foreign_counts.values())
            top = sorted(self.foreign_counts.items(),
                         key=lambda kv: -kv[1])[:4]
            detail = ", ".join(f"{v} {n}" for v, n in top)
            self.say(f"🌍 foreign-launchpad births today: {total} ({detail})")

    def drain_foreign(self, limit: int = 40) -> list[tuple[str, str]]:
        """(mint, venue) births for scanner discovery — drained once each."""
        out = []
        while self._foreign_queue and len(out) < limit:
            out.append(self._foreign_queue.popleft())
        return out

    def stats(self) -> dict:
        out = {"source": self.name, "bytes_in": self.bytes_in,
               "events": dict(self.events), "odd_shapes": self.odd_shapes,
               "foreign_births": dict(self.foreign_counts),
               "foreign_displaced_total": self.foreign_displaced_total,
               "last_event_age_s": (round(time.time() - self.last_event, 1)
                                    if self.last_event else None)}
        if self.account_trades:
            out["mirror"] = {
                "subs": len(self._trade_subs),
                "enqueued": self.mirror_enqueued,
                "day_events": self.day_events,
                "day_metered": self.day_metered,
                "cap": self.trade_events_per_day,
                "capped": self.trade_capped,
                "refused_for_s": max(0.0, round(
                    self.trade_refused_until - time.time(), 0)),
            }
        return out

    async def _recv(self, ws, stop: asyncio.Event):
        import json
        async for raw in ws:
            if stop.is_set():
                return
            self.bytes_in += len(raw)
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if isinstance(msg, dict):
                self._handle(msg)

    async def _control(self, ws, stop: asyncio.Event):
        """Keep account-trade subs reconciled to the roster while the
        socket lives (new/demoted wallets, budget cap, refusal backoff)."""
        import json
        while not stop.is_set():
            messages = self._roster_msgs()
            if self._reconnect_requested:
                return
            for m in messages:
                await ws.send(json.dumps(m))
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.roster_sync_s)
                return
            except asyncio.TimeoutError:
                pass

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
                        self._note_connected()
                        self._trade_subs.clear()   # fresh socket, no subs yet
                        self._trade_generations.clear()
                        self._reconnect_requested = False
                        await ws.send(json.dumps(
                            {"method": "subscribeNewToken"}))
                        if self.migrations:
                            await ws.send(json.dumps(
                                {"method": "subscribeMigration"}))
                        subs = ["creates"] + (["migrations"] * self.migrations
                                              ) + (["acct-trades"]
                                                   * self.account_trades)
                        self.say(f"🛰 pumpportal feed up ({'+'.join(subs)})")
                        backoff = 1.0
                        recv = asyncio.create_task(self._recv(ws, stop))
                        ctrl = asyncio.create_task(self._control(ws, stop))
                        stopper = asyncio.create_task(stop.wait())
                        done, pending = await asyncio.wait(
                            {recv, ctrl, stopper},
                            return_when=asyncio.FIRST_COMPLETED)
                        for t in pending:
                            t.cancel()
                        # consume every outcome or asyncio spams "Task
                        # exception was never retrieved" (ws.py doctrine)
                        results = await asyncio.gather(
                            recv, ctrl, stopper, return_exceptions=True)
                        err = next((r for r in results
                                    if isinstance(r, Exception)
                                    and not isinstance(r, asyncio.CancelledError)),
                                   None)
                        if err is not None and not stop.is_set():
                            raise err
                except Exception as e:
                    if not stop.is_set():
                        self.say(f"🛰 pumpportal dropped ({type(e).__name__}),"
                                 f" retry in {backoff:.0f}s")
                # a roster-generation reconnect is intentional: the same
                # socket comes straight back and no events were at risk
                self._note_disconnected(
                    intentional=stop.is_set() or self._reconnect_requested)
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


class SpineShadow:
    """Seam #3 of the v2 integration, shadow mode: tee every normalized ear
    event into a contract-shaped journal under data/v2/ — alongside, never
    instead of, the v1 callback. Each line parses with v2.contract.Event
    .from_json (source names match SOURCE_CONFIDENCE keys), so the bridge
    can adopt the file with Spine.replay and zero translation at cutover.

    OFF by default — enable with `v2: {spine_shadow: true}`. Disabled, tee()
    hands back the original callback untouched. A write failure never
    reaches the trading path: it is counted, and the event still flows.

    Files rotate per UTC day (ears-YYYYMMDD.jsonl); days beyond keep_days
    are deleted with a log line — a visible bound, not a silent cap (§11).
    """

    def __init__(self, cfg, say, keep_days: int = 7):
        v2 = getattr(cfg, "v2", None)
        self.enabled = bool(getattr(v2, "spine_shadow", False)) if v2 else False
        self.dir = f"{getattr(cfg, 'data_dir', 'data')}/v2"
        self.say = say
        self.keep_days = keep_days
        self.written = 0
        self.write_errors = 0
        self._day = None
        self._fh = None
        if self.enabled:
            say("🧵 v2 spine shadow on — ears journal to "
                f"{self.dir}/ears-<utc-day>.jsonl")

    def tee(self, fn, source: str):
        """Wrap an ear callback so events also land in the shadow journal.
        `source` must be a v2 SOURCE_CONFIDENCE key (pumpportal, helius_tape)."""
        if not self.enabled:
            return fn
        def teed(ev: dict):
            try:
                self._write(source, ev)
                self.written += 1
            except Exception:
                self.write_errors += 1
            fn(ev)
        return teed

    def _write(self, source: str, ev: dict, now: float | None = None):
        import json
        import os
        now = time.time() if now is None else now
        line = json.dumps({
            "kind": ev.get("kind") or "?", "source": source,
            "observed_at": now, "source_time": None,
            "mint": ev.get("mint"),
            "wallet": ev.get("creator") or ev.get("user"),
            "sig": ev.get("sig"),
            "fields": {k: {"value": v, "source": source, "seen_at": now}
                       for k, v in ev.items()
                       if k not in ("kind", "mint", "sig") and v is not None},
            "payload": {},
        }, separators=(",", ":"), default=str)
        day = time.strftime("%Y%m%d", time.gmtime(now))
        if day != self._day:
            if self._fh is not None:
                self._fh.close()
            os.makedirs(self.dir, exist_ok=True)
            self._day = day
            self._fh = open(f"{self.dir}/ears-{day}.jsonl", "a",
                            encoding="utf-8")
            self._prune()
        self._fh.write(line + "\n")
        self._fh.flush()

    def _prune(self):
        import os
        days = sorted(f for f in os.listdir(self.dir)
                      if f.startswith("ears-") and f.endswith(".jsonl"))
        for f in days[:-self.keep_days] if len(days) > self.keep_days else []:
            os.remove(f"{self.dir}/{f}")
            self.say(f"🧵 spine shadow pruned {f} (> {self.keep_days} days)")

    def stats(self) -> dict:
        return {"source": "spine-shadow", "enabled": self.enabled,
                "written": self.written, "write_errors": self.write_errors,
                "day": self._day}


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
                         logs_cb=self._on_logs, name="program feed")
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
