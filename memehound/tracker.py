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
from .rpc import MAX_TX_VERSION, Rpc, parse_swaps, unsupported_tx_version_error

FEED_MAX = 200
SEEN_MAX = 800
# cold attack A1 (2026-09-21): `seen` is ONE bounded set across the whole
# roster, so a busy hour evicted a WS-emitted signature before its
# wallet's next sweep and the poll emitted it again. Each wallet keeps its
# own window of settled signatures beside it; eviction from the shared
# set never forgets them.
# cold attack A-1/A-2 (2026-09-21, round 2): that window was a 64-entry
# FIFO at all times, so >64 signatures between two cursor commits fell
# out of it (and the poll's oldest-first re-emission evicted exactly the
# rows it was about to select: ALL of them twice). The window now keeps
# EVERY signature settled since the wallet's cursor last moved (hard cap
# POLL_GAP_MAX: a span beyond it is rebaselined, never replayed) and is
# trimmed back to SEEN_WALLET_MAX only at _commit_cursor, as the tail
# that still catches a late WS duplicate of a just-committed row.
SEEN_WALLET_MAX = 64
SEEN_WINDOWS_MAX = 4000
# cold attack A3 (2026-09-21): a fetch that keeps missing is retried this
# many times (or for Tracker.cursor_max_age_s, whichever comes first),
# then released with an audited ingest/irrecoverable-sig row so the
# wallet's cursor can move again instead of owing it forever
FETCH_MISS_MAX = 12
WORKERS = 2
POLL_SIGNATURE_PAGE = 25
OVERFLOW_PER_WALLET_MAX = 25
POLL_PRIORITY_BURST_MAX = 5
POLL_BACKGROUND_PRIORITY_MIN = 50
# Category 3 part 5 (2026-09-25): copy leaders (priority below
# POLL_BACKGROUND_PRIORITY_MIN — roster tier leader / slow, and the
# config / cli / manual wallets) ride their OWN fetch lane: a separate
# queue with a dedicated worker and a per-minute limit of their own
# (tracker.leader_fetch_per_min; 0 = the shared lane, legacy). Over the
# limit, or with the leader queue full, a leader's signature is DELAYED
# (owed to the wallet, fetched by the poll's owed lane), never dropped.
# Live, 7 days before this: 1,755 leader / slow signatures dropped for
# good, 1,570 of them because a sensor flood had filled the one shared
# queue. The default is one signature a second: the live leader bursts
# run ~24 a minute (three leaders, 09-25 04:58-05:00), so every burst
# seen rides the fast lane whole; past 60 a minute a wallet is a bot and
# its rows wait for the poll. Cost: what leaders produce over today's 12
# a minute — ~250 fetches a day measured — against the plan's +3,000.
LEADER_FETCH_PER_MIN = 60
LEADER_QUEUE_MAX = 500
LEADER_WORKERS = 1
LEADER_DEFER_REASON = "leader-burst-delayed"
POLL_GAP_MAX = 5000
# re-attack V (2026-09-22, E1.30/E1.60): pages the A3 head refresh may
# read in ONE poll while looking for the head its walk started from. A
# busy wallet lands more than one 25-row page between the start of the
# walk and the end of the drain, so one page never found it and the walk
# restarted from a head that moves faster than a page a poll. Past this
# bound (or POLL_GAP_MAX rows) the walker takes over from a FIXED point.
POLL_GAP_HEAD_PAGES = 40
# P6 (2026-09-10): after this many CONSECUTIVE too-large verdicts for one
# wallet the walk is abandoned as irrecoverable (audited, counted), the
# cursor is rebaselined to the latest page head (baseline: never counts
# as replay) and normal polling resumes — it used to freeze forever
POLL_GAP_RESYNC_AFTER = 3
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


class PollIncomplete(Exception):
    """poll_wallet got no signature page at all (1D, 2026-09-10): the RPC
    method is circuit-open or the call errored. Tracker.run swallows it
    WITHOUT stamping the wallet polled; replay_pending reports it."""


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
        self.seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._fetch_retry: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._fetch_retry_overflow: dict[str, OrderedDict[str, None]] = {}
        self._fetch_retry_gap: dict[str, str] = {}
        # claimed in `seen` but the transaction fetch has not returned yet
        # (audit 2026-09-21 finding 1): the poll must not read such a
        # claim as "processed" — a claim can still miss and turn into a
        # retry, and a cursor already past it would strand that retry
        self._fetch_in_flight: set[tuple[str, str]] = set()
        # A1: wallet -> bounded window of settled signatures (processed
        # or deliberately dropped) that outlive eviction from `seen`
        self._seen_window: dict[str, OrderedDict[str, None]] = {}
        # A3: (wallet, sig) -> (misses so far, monotonic first miss)
        self._fetch_miss: dict[tuple[str, str], tuple[int, float]] = {}
        self.irrecoverable_sig_total = 0
        self.sigq: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._burst: dict[str, deque] = {}     # wallet -> recent enqueue times
        # part 5: the copy leaders' own lane (see LEADER_FETCH_PER_MIN)
        self.leaderq: asyncio.Queue = asyncio.Queue(maxsize=LEADER_QUEUE_MAX)
        self._leader_burst: dict[str, deque] = {}   # leader -> enqueue times
        self.leader_deferred_total = 0
        self._poll_pending: deque[str] = deque()
        self._poll_cycle_members: set[str] = set()
        self._poll_started_at = time.monotonic()
        self._wallet_polled_at: dict[str, float] = {}
        self._wallet_tracked_at: dict[str, float] = {}
        self._wallet_generation: dict[str, int] = {}
        self._generation_counter = 0
        self._poll_gap_before: dict[str, str] = {}
        self._poll_gap_latest: dict[str, str] = {}
        self._poll_gap_latest_bt: dict[str, float | None] = {}
        # record X (2026-09-23): wallet -> monotonic instant the walk's
        # current head was READ from the chain. A commit at that head
        # proves the chain was read to the cursor at that instant, so
        # it is the stamp the gap sweep compares with its dispatch —
        # not the instant the last row drained (the same thing while
        # the walk chased the head; different now that it commits head
        # by head under continuous inflow).
        self._poll_gap_latest_at: dict[str, float] = {}
        # record X: wallet -> the heads a walk has read, oldest first,
        # each with the backlog rows read under it ({head, bt, at,
        # sigs}). The cursor commits at the newest head whose rows (and
        # every older head's rows) are all settled; rows above it are
        # the next head's business. A busy wallet whose WS lane keeps
        # missing rows never has an EMPTY backlog, and "commit when the
        # backlog is empty" never committed (live: 0 gaps recovered).
        self._poll_gap_segments: dict[str, list[dict]] = {}
        # record X: wallet -> block time of its cursor (committed or
        # restored); a head page OLDER than it is a lagging provider
        # view, not a walk
        self._cursor_bt: dict[str, float | None] = {}
        # record X: (wallet, sig) -> epoch of the FIRST miss, restored
        # from the durable row so the age cap counts from the miss, not
        # from the restart (five rows stayed owed >6 h live)
        self._owed_since: dict[tuple[str, str], float] = {}
        # record AB: each backlog row keeps the block time it was read
        # with (None when the provider gave none): the age release needs it
        self._poll_gap_rows: dict[str, OrderedDict[str, float | None]] = {}
        self._poll_gap_ready: set[str] = set()
        self._poll_gap_too_large: dict[str, int] = {}   # P6 strikes
        self.poll_gap_irrecoverable_total = 0           # P6 counter
        # record AB (2026-09-24): backlog rows older than cursor_max_age_s
        # (by the head's block time) are released by policy, never
        # fetched — the bar the restore path and the owed-row release
        # already apply. Live, DdwfjfVu's cursor sat below ~340 rows no
        # process had decided, drained six a poll, every one 17 h old
        # and marked stale on arrival; 8 gaps timed out on it.
        self.poll_gap_aged_total = 0
        # record AB: wallet -> {drop reason: count} for rows the bot
        # decided NOT to fetch, and wallet -> completed polls. The gap
        # sweep reads both to tell a SAMPLED wallet (policy drops beyond
        # its fetch budget since the dispatch) from one that is behind.
        self._policy_drops: dict[str, dict[str, int]] = {}
        self._wallet_polls: dict[str, int] = {}
        # P4: the seen-window checkpoint at a WS batch boundary lands at
        # most this often (an fsync'd rewrite of wallet-cursors.json);
        # a crash therefore loses at most one second of pushes
        self.seen_checkpoint_min_s = 1.0
        self._seen_checkpoint_at = 0.0
        # 1D (2026-09-10): wallet -> why its last poll did not complete
        # (rpc-unavailable / rpc-error); cleared by the next real page
        self._poll_incomplete: dict[str, str] = {}
        # durable wallet cursors + reconnect catch-up (category 1D task 3).
        # cursor_store None = both lanes off, byte-for-byte legacy. The app
        # attaches a WalletCursorStore under recovery.wallet_cursor_persist;
        # enqueue_gap_catchup only ever runs under
        # recovery.wallet_reconnect_catchup.
        self.cursor_store = None
        self.cursor_max_age_s = 6 * 3600.0   # older durable gaps are marked
                                             # irrecoverable, never replayed
        self.catchup_max = 25                # wallets per urgent slice
        self.catchup_max_per_epoch = 25      # catch-up wallets per poll
                                             # slice (2026-09-09); the rest
                                             # of the queue waits its turn
        self._catchup_pending: deque[str] = deque()
        self.cursor_restore_skipped: list[tuple[str, float]] = []
        # K5 (2026-09-10): signatures restored from the durable seen
        # window at track(); released once the cursor moves past them
        self._seen_restored: dict[str, set[str]] = {}
        # K6 (2026-09-10): wallet -> monotonic stamp of its last BASELINE
        # poll (no cursor: committed "latest" without fetching the span);
        # cleared by a real cursor walk. A baseline is not replay.
        self._baseline_polled_at: dict[str, float] = {}
        # audit 2026-09-21 finding 1D: wallet -> monotonic stamp of its
        # last NON-baseline cursor commit. The gap sweep's fourth proof:
        # a completed poll that moved nothing (an empty head page for a
        # wallet with a cursor, a lagging head page) stamps polled_at
        # but never this. Record X (2026-09-23): the stamp is the
        # instant the committed head was READ from the chain, and a
        # cursorless wallet whose history is empty stamps it too (the
        # chain was read to its end: nothing in the gap).
        self._cursor_committed_at: dict[str, float] = {}
        self._poll_duration_total = 0.0
        self._poll_duration_count = 0
        self._poll_priority_burst = 0
        self._listener_tasks: dict[str, set[asyncio.Task]] = {}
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
        # event-age gate (tracker.max_event_age_s, 0 = off legacy): a swap
        # whose chain time is older than this is marked stale before it is
        # emitted — the trader bookkeeps holdings from it but never acts.
        # Read once here; the ingest audit is bounded to one row per wallet
        # per 60s (measured 24h peak: 34 events from one wallet in a minute)
        self.max_event_age_s = float(
            getattr(getattr(cfg, "tracker", None), "max_event_age_s", 0)
            or 0)
        self._stale_audit_at: dict[str, float] = {}

    # ------------------------------------------------------------ membership

    def track(self, addr: str, label: str = "manual", priority: int = 100):
        fresh_membership = addr not in self.wallets
        if fresh_membership:
            self._generation_counter += 1
            self._wallet_generation[addr] = self._generation_counter
        self.wallets[addr] = label
        self.priorities[addr] = priority
        self._wallet_tracked_at.setdefault(addr, time.monotonic())
        if self.cursor_store is not None:
            self._audit_store_resets()
        if (fresh_membership and self.cursor_store is not None
                and addr not in self.cursor):
            self._restore_cursor(addr)
        if self.ws is not None:
            self.ws.want(
                addr, priority=priority,
                generation=self._wallet_generation.get(addr))

    def untrack(self, addr: str):
        self.wallets.pop(addr, None)
        self.priorities.pop(addr, None)
        self.cursor.pop(addr, None)
        if self.cursor_store is not None:
            # the durable obligation dies with membership: a re-tracked
            # generation baselines fresh, never consumes this owner's span
            self.cursor_store.forget(addr)
        self._wallet_polled_at.pop(addr, None)
        self._wallet_tracked_at.pop(addr, None)
        self._wallet_generation.pop(addr, None)
        self._seen_restored.pop(addr, None)
        self._baseline_polled_at.pop(addr, None)
        self._cursor_committed_at.pop(addr, None)
        self._fetch_retry_overflow.pop(addr, None)
        self._fetch_retry_gap.pop(addr, None)
        self._poll_gap_before.pop(addr, None)
        self._poll_gap_latest.pop(addr, None)
        self._poll_incomplete.pop(addr, None)
        self._poll_gap_latest_bt.pop(addr, None)
        self._poll_gap_latest_at.pop(addr, None)
        self._poll_gap_segments.pop(addr, None)
        self._cursor_bt.pop(addr, None)
        self._poll_gap_rows.pop(addr, None)
        self._poll_gap_ready.discard(addr)
        self._poll_gap_too_large.pop(addr, None)
        self._seen_window.pop(addr, None)
        self._leader_burst.pop(addr, None)
        for key in [key for key in self._fetch_retry if key[0] == addr]:
            self._fetch_retry.pop(key, None)
        for key in [key for key in self._fetch_miss if key[0] == addr]:
            self._fetch_miss.pop(key, None)
        for key in [key for key in self._owed_since if key[0] == addr]:
            self._owed_since.pop(key, None)
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for task in list(self._listener_tasks.pop(addr, set())):
            if task is not current:
                task.cancel()
        if self.ws is not None:
            self.ws.unwant(addr)      # topup loop unsubscribes on its next pass

    # ------------------------------------------- durable cursors (cat. 1D)

    def _restore_cursor(self, addr: str) -> None:
        """Rehydrate a poll-committed cursor at track() time so the first
        poll replays the downtime span through the existing exact gap
        walker. A first-ever wallet has no row and baselines as always. A
        row older than cursor_max_age_s is skipped and RECORDED — the span
        is irrecoverable by policy, marked, never silently dropped."""
        row = self.cursor_store.restore(addr)
        if not row:
            return
        recent = row.get("recent") or []
        if recent:
            # K5: what the previous process already emitted must not be
            # emitted again by the first poll's replay
            self._seen_restored[addr] = set(recent)
        owed = [sig for sig in (row.get("owed") or []) if sig]
        age = max(0.0, time.time() - float(row.get("updated_at") or 0.0))
        if age > float(self.cursor_max_age_s or 0.0):
            # the span (cursor and every fetch still owed in it) is
            # irrecoverable by policy: marked, forgotten, never silent
            if row.get("sig") or owed:
                self.cursor_restore_skipped.append((addr, age))
                self.audit.write(
                    "ingest", "cursor-restore", wallet=addr,
                    decision="skip", reason="gap-older-than-max-age",
                    evidence={"age_s": round(age, 1),
                              "max_age_s": self.cursor_max_age_s,
                              "sig": row.get("sig"), "owed": len(owed)},
                )
            self.cursor_store.forget(addr)
            return
        if row.get("sig"):
            self.cursor[addr] = row["sig"]
            self._cursor_bt[addr] = row.get("block_time")
            self.audit.write(
                "ingest", "cursor-restore", wallet=addr,
                decision="restore", reason="durable-cursor",
                evidence={"age_s": round(age, 1), "sig": row.get("sig"),
                          "owed": len(owed)},
            )
        # A5: fetches the previous process still owed this wallet rejoin
        # the retry lane; a restart no longer forgets them.
        # record X (2026-09-23): each owed row carries the epoch of its
        # FIRST miss (an older file without it: the row's last write,
        # which bounds the miss from above). The age cap applies from
        # that instant here — a row already past it is released with
        # the audited irrecoverable row instead of restarting its clock
        # in this process (live: five rows owed for more than the cap,
        # attempted too rarely to reach the miss count).
        owed_since = row.get("owed_since") or {}
        now = time.time()
        for sig in owed:
            first = owed_since.get(sig)
            if first is None:
                first = float(row.get("updated_at") or now)
            self._owed_since[(addr, sig)] = float(first)
            owed_age = max(0.0, now - float(first))
            if owed_age > float(self.cursor_max_age_s or 0.0):
                self._release_irrecoverable_sig(
                    addr, sig, 0, owed_age, restored=True,
                    first_miss_at=round(float(first), 1))
                continue
            self._retry_fetch(addr, sig, count_miss=False)
        anchor = row.get("anchor")
        if anchor and not row.get("sig"):
            # cold attack A4.1 (round 5): the durable owed list overflowed
            # in the previous process and this wallet has no cursor to
            # walk from. The oldest dropped signature is an exact
            # boundary: the first poll walks the head down to it and
            # replays the span oldest-first (the seen window skips what
            # was already emitted) before it baselines
            self._fetch_retry_gap[addr] = str(anchor)
            self.audit.write(
                "ingest", "cursor-restore", wallet=addr,
                decision="restore", reason="owed-overflow-anchor",
                evidence={"age_s": round(age, 1), "anchor": anchor,
                          "owed": len(owed)},
            )

    def _commit_cursor(self, addr: str, sig: str,
                       block_time: float | None = None, *,
                       baseline: bool = False,
                       read_at: float | None = None,
                       trim: bool = True) -> None:
        """The ONE place a poll-committed cursor advances. Mirrors the
        boundary into the durable store when one is attached; a failed
        store write freezes durable advancement, never the live sweep.
        ``baseline`` marks a cursorless first poll (K6): the span before
        it was never fetched, so it cannot count as gap replay.
        ``read_at`` (record X): the monotonic instant the head ``sig``
        was read from the chain — the walk's proof instant; the gap
        sweep compares it with its dispatch. None = now (a head read
        and committed in the same poll). ``trim`` (record AB, 2026-09-24):
        False for a commit BELOW rows already settled — record X's commit
        at an older head while newer heads still drain, and the resync
        rebaseline at a walk-start head hours old — where the window,
        the restored window and the durable window must keep every mark
        above the committed head. Trimming there un-settled hundreds of
        delivered rows (live: a third of DdwfjfVu's debt), which the next
        walk fetched six a poll and emitted a second time. The bounded
        tail is cut only at a commit at the newest head, where everything
        settled is behind it."""
        self.cursor[addr] = sig
        self._cursor_bt[addr] = block_time
        if trim:
            self._seen_restored.pop(addr, None)  # K5: window now behind us
            window = self._seen_window.get(addr)
            if window is not None:
                # A-1: everything settled so far is behind the cursor;
                # keep only the bounded tail
                while len(window) > SEEN_WALLET_MAX:
                    window.popitem(last=False)
        if baseline:
            self._baseline_polled_at[addr] = time.monotonic()
        else:
            self._baseline_polled_at.pop(addr, None)
            # 1D (2026-09-21): the one stamp that says "the span behind
            # this cursor was walked"; the gap sweep asks for it.
            # record X: keyed on the instant the head was READ
            self._cursor_committed_at[addr] = (
                time.monotonic() if read_at is None else float(read_at))
        if self.cursor_store is not None:
            self.cursor_store.note(
                addr, sig, block_time=block_time,
                generation=self._wallet_generation.get(addr), trim=trim)
            self._audit_store_resets()

    def _audit_store_resets(self) -> None:
        """A-3: a wallet-cursors.json the store could not read was moved
        aside (``<path>.corrupt-<ts>``) and every wallet baselines as an
        operator reset. That release is irrecoverable by policy and is
        named ONCE here (ingest/cursor-store reset unreadable-file)."""
        store = self.cursor_store
        pending = getattr(store, "unreadable", None)
        for ev in list(pending or ()):
            self.audit.write(
                "ingest", "cursor-store",
                decision="reset", reason="unreadable-file",
                evidence={"path": ev.get("path"),
                          "quarantined": ev.get("quarantined"),
                          "bytes": ev.get("bytes"),
                          "error": ev.get("error")},
            )
        if pending:
            del pending[:]
        # A3.2 (round 4): rows a previous process emitted past but could
        # not checkpoint (full or read-only disk). The store dropped them
        # at load; those wallets baseline instead of replaying the window
        # — an audited irrecoverable release, never a second copy-trade
        stale = getattr(store, "stale_windows", None)
        for ev in list(stale or ()):
            wallets = ev.get("wallets") or []
            self.audit.write(
                "ingest", "cursor-store",
                decision="baseline", reason="stale-window",
                evidence={"path": ev.get("path"),
                          "wallets": len(wallets),
                          "sample": wallets[:20],
                          "all_rows": bool(ev.get("all_rows")),
                          "since": ev.get("since"),
                          "marks": ev.get("marks")},
            )
        if stale:
            del stale[:]

    def wallets_behind(self, since_mono: float,
                       progress_since: float | None = None) -> list[str]:
        """Wallets whose cursor progress predates the gap: their cursors
        may be missing events. A wallet that COMMITTED its cursor since
        the drop (mirror leg, polling) needs nothing. Residual 1D
        (2026-09-22): a poll stamp after the drop is not progress — a
        poll that ran during the outage and reached nothing (empty head
        page, partial walk, fetches parked in the retry lane) stamps the
        wallet polled with the cursor still below the gap, and the
        reconnect dispatch then watched nobody and wrote RECOVERED. So a
        wallet tracked before the drop is behind until its cursor has
        committed (or baselined) since it, whatever its poll stamp says.
        A wallet tracked after the drop owes the gap nothing. Priority
        order, copy tiers first.

        Re-attack V (2026-09-22, E8): a commit DURING the outage is not
        progress either — a poll that ran while the socket was down
        walked the rows on chain at that moment and committed; rows that
        landed after it and before the reconnect were delivered by
        nobody. ``progress_since`` is the instant a COMMIT must be
        at-or-after to count (the reconnect dispatch passes its own
        clock; the sweep carries it in the watch). Membership — who owes
        the gap — stays keyed on the drop, ``since_mono``, and so does a
        BASELINE: it is never replay (baseline_only reports it, the
        sweep marks the gap partial), and it is not "behind" either —
        the wallet's next real commit pops the baseline stamp, so
        waiting for that commit would forget the baseline ever happened
        and write RECOVERED over a span nobody fetched."""
        since = float(since_mono)
        progress = (since if progress_since is None
                    else max(since, float(progress_since)))
        out = []
        for wallet in self.wallets:
            tracked = self._wallet_tracked_at.get(wallet,
                                                  self._poll_started_at)
            polled = self._wallet_polled_at.get(wallet, tracked)
            if polled < since:
                out.append(wallet)
            elif (tracked < since
                  and self._cursor_committed_at.get(wallet, -1.0) < progress
                  and self._baseline_polled_at.get(wallet, -1.0) < since):
                out.append(wallet)
        out.sort(key=lambda wallet: (self.priorities.get(wallet, 100),
                                     wallet))
        return out

    def enqueue_gap_catchup(self, wallets, boundary=None) -> int:
        """Reconnect-priority slices (1D task 3): the given wallets ride
        the very next poll slices ahead of the rotation. The slice budget
        is unchanged and the cap bounds the reorder, so background wallets
        are never starved beyond the already-reported full-sweep bound plus
        this bounded burst. Membership is checked; unknown wallets are
        ignored."""
        cap = max(0, int(self.catchup_max or 0))
        queued = set(self._catchup_pending)
        accepted = 0
        for wallet in wallets or ():
            if accepted >= cap:
                break
            if wallet in self.wallets and wallet not in queued:
                self._catchup_pending.append(wallet)
                queued.add(wallet)
                accepted += 1
        if accepted:
            self.audit.write(
                "ingest", "gap-catchup",
                decision="enqueue", reason="ws-reconnect",
                evidence={"wallets": accepted,
                          "boundary": {k: v for k, v in
                                       dict(boundary or {}).items()
                                       if isinstance(v, (int, float, str,
                                                         bool))}},
            )
        return accepted

    def _note_polled(self, addr: str) -> None:
        """One COMPLETED poll of ``addr`` (a page came back, membership
        held): the rotation stamp, and (record AB) the poll count the
        sampled-wallet rule measures the fetch budget by."""
        self._wallet_polled_at[addr] = time.monotonic()
        self._wallet_polls[addr] = self._wallet_polls.get(addr, 0) + 1

    def fetch_budget_state(self, wallet: str) -> dict:
        """record AB: this wallet's policy-drop counters and completed
        polls so far (monotonic; the sweep keeps the snapshot it takes
        at the dispatch and reads the difference). Part 5: ``deferred``
        is the leader-lane delays (rows owed, not dropped), kept in
        ``by`` under LEADER_DEFER_REASON and left out of ``drops``."""
        by = dict(self._policy_drops.get(wallet) or {})
        deferred = int(by.get(LEADER_DEFER_REASON, 0) or 0)
        return {"drops": sum(by.values()) - deferred, "deferred": deferred,
                "by": by, "polls": int(self._wallet_polls.get(wallet, 0))}

    def sampled_since(self, wallets, base: dict) -> dict[str, dict]:
        """record AB (2026-09-24): which of ``wallets`` are SAMPLED since
        the snapshot in ``base`` (wallet -> fetch_budget_state at the
        dispatch)? A wallet whose inflow exceeds what the bot chooses to
        fetch is never "caught up": the rows the burst guard and the
        sensor caps drop by policy outnumber the slots the poll has had
        since the dispatch. The rule:

            drops since dispatch > max_tx_per_poll x polls since dispatch,
            with at least one completed poll since the dispatch

        (no poll yet = no evidence either way). Returns wallet -> {drops,
        deferred, by (per reason), polls, budget, tier}; ``tier`` is
        "sensor" for a watch-only wallet (priority >=
        POLL_BACKGROUND_PRIORITY_MIN, the tier the sensor caps apply to)
        and "copy" for a copy-lane leader. The sweep excludes a sampled
        SENSOR wallet from the four proofs and names it in the gap's
        evidence; a sampled LEADER is never excluded (its missed trades
        are money) and blocks under its own reason, over-budget-leader.
        Part 5 (2026-09-25): a leader's rows over its lane limit are
        DELAYED, not dropped — owed to the wallet, fetched by the poll's
        owed lane — and they count against the same budget (``deferred``,
        beside ``drops``), so a leader whose delayed rows outrun the poll
        still blocks under over-budget-leader, never catchup-timeout."""
        limit = int(getattr(self.cfg.tracker, "max_tx_per_poll", 0) or 0)
        out: dict[str, dict] = {}
        for wallet in wallets or ():
            start = (base or {}).get(wallet) or {}
            now = self.fetch_budget_state(wallet)
            polls = max(0, now["polls"] - int(start.get("polls", 0) or 0))
            if polls < 1:
                continue
            start_by = dict(start.get("by") or {})
            by = {reason: n - int(start_by.get(reason, 0) or 0)
                  for reason, n in now["by"].items()}
            by = {reason: n for reason, n in by.items() if n > 0}
            deferred = int(by.get(LEADER_DEFER_REASON, 0) or 0)
            drops = sum(by.values()) - deferred
            budget = limit * polls
            if drops + deferred <= budget:
                continue
            sensor = (self.priorities.get(wallet, 0)
                      >= POLL_BACKGROUND_PRIORITY_MIN)
            out[wallet] = {"drops": drops, "deferred": deferred, "by": by,
                           "polls": polls, "budget": budget,
                           "tier": "sensor" if sensor else "copy"}
        return out

    def gap_retry_pending(self, wallets) -> int:
        """Deferred transaction fetches still owed for these wallets — the
        bounded retry lane plus its per-wallet overflow. A wallet's poll
        can complete while its in-gap signatures sit here, so a wallet gap
        is not RECOVERED evidence until this drains to zero."""
        wanted = {wallet for wallet in wallets or ()}
        if not wanted:
            return 0
        count = sum(1 for wallet, _sig in self._fetch_retry
                    if wallet in wanted)
        for wallet, rows in self._fetch_retry_overflow.items():
            if wallet in wanted:
                count += len(rows)
        return count

    def replay_pending(self, wallets) -> dict[str, dict]:
        """Cursor replay still owed for these wallets (1D, 2026-09-09).
        A signature page that never reached the old cursor leaves a
        continuation (the `before` of the next page); a found cursor with
        rows not yet fetched leaves a backlog. Tracker.run stamps the
        wallet polled either way — that stamp is rotation bookkeeping,
        not recovery evidence, so the gap sweep asks here as well."""
        out: dict[str, dict] = {}
        for wallet in wallets or ():
            before = self._poll_gap_before.get(wallet)
            backlog = len(self._poll_gap_rows.get(wallet) or ())
            incomplete = self._poll_incomplete.get(wallet)
            if before is not None or backlog or incomplete:
                out[wallet] = {"continuation": before, "backlog": backlog}
                if incomplete:
                    # the last poll never got a page (circuit open, RPC
                    # error): positive "not replayed" evidence, 2026-09-10
                    out[wallet]["incomplete"] = incomplete
        return out

    def cursor_uncommitted(self, wallets, since_mono: float,
                           progress_since: float | None = None) -> list[str]:
        """Audit 2026-09-21 finding 1D: still-tracked wallets whose cursor
        has NOT committed (non-baseline) since ``since_mono``. Two polls
        complete without moving the cursor — an empty head page for a
        wallet that has a cursor, and the A3 head-rewalk reset that
        clears the backlog — and both left nothing for replay_pending()
        to see, so the gap sweep wrote RECOVERED with 25-45 rows still
        owed. A wallet that had nothing in the gap commits the head on
        its first poll, so this proof is cheap; an untracked wallet owes
        nothing. Record X (2026-09-23): the stamp is the instant the
        committed head was read, so a walk that started before the
        dispatch and commits after it is still uncommitted here — its
        next head, read after the dispatch, is the proof. A wallet with
        no history at all stamps on the poll that read its empty page.
        Baseline-only wallets are reported by baseline_only()
        (the sweep marks those partial) and are not repeated here.
        ``progress_since`` (re-attack V, E8): the instant the commit must
        be at-or-after — the reconnect dispatch, not the drop, so a
        commit made during the outage does not count. The baseline
        clause stays on the drop (see wallets_behind)."""
        since = float(since_mono)
        progress = (since if progress_since is None
                    else max(since, float(progress_since)))
        return [wallet for wallet in wallets or ()
                if wallet in self.wallets
                and self._cursor_committed_at.get(wallet, -1.0) < progress
                and self._baseline_polled_at.get(wallet, -1.0) < since]

    def baseline_only(self, wallets, since_mono: float) -> list[str]:
        """K6: wallets whose only poll progress since ``since_mono`` was
        a BASELINE (no cursor: "latest" committed, the span before it
        never fetched). Such a wallet is polled, but nothing in the gap
        was replayed — the gap sweep must not read it as recovered.
        Keyed on the DROP on purpose (re-attack V, E8): a baseline at or
        after the drop is no replay whichever side of the reconnect
        dispatch it landed on; asking about the dispatch instant would
        let an outage-time baseline (9deb4be: partial, not recovered)
        pass as a commit."""
        return [wallet for wallet in wallets or ()
                if self._baseline_polled_at.get(wallet, -1.0)
                >= float(since_mono)]

    def baselined_since(self, since_mono: float) -> list[str]:
        """Review 2026-09-22 (1D): every wallet tracked BEFORE
        ``since_mono`` whose cursor was baselined at or after it — a
        first poll, or a rebaseline, that set the cursor without walking
        the span behind it. Such a wallet is not behind (nothing left to
        catch up), so the reconnect dispatch never named it, and when
        the baseline landed DURING the outage nobody asked baseline_only
        about it and the sweep wrote RECOVERED; the same baseline after
        the reconnect was (rightly) partial. A baseline at or after the
        drop is no proof of replay either way. A wallet tracked after
        the drop owes it nothing and is not listed."""
        since = float(since_mono)
        return [wallet for wallet in self.wallets
                if self._wallet_tracked_at.get(wallet,
                                               self._poll_started_at) < since
                and self._baseline_polled_at.get(wallet, -1.0) >= since]

    async def _signatures_page(self, addr: str, **opts) -> list:
        """One signature page for the poller. A provider that can tell a
        failed call from an empty page (Rpc.signatures_page) makes a
        failure raise PollIncomplete; a plain signatures() double cannot,
        so its list is taken as complete."""
        paged = getattr(self.rpc, "signatures_page", None)
        if paged is None:
            return await self.rpc.signatures(addr, **opts)
        unavailable = getattr(self.rpc, "unavailable", None)
        circuit_open = bool(unavailable is not None
                            and unavailable("getSignaturesForAddress"))
        sigs = await paged(addr, **opts)
        if sigs is None:
            reason = "rpc-unavailable" if circuit_open else "rpc-error"
            self._poll_incomplete[addr] = reason
            raise PollIncomplete(f"{addr}: {reason}")
        self._poll_incomplete.pop(addr, None)
        return sigs

    # ------------------------------------------------------------ pipeline

    def _mark_seen(self, wallet: str, sig: str) -> bool:
        """True if sig was already processed (or settled by policy)."""
        key = (wallet, sig)
        if key in self.seen:
            return True
        window = self._seen_window.get(wallet)
        restored = self._seen_restored.get(wallet)
        if ((window is not None and sig in window)
                or (restored is not None and sig in restored)):
            # settled earlier (this process's per-wallet window, A1) or
            # emitted by the previous process (K5): join the live set so
            # the poll's backlog bookkeeping sees it as done
            self._claim(key)
            return True
        self._claim(key)
        return False

    def _claim(self, key: tuple[str, str]) -> None:
        self.seen[key] = None
        while len(self.seen) > SEEN_MAX:
            # A1: what falls out of the shared set moves into its
            # wallet's window; a claim whose fetch is still in flight is
            # never evicted (its miss path must still find it)
            for old in self.seen:
                if old not in self._fetch_in_flight:
                    break
            else:
                break
            del self.seen[old]
            self._remember(*old)

    def _remember(self, wallet: str, sig: str) -> None:
        """A1: one settled signature joins the wallet's window. A-2: a
        signature already there keeps its place (re-inserting an old row
        must never push a newer one out), and between two commits the
        window only grows (up to POLL_GAP_MAX); _commit_cursor trims."""
        window = self._seen_window.get(wallet)
        if window is None:
            while len(self._seen_window) >= SEEN_WINDOWS_MAX:
                self._seen_window.pop(next(iter(self._seen_window)))
            window = self._seen_window[wallet] = OrderedDict()
        if sig in window:
            return
        window[sig] = None
        while len(window) > POLL_GAP_MAX:
            window.popitem(last=False)

    def _note_processed(self, wallet: str, sig: str) -> None:
        """K5: a fully processed signature joins the durable seen window
        beside the wallet's cursor (the store bounds and batches it),
        and (A1) the wallet's live window."""
        self._remember(wallet, sig)
        if self.cursor_store is not None:
            try:
                self.cursor_store.note_seen(wallet, sig)
            except Exception:
                pass            # bookkeeping never blocks the event path

    def _note_owed(self, wallet: str, sig: str, owed: bool) -> None:
        """A5: mirror an owed fetch into the durable store beside the
        cursor so a restart re-queues it. A4.1 (round 5): the store says
        ONCE per episode when its cap dropped the oldest owed signature
        (kept as the row's anchor); that is audited here, once."""
        if self.cursor_store is not None:
            try:
                anchor = self.cursor_store.note_owed(wallet, sig, owed)
            except Exception:
                return          # bookkeeping never blocks the event path
            if anchor:
                self.audit.write(
                    "ingest", "cursor-store", wallet=wallet,
                    decision="defer", reason="owed-overflow",
                    evidence={"anchor": anchor,
                              "owed_max": getattr(self.cursor_store,
                                                  "owed_max", None),
                              "sig": sig},
                )

    @staticmethod
    def _unsupported_version(rpc, sig: str, tx) -> bool:
        """Was this fetch refused with -32015 (transaction version newer
        than MAX_TX_VERSION)? Two shapes: the real Rpc answers None and
        remembers the refused signature (unsupported_tx_version); a
        provider-shaped stub may hand the error envelope back itself."""
        if unsupported_tx_version_error(tx):
            return True
        if tx is not None:
            return False
        ask = getattr(rpc, "unsupported_tx_version", None)
        try:
            return bool(ask(sig)) if callable(ask) else False
        except Exception:
            return False

    def _settle_dropped(self, wallet: str, sig: str,
                        reason: str | None = None) -> None:
        """Record AA (2026-09-23): a signature the bot decided NOT to
        fetch — the burst guard, a full signature queue, a sensor cap —
        is a decided row. It stays audited as dropped, and it is settled
        like a processed one: the live set, the wallet's window (A1) and
        the durable window (K5), so the poll's walk counts it, never
        spends one of its max_tx_per_poll slots on it, and a restart does
        not resurrect it. The guard used to ``return`` before any of
        this: a dropped row was neither seen nor fetched, the walk found
        it unsettled and fetched it six a poll — live, DdwfjfVu (~100
        drops a poll) never committed, and CEUA7zVo's cursor sat below
        151 rows dropped in one 5-minute burst for five hours, every
        drained row a ten-swap dust transaction the bot had already
        decided to skip. A fetch this wallet is still OWED (a miss on
        the retry lane) is not decided: the guard only shed a duplicate
        frame of it, and the obligation stands. ``reason`` (record AB) is
        the drop's audit reason, counted per wallet for the gap sweep's
        sampled-wallet rule."""
        if reason:
            by = self._policy_drops.setdefault(wallet, {})
            by[reason] = by.get(reason, 0) + 1
        key = (wallet, sig)
        overflow = self._fetch_retry_overflow.get(wallet)
        if key in self._fetch_retry or (overflow and sig in overflow):
            return
        self._claim(key)
        self._note_processed(wallet, sig)

    def _retry_fetch(self, wallet: str, sig: str, *,
                     count_miss: bool = True) -> None:
        key = (wallet, sig)
        # record X: the first miss is remembered in epoch time beside the
        # owed row (durably through _note_owed) so a restart keeps the
        # age clock running
        self._owed_since.setdefault(key, time.time())
        if count_miss:
            # A3: a fetch that keeps missing is released after the cap
            # (audited) instead of owing the wallet forever
            count, first = self._fetch_miss.get(key, (0, None))
            if first is None:
                # the RAM clock starts at the first miss THIS process
                # saw — or, for a row restored from disk, at the
                # persisted first miss (record X)
                known = self._owed_since.get(key)
                first = time.monotonic() - (
                    max(0.0, time.time() - known) if known else 0.0)
            count += 1
            self._fetch_miss[key] = (count, first)
            age = time.monotonic() - first
            if (count >= FETCH_MISS_MAX
                    or age > float(self.cursor_max_age_s or 0.0)):
                self._release_irrecoverable_sig(wallet, sig, count, age)
                return
        self._note_owed(wallet, sig, True)
        if key not in self._fetch_retry and len(self._fetch_retry) >= SEEN_MAX:
            # Preserve older cursor obligations. The new miss remains unseen,
            # so polling can retry it; overflow blocks cursor advancement until
            # that wallet's visible window is completely recovered.
            overflow = self._fetch_retry_overflow.setdefault(
                wallet, OrderedDict())
            overflow[sig] = None
            overflow.move_to_end(sig)
            while len(overflow) > OVERFLOW_PER_WALLET_MAX:
                dropped, _ = overflow.popitem(last=False)
                # One exact boundary is enough for the paged poller to recover
                # every later dropped signature without keeping an unbounded
                # outage queue in RAM. Keep the earliest boundary until the
                # whole gap has been replayed.
                self._fetch_retry_gap.setdefault(wallet, dropped)
            self.audit.write(
                "ingest", "miss", wallet=wallet,
                decision="defer", reason="transaction-retry-queue-full",
                evidence={"sig": sig, "limit": SEEN_MAX},
            )
            return
        overflow = self._fetch_retry_overflow.get(wallet)
        if overflow is not None:
            overflow.pop(sig, None)
            if not overflow:
                self._fetch_retry_overflow.pop(wallet, None)
        self._fetch_retry[key] = None
        self._fetch_retry.move_to_end(key)

    def _retries_owed(self, wallet: str, backlog=None) -> bool:
        """A cursor never commits past a fetch this wallet is still owed
        (bounded retry lane or its overflow): committing would put the
        retry below the cursor, where nothing selects it again.
        ``backlog`` (record X): an owed row that is still IN the walk's
        backlog sits under a head the walk has not settled, so a commit
        at an older head does not pass it; only owed rows the backlog
        does not hold (stranded below the cursor, or a WS claim above
        the head the walk has not read yet) block the commit."""
        if wallet in self._fetch_retry_overflow:
            return True
        if backlog is None:
            return any(w == wallet for w, _sig in self._fetch_retry)
        return any(w == wallet and sig not in backlog
                   for w, sig in self._fetch_retry)

    def _settled(self, wallet: str, sig: str) -> bool:
        """record X (2026-09-23): is this backlog row done? The drain used
        to ask only the shared ``seen`` set (SEEN_MAX entries for every
        wallet together — live, 300 wallets cycle it within minutes), so
        a row the WS lane delivered an hour ago was no longer "seen" and
        was re-selected as one of the max_tx_per_poll rows a poll (a
        window hit, no fetch, one slot). A wallet with hundreds of
        delivered rows above its cursor drained six a poll for hours and
        its cursor never moved. A row in the wallet's own window (A1) or
        the restored window (K5) is settled too; it rejoins the live
        set so the walk's other bookkeeping sees it. A claim still in
        flight is never settled (finding 1)."""
        key = (wallet, sig)
        if key in self._fetch_in_flight:
            return False
        if key in self.seen:
            return True
        window = self._seen_window.get(wallet)
        restored = self._seen_restored.get(wallet)
        if ((window is not None and sig in window)
                or (restored is not None and sig in restored)):
            self._claim(key)
            self._remember(wallet, sig)
            return True
        return False

    def _fetch_finished(self, wallet: str, sig: str) -> None:
        self._fetch_retry.pop((wallet, sig), None)
        overflow = self._fetch_retry_overflow.get(wallet)
        if overflow is not None:
            overflow.pop(sig, None)
            if not overflow:
                self._fetch_retry_overflow.pop(wallet, None)
        self._fetch_miss.pop((wallet, sig), None)
        self._owed_since.pop((wallet, sig), None)
        self._note_owed(wallet, sig, False)

    def _release_irrecoverable_sig(self, wallet: str, sig: str,
                                   misses: int, age: float,
                                   **extra) -> None:
        """A3: honest terminal verdict for one signature whose transaction
        never came back (pruned history, dropped tx): the obligation is
        released, the signature is marked settled so the poll's backlog
        bookkeeping and cursor can move past it, and ONE audit row names
        it. Nothing here pretends the swap was seen. ``extra`` (record
        X): more evidence, e.g. ``restored=True`` for a row released at
        restore because its persisted first miss is past the age cap."""
        self._fetch_finished(wallet, sig)
        self._claim((wallet, sig))
        self._remember(wallet, sig)
        self.irrecoverable_sig_total += 1
        self.audit.write(
            "ingest", "irrecoverable-sig", wallet=wallet,
            decision="irrecoverable", reason="transaction-fetch-miss-cap",
            evidence={"sig": sig, "misses": misses,
                      "age_s": round(age, 1),
                      "max_misses": FETCH_MISS_MAX,
                      "max_age_s": self.cursor_max_age_s,
                      "total": self.irrecoverable_sig_total, **extra},
        )

    def leader_fetch_per_min(self) -> int:
        """Part 5: the copy leaders' own per-minute limit
        (tracker.leader_fetch_per_min; absent = LEADER_FETCH_PER_MIN,
        0 = the leader lane is off and leaders ride the shared guard)."""
        raw = getattr(getattr(self.cfg, "tracker", None),
                      "leader_fetch_per_min", None)
        if raw is None:
            return LEADER_FETCH_PER_MIN
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return LEADER_FETCH_PER_MIN

    def _leader_lane(self, wallet: str) -> bool:
        """Does this wallet's WS signature take the leader lane? Read at
        every signature from the live priority, so a tier change at
        runtime (Part 4 demotes leader -> sensor with track(priority=50)
        and promotes back with 0) moves the wallet on its next
        signature, no restart. Unknown priority = copy tier (fail open,
        as the sensor caps do)."""
        return (self.leader_fetch_per_min() > 0
                and self.priorities.get(wallet, 0)
                < POLL_BACKGROUND_PRIORITY_MIN)

    def _defer_leader(self, wallet: str, sig: str, cause: str,
                      limit: int) -> None:
        """Part 5: a leader's signature the fast lane cannot take right
        now (over its per-minute limit, or the leader queue is full) is
        DELAYED, never dropped: owed to the wallet through the retry
        lane (durably, with its miss and age caps — the age clock starts
        here), so the poll fetches it as one of its owed rows, the
        cursor never commits past it and the gap sweep keeps the wallet
        until it lands (over-budget-leader names it while it waits). One
        ``ingest/defer leader-burst-delayed`` row each. A row already
        owed (a duplicate frame of a fetch still owed) is left as it is,
        without a second row."""
        key = (wallet, sig)
        overflow = self._fetch_retry_overflow.get(wallet)
        if key in self._fetch_retry or (overflow and sig in overflow):
            return
        by = self._policy_drops.setdefault(wallet, {})
        by[LEADER_DEFER_REASON] = by.get(LEADER_DEFER_REASON, 0) + 1
        self.leader_deferred_total += 1
        owed = sum(1 for w, _s in self._fetch_retry if w == wallet)
        owed += len(overflow or ())
        self.audit.write(
            "ingest", "defer",
            wallet=wallet,
            decision="defer",
            reason=LEADER_DEFER_REASON,
            evidence={"sig": sig, "cause": cause, "limit_per_min": limit,
                      "window_s": 60, "leader_queue": self.leaderq.qsize(),
                      "owed_before": owed,
                      "total": self.leader_deferred_total},
        )
        self._retry_fetch(wallet, sig, count_miss=False)

    def enqueue_sig(self, wallet: str, sig: str,
                    generation: int | None = None):
        """Non-blocking intake for the WebSocket feed.

        Flood guard: a hyperactive wallet (MEV bot doing 4 tx/s) must not
        monopolize the rate-limited fetch workers — past 12 sigs/min its
        further signatures are dropped for good (one audit row each) and
        everyone else stays realtime. Record AA: a dropped signature is
        a decided row, settled like a processed one, so the poll never
        spends its fetch slots on it either (the guard's budget saving
        used to be undone six rows a poll by the walk, and a wallet
        dropping more than that a poll never committed its cursor).

        Part 5 (2026-09-25): that guard and the shared queue are for
        sensor / watch / own-ws wallets. A copy leader (priority below
        POLL_BACKGROUND_PRIORITY_MIN) takes its own lane — ``leaderq``,
        drained by a dedicated worker, ``leader_fetch_per_min`` a wallet
        — so a leader burst never fills the shared queue and a sensor
        flood never starves a leader; over its limit (or with the leader
        queue full) a leader's signature is delayed and owed, never
        dropped (``_defer_leader``).
        """
        current_generation = self._wallet_generation.get(wallet)
        if generation is None:
            generation = current_generation
        if (generation != current_generation
                or (wallet, sig) in self.seen
                or wallet not in self.wallets):
            return
        now = time.monotonic()
        if self._leader_lane(wallet):
            limit = self.leader_fetch_per_min()
            burst = self._leader_burst.get(wallet)
            if burst is None or burst.maxlen != limit:
                burst = deque(burst or (), maxlen=limit)
                self._leader_burst[wallet] = burst
            if len(burst) == burst.maxlen and now - burst[0] < 60:
                self._defer_leader(wallet, sig, "per-minute-limit", limit)
                return
            try:
                self.leaderq.put_nowait((wallet, sig, generation))
            except asyncio.QueueFull:
                self._defer_leader(wallet, sig, "leader-queue-full", limit)
                return
            burst.append(now)
            return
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
            self._settle_dropped(wallet, sig, "wallet-burst-guard")
            return
        burst.append(now)
        try:
            self.sigq.put_nowait(
                (wallet, sig, generation))
        except asyncio.QueueFull:
            self.audit.write(
                "ingest", "drop",
                wallet=wallet,
                decision="drop",
                reason="signature-queue-full",
                evidence={"sig": sig},
            )
            self._settle_dropped(wallet, sig, "signature-queue-full")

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

    def _membership_current(self, wallet: str, generation: int | None) -> bool:
        return (generation is not None
                and self._wallet_generation.get(wallet) == generation)

    async def _emit(self, ev: WalletEvent, generation: int):
        if not self._membership_current(ev.wallet, generation):
            return
        ev._tracker_generation = generation
        self.feed.append(ev)
        del self.feed[:-FEED_MAX]
        for cb in self.listeners:
            if not self._membership_current(ev.wallet, generation):
                return
            res = cb(ev)
            if asyncio.iscoroutine(res):
                task = asyncio.create_task(res)
                tasks = self._listener_tasks.setdefault(ev.wallet, set())
                tasks.add(task)
                try:
                    await task
                except asyncio.CancelledError:
                    if not self._membership_current(ev.wallet, generation):
                        return
                    raise
                finally:
                    tasks.discard(task)
                    if not tasks:
                        self._listener_tasks.pop(ev.wallet, None)

    def _clock_skew_s(self) -> float:
        """Tolerated clock lead (pulsecheck.clock_skew_s, 60s): the one
        number the health checks and the event-age gate share."""
        pulse = getattr(self.cfg, "pulsecheck", None)
        try:
            return float(getattr(pulse, "clock_skew_s", 60.0) or 60.0)
        except (TypeError, ValueError):
            return 60.0

    def _flag_stale(self, ev: WalletEvent, origin: str) -> None:
        """Event-age gate (1C late events, 2026-09-01). Chain time older
        than tracker.max_event_age_s marks the event stale; it is still
        emitted so holdings bookkeeping stays truthful, and the trader
        refuses to act on it. ts 0/None = unknown = NOT stale (never
        guessed). Knob 0 = off: returns before touching the event."""
        limit = self.max_event_age_s
        if limit <= 0:
            return
        if not ev.ts:
            # 2026-09-09 (1C hole): blockTime missing. The age is UNKNOWN —
            # never guessed as 0. Under tracker.missing_blocktime_is_stale
            # (default true) the event is stale (holdings bookkeeping only,
            # never an entry) and the audit row says so in a typed way.
            if not bool(getattr(self.cfg.tracker,
                                "missing_blocktime_is_stale", True)):
                return
            ev.stale = True
            self.audit.write(
                "ingest", "stale-event",
                wallet=ev.wallet,
                mint=ev.mint,
                side=ev.side,
                decision="mark",
                reason="age-unknown",
                evidence={"age_s": None, "age": "unknown",
                          "max_age_s": limit, "sig": ev.sig,
                          "source": origin},
            )
            return
        age = time.time() - float(ev.ts)
        if age < -self._clock_skew_s():
            # K8 (2026-09-10): a chain stamp in the FUTURE is not fresh —
            # its age is unknowable, exactly like a missing one. Stale,
            # holdings bookkeeping only, audited by name (unbounded: a
            # bogus future blockTime should never happen).
            ev.stale = True
            self.audit.write(
                "ingest", "stale-event",
                wallet=ev.wallet,
                mint=ev.mint,
                side=ev.side,
                decision="mark",
                reason="future-blocktime",
                evidence={"lead_s": round(-age, 1),
                          "skew_s": self._clock_skew_s(),
                          "max_age_s": limit, "sig": ev.sig,
                          "source": origin},
            )
            return
        if age <= limit:
            return
        ev.stale = True
        now = time.monotonic()
        last = self._stale_audit_at.get(ev.wallet)
        if last is not None and now - last < 60:
            return                       # bounded: 1 row / wallet / 60s
        if len(self._stale_audit_at) > 2000:
            self._stale_audit_at.clear()
        self._stale_audit_at[ev.wallet] = now
        self.audit.write(
            "ingest", "stale-event",
            wallet=ev.wallet,
            mint=ev.mint,
            side=ev.side,
            decision="mark",
            reason="event-older-than-max-age",
            evidence={"age_s": round(age, 1), "max_age_s": limit,
                      "sig": ev.sig, "source": origin},
        )

    async def process_sig(self, wallet: str, sig: str,
                          generation: int | None = None,
                          origin: str = "unknown",
                          ) -> list[WalletEvent]:
        """Fetch one tx, parse the wallet's swaps, emit events past the dust bar.

        origin labels the ingest lane (ws / poll / gap-replay) for the
        stale-event audit only; it never changes what is emitted."""
        if generation is None:
            generation = self._wallet_generation.get(wallet)
        if not self._membership_current(wallet, generation):
            self._fetch_finished(wallet, sig)
            return []
        if self._mark_seen(wallet, sig):
            self._fetch_finished(wallet, sig)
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
            self._fetch_finished(wallet, sig)
            self._settle_dropped(wallet, sig, "sensor-wallet-cap")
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
                self._fetch_finished(wallet, sig)
                self._settle_dropped(wallet, sig, "sensor-fetch-cap")
                return []
            rpc = rung.rpc
        # the claim is "in flight" until it is settled: fetched AND
        # delivered, or released into the retry lane. The poll never reads
        # an in-flight claim as done (finding 1 + cold attack A2)
        self._fetch_in_flight.add((wallet, sig))
        try:
            try:
                tx = await rpc.transaction(sig)
                if (tx is None                     # confirmed-commitment lag
                        and not self._unsupported_version(rpc, sig, tx)):
                    await asyncio.sleep(1.2)
                    tx = await rpc.transaction(sig)
            except Exception as exc:
                # a raising fetch is a miss too: release the claim so the
                # poll retries it instead of leaving it "seen" and unfetched
                self.seen.pop((wallet, sig), None)
                self._retry_fetch(wallet, sig)
                self.audit.write(
                    "ingest", "miss",
                    wallet=wallet,
                    decision="retry-later",
                    reason="transaction-fetch-error",
                    evidence={"sig": sig, "error": repr(exc)[:120]},
                )
                return []
            if not self._membership_current(wallet, generation):
                self.seen.pop((wallet, sig), None)
                self._fetch_finished(wallet, sig)
                return []
            if self._unsupported_version(rpc, sig, tx):
                # 2026-09-21: JSON-RPC -32015 — the chain moved to a
                # transaction version this client does not ask for. A
                # client bug, not chain truth: its own reason, never a
                # miss toward the release cap, never irrecoverable; the
                # fetch stays owed (durably) for the fixed client. The
                # key is not benched either — it answered honestly.
                self.seen.pop((wallet, sig), None)
                self._retry_fetch(wallet, sig, count_miss=False)
                self.audit.write(
                    "ingest", "miss",
                    wallet=wallet,
                    decision="retry-later",
                    reason="unsupported-tx-version",
                    evidence={"sig": sig, "code": -32015,
                              "max_supported": MAX_TX_VERSION},
                )
                return []
            if rung is not None:
                rung.note_result(tx is not None)   # dead keys get benched
            if tx is None:
                # transient fetch failure: release the claim so polling
                # retries, otherwise the event is lost forever
                self.seen.pop((wallet, sig), None)
                self._retry_fetch(wallet, sig)
                self.audit.write(
                    "ingest", "miss",
                    wallet=wallet,
                    decision="retry-later",
                    reason="transaction-fetch-miss",
                    evidence={"sig": sig},
                )
                return []
            self._fetch_finished(wallet, sig)
            try:
                return await self._deliver(wallet, sig, tx, generation,
                                           origin)
            except Exception as exc:
                # cold attack A2: the transaction is in hand but the swap
                # never reached its listeners (price lookup, parser, hold
                # check or a listener raised). A claim that stays "seen"
                # here is a swap lost with the cursor committed past it:
                # release the claim, owe the fetch again, say so
                self.seen.pop((wallet, sig), None)
                self._retry_fetch(wallet, sig)
                self.audit.write(
                    "ingest", "miss",
                    wallet=wallet,
                    decision="retry-later",
                    reason="transaction-process-error",
                    evidence={"sig": sig, "error": repr(exc)[:120]},
                )
                return []
        finally:
            self._fetch_in_flight.discard((wallet, sig))

    async def _deliver(self, wallet: str, sig: str, tx, generation: int,
                       origin: str) -> list[WalletEvent]:
        """Parse a fetched transaction and emit its swaps (the part of
        process_sig after the fetch; any exception releases the claim)."""
        solp = await S.sol_price()
        if not self._membership_current(wallet, generation):
            self.seen.pop((wallet, sig), None)
            return []
        min_sol = self.cfg.tracker.min_sol_amount
        events = []
        for e in parse_swaps(tx, wallet, solp):
            # exits are often sliced small, and exits of mints we HOLD matter
            # at any size — the dust bar is asymmetric on purpose
            bar = min_sol * (0.4 if e["side"] == "SELL" else 1.0)
            if (e["sol_amount"] >= bar
                    or (e["side"] == "SELL" and self.hold_check(e["mint"]))):
                ev = WalletEvent(wallet=wallet, sig=sig, **e)
                self._flag_stale(ev, origin)
                events.append(ev)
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
            if not self._membership_current(wallet, generation):
                self.seen.pop((wallet, sig), None)
                return []
            await self._emit(ev, generation)
            if not self._membership_current(wallet, generation):
                self.seen.pop((wallet, sig), None)
                return []
        self._note_processed(wallet, sig)
        if origin == "ws":
            self._checkpoint_seen()
        return events

    def _checkpoint_seen(self) -> None:
        """P4 (2026-09-10): the durable seen window lands at every WS
        batch boundary — when the signature queue is drained — instead of
        only every 25 changes / 5 s, so a crash costs at most the batch
        still in flight (the store's own 25-change bound mid-burst)."""
        store = self.cursor_store
        if (store is None or not self.sigq.empty()
                or not self.leaderq.empty()):
            return
        now = time.monotonic()
        if now - self._seen_checkpoint_at < self.seen_checkpoint_min_s:
            return
        try:
            if store.flush(force=True, only_dirty=True):
                self._seen_checkpoint_at = now
        except Exception:
            pass            # bookkeeping never blocks the event path

    async def _worker(self, stop: asyncio.Event, lane: str = "shared"):
        """One fetch worker. ``lane`` "leader" (part 5) serves only the
        leaders' queue, so a sensor flood on the shared queue never
        starves a leader; a "shared" worker serves the shared queue and
        lends a hand to the leader queue only when the shared one is
        empty (idle capacity helps the leaders, never the reverse)."""
        while not stop.is_set():
            item = None
            if lane == "leader":
                try:
                    item = await asyncio.wait_for(self.leaderq.get(),
                                                  timeout=1.0)
                except asyncio.TimeoutError:
                    continue
            else:
                try:
                    item = self.sigq.get_nowait()
                except asyncio.QueueEmpty:
                    try:
                        item = self.leaderq.get_nowait()
                    except asyncio.QueueEmpty:
                        try:
                            item = await asyncio.wait_for(self.sigq.get(),
                                                          timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
            wallet, sig, generation = item
            try:
                await self.process_sig(wallet, sig, generation, origin="ws")
            except Exception:
                pass

    # ------------------------------------------------------------ polling

    async def poll_wallet(self, addr: str) -> list[WalletEvent]:
        generation = self._wallet_generation.get(addr)
        if not self._membership_current(addr, generation):
            return []
        last = self.cursor.get(addr)
        recovery_anchor = self._fetch_retry_gap.get(addr) if last is None else None
        if last is None and recovery_anchor is None:
            sigs = await self._signatures_page(
                addr, limit=POLL_SIGNATURE_PAGE)
            if not self._membership_current(addr, generation):
                return []
            if not sigs:
                # record X (2026-09-23): a wallet with no signature on
                # chain has nothing to baseline and nothing to commit;
                # it used to hold every gap to the catch-up timeout.
                # Reading its history to the end IS the proof that
                # nothing landed in the gap: the progress stamp, no
                # cursor. A wallet that HAS a cursor never takes this
                # path (an empty page for it proves nothing).
                if not self._retries_owed(addr):
                    self._cursor_committed_at[addr] = time.monotonic()
                return []
            latest = sigs[0]["signature"]
            latest_bt = sigs[0].get("blockTime")
            retries = [sig for wallet, sig in self._fetch_retry
                       if wallet == addr]
            overflow = self._fetch_retry_overflow.get(addr)
            if overflow:
                retries = list(overflow) + [sig for sig in retries
                                             if sig not in overflow]

            def ws_claim_in_flight() -> bool:
                # cold attack A5: a WS claim still fetching may yet miss
                # and become a retry; a baseline committed over it would
                # strand that retry below the cursor. Wait a poll.
                return any(wallet == addr
                           for wallet, _sig in self._fetch_in_flight)
            if not retries:
                if not ws_claim_in_flight():
                    self._commit_cursor(addr, latest, latest_bt,
                                        baseline=True)
                return []
            events: list[WalletEvent] = []
            for sig in retries[:self.cfg.tracker.max_tx_per_poll]:
                events += await self.process_sig(addr, sig, generation,
                                                 origin="poll")
            if (not any(wallet == addr for wallet, _sig in self._fetch_retry)
                    and addr not in self._fetch_retry_overflow
                    and not ws_claim_in_flight()
                    and self._membership_current(addr, generation)):
                self._commit_cursor(addr, latest, latest_bt, baseline=True)
            return events

        boundary = recovery_anchor or last
        backlog = self._poll_gap_rows.setdefault(addr, OrderedDict())
        if addr in self._poll_gap_ready and addr in self._poll_gap_latest:
            # cold attack A3: the walk reached the cursor on an earlier
            # poll but the wallet still owes fetches (or drains a long
            # backlog). Keep looking at the chain head every poll so what
            # the WS lane misses meanwhile joins the backlog under its
            # own head (record X); the cursor still never commits past
            # anything owed.
            if not await self._refresh_gap_head(addr, generation, backlog):
                return []
        if addr not in self._poll_gap_ready:
            # record X (2026-09-23): the walk reads up to
            # POLL_GAP_HEAD_PAGES pages in ONE poll. It read one page a
            # poll, so a cursor 1,450 rows down (a restored 27 h old
            # cursor, live) needed 58 polls — a day at the sensor
            # cadence — before a single row could drain. The per-page
            # rules are unchanged: an empty page below the cursor is a
            # consecutive strike, a page that moves the walk resets the
            # strikes, too many rows is a strike, a failed page leaves
            # the continuation at the last row read.
            cursor_found = False
            pages = 0
            while not cursor_found and pages < POLL_GAP_HEAD_PAGES:
                before = self._poll_gap_before.get(addr)
                try:
                    sigs = await self._signatures_page(
                        addr, limit=POLL_SIGNATURE_PAGE, **(
                            {"before": before} if before else {}))
                except TypeError:
                    # A nonstandard provider without pagination cannot
                    # prove gap recovery. Keep the cursor frozen rather
                    # than skip history.
                    return []
                pages += 1
                if not self._membership_current(addr, generation):
                    return []
                if not sigs:
                    if before is None:
                        return []
                    # cold attack A3.3 (round 4): an EMPTY page below the
                    # cursor means this provider's history ran out before
                    # the cursor was found (a cursor from another provider
                    # or a dropped fork). Returning here froze the walk
                    # forever: every later poll asked the same page, the
                    # head was never re-read, nothing was audited. It is
                    # a strike like a too-large gap; three in a row
                    # release the span (the rows the walk gathered above
                    # the empty page are NOT emitted: an audited
                    # irrecoverable release, A4.2(a)) and rebaseline at
                    # the head the walk started from, so the wallet polls
                    # normally again from there.
                    strikes = self._poll_gap_too_large.get(addr, 0) + 1
                    self._poll_gap_too_large[addr] = strikes
                    if strikes >= POLL_GAP_RESYNC_AFTER:
                        self._resync_irrecoverable_gap(
                            addr, boundary, strikes, generation,
                            reason="poll-gap-cursor-not-found")
                        return []
                    self.audit.write(
                        "ingest", "miss", wallet=addr,
                        decision="defer", reason="poll-gap-cursor-not-found",
                        evidence={"boundary": boundary, "below": before,
                                  "backlog": len(backlog),
                                  "strikes": strikes,
                                  "resync_after": POLL_GAP_RESYNC_AFTER},
                    )
                    return []
                if (before is None and recovery_anchor is None
                        and self._head_behind_cursor(addr, sigs)):
                    # record X (2026-09-23): the page's newest row is
                    # OLDER than the cursor this process holds — a
                    # provider view behind our own commit, or a cursor
                    # from a dropped fork. The cursor cannot be on this
                    # page or below it, so paging the whole history
                    # down (one page a poll, the old path) could only
                    # end in the same cursor-not-found release hours
                    # later. It is that strike NOW, consecutive like
                    # the empty page: a caught-up head resets it, three
                    # in a row release the span (audited) and
                    # rebaseline at this head. No progress stamp: a
                    # lagging view proves nothing about the gap.
                    self._poll_gap_latest[addr] = sigs[0]["signature"]
                    self._poll_gap_latest_bt[addr] = sigs[0].get("blockTime")
                    self._poll_gap_latest_at[addr] = time.monotonic()
                    strikes = self._poll_gap_too_large.get(addr, 0) + 1
                    self._poll_gap_too_large[addr] = strikes
                    if strikes >= POLL_GAP_RESYNC_AFTER:
                        self._resync_irrecoverable_gap(
                            addr, boundary, strikes, generation,
                            reason="poll-gap-cursor-not-found")
                        return []
                    self.audit.write(
                        "ingest", "miss", wallet=addr,
                        decision="defer", reason="poll-gap-cursor-not-found",
                        evidence={"boundary": boundary, "below": None,
                                  "head_behind_cursor": True,
                                  "head": sigs[0]["signature"],
                                  "head_block_time": sigs[0].get("blockTime"),
                                  "cursor_block_time": self._cursor_bt.get(addr),
                                  "backlog": len(backlog),
                                  "strikes": strikes,
                                  "resync_after": POLL_GAP_RESYNC_AFTER},
                    )
                    return []
                if addr not in self._poll_gap_latest:
                    self._poll_gap_latest[addr] = sigs[0]["signature"]
                    self._poll_gap_latest_bt[addr] = sigs[0].get("blockTime")
                    self._poll_gap_latest_at[addr] = time.monotonic()
                for row in sigs:
                    signature = row["signature"]
                    if signature == boundary:
                        cursor_found = True
                        if (recovery_anchor is not None
                                and row.get("err") is None):
                            backlog.setdefault(signature, row.get("blockTime"))
                        break
                    if row.get("err") is None:
                        backlog.setdefault(signature, row.get("blockTime"))
                    if len(backlog) > POLL_GAP_MAX:
                        backlog.popitem(last=True)
                        strikes = self._poll_gap_too_large.get(addr, 0) + 1
                        self._poll_gap_too_large[addr] = strikes
                        if strikes >= POLL_GAP_RESYNC_AFTER:
                            self._resync_irrecoverable_gap(
                                addr, boundary, strikes, generation)
                            return []
                        self.audit.write(
                            "ingest", "miss", wallet=addr,
                            decision="defer", reason="poll-gap-too-large",
                            evidence={"limit": POLL_GAP_MAX,
                                      "boundary": boundary,
                                      "strikes": strikes,
                                      "resync_after": POLL_GAP_RESYNC_AFTER},
                        )
                        return []
                if cursor_found:
                    self._poll_gap_before.pop(addr, None)
                    self._poll_gap_ready.add(addr)
                    self._poll_gap_too_large.pop(addr, None)
                else:
                    self._poll_gap_before[addr] = sigs[-1]["signature"]
                    # cold attack A4.2(b) (round 5): a page that arrived
                    # and moved the walk is not a strike. Strikes must be
                    # CONSECUTIVE: three transient empties spread over a
                    # long walk (each answered on the next poll) used to
                    # add up and release a span whose cursor was reachable
                    # all along. The too-large path returns before this
                    # line, so its own consecutive-strike rule is
                    # untouched.
                    self._poll_gap_too_large.pop(addr, None)
            if not cursor_found:
                return []               # the next poll pages on from here
            # record X: the walk's rows belong to the head it started from
            self._attach_heads(addr, backlog)

        events: list[WalletEvent] = []
        limit = self.cfg.tracker.max_tx_per_poll
        # record X: rows the WS lane already settled (live set, the
        # wallet's window, the restored window) leave the backlog BEFORE
        # the selection, so a settled row never costs a fetch slot; the
        # settle after the fetches catches what the WS lane finished
        # meanwhile (record T, #39). Owed and in-flight rows stay.
        for sig in list(backlog):
            if self._settled(addr, sig):
                backlog.pop(sig, None)
        # record AB: rows older than the age cap are released by policy,
        # never fetched (one audit row a poll)
        self._release_aged_rows(addr, backlog)
        # Pages arrive newest-first, but copy semantics require the leader's
        # earliest transaction first. Collect through the old cursor before
        # fetching, then drain the durable per-wallet backlog oldest-first.
        oldest_first = list(reversed(backlog))
        if recovery_anchor is not None:
            # There was no baseline when the bounded retry queue overflowed.
            # The anchor gives us an exact history boundary, so replay this
            # one recovery span strictly oldest-first before baselining.
            selected = oldest_first[:limit]
        else:
            overflow = self._fetch_retry_overflow.get(addr) or {}
            overflow_retry = [sig for sig in overflow if sig in backlog]
            main_retry_set = {
                sig for wallet, sig in self._fetch_retry if wallet == addr}
            main_retry = [sig for sig in oldest_first
                          if sig in main_retry_set and sig not in overflow]
            # a retry that sits BELOW the cursor (a claim the poll once
            # read as done, then missed) is still a fetch owed to this
            # wallet: drain it here, since the backlog is built above the
            # cursor and would never select it again
            stranded = [sig for wallet, sig in self._fetch_retry
                        if wallet == addr and sig not in backlog
                        and sig not in overflow]
            retry_set = set(overflow_retry) | set(main_retry) | set(stranded)
            fresh = [sig for sig in oldest_first if sig not in retry_set]
            retry_budget = max(0, limit - 1) if fresh else limit
            selected = (overflow_retry + main_retry + stranded)[:retry_budget]
            selected += fresh[:max(0, limit - len(selected))]
        origin = "gap-replay" if recovery_anchor is not None else "poll"
        for sig in selected:
            events += await self.process_sig(addr, sig, generation,
                                             origin=origin)
            if ((addr, sig) in self.seen
                    and (addr, sig) not in self._fetch_in_flight):
                # processed, or deliberately dropped. A claim whose fetch
                # is still in flight on the WS lane is NOT done: popping
                # it let the cursor commit past a fetch that then missed,
                # stranding its retry forever (audit 2026-09-21 finding 1)
                backlog.pop(sig, None)
        # contract attack 2026-09-21 (record T, #39): rows the WS lane had
        # already settled stayed in the backlog whenever they were not
        # among the <= max_tx_per_poll selected above, so a wallet adding
        # more than that many signatures per poll never drained, its
        # cursor never re-committed, and no wallet-ws gap could reach
        # RECOVERED (live: 0 of 29). Settle every backlog row the WS lane
        # finished; owed retries still hold the commit below.
        for sig in list(backlog):
            if self._settled(addr, sig):
                backlog.pop(sig, None)
        if self._membership_current(addr, generation):
            self._commit_settled_heads(addr, backlog)
        return events

    def _release_aged_rows(self, addr: str, backlog: OrderedDict) -> int:
        """record AB (2026-09-24): a backlog row more than cursor_max_age_s
        older than the newest head this walk has read is released by
        policy — settled (live, window, durable), popped, counted, one
        audit row a poll — instead of fetched. The bar is the one the
        restore path applies to a whole span ("older than max age is
        irrecoverable by policy, marked, never silent") and the owed-row
        release applies to a fetch that keeps missing; the walk's own
        rows had no such bar, so a cursor below hundreds of rows nobody
        decided (an old process's unsettled drops, marks a rebaseline
        trimmed) was held for ceil(rows / max_tx_per_poll) polls — live,
        20..30 h at the sensor cadence, every row 17 h old when fetched
        and marked stale on arrival, every gap meanwhile PARTIAL. Judged
        by block time against the head (chain time, not the wall clock:
        a lagging provider view releases less, never more). A row the
        wallet is still OWED keeps its own age clock (record X); an
        in-flight claim and a row without a block time are left alone."""
        max_age = float(self.cursor_max_age_s or 0.0)
        head_bt = self._poll_gap_latest_bt.get(addr)
        if max_age <= 0 or head_bt is None or not backlog:
            return 0
        try:
            head_bt = float(head_bt)
        except (TypeError, ValueError):
            return 0
        overflow = self._fetch_retry_overflow.get(addr) or {}
        aged: list[tuple[str, float]] = []
        for sig, bt in backlog.items():
            if bt is None:
                continue
            try:
                age = head_bt - float(bt)
            except (TypeError, ValueError):
                continue
            if age <= max_age:
                continue
            key = (addr, sig)
            if (key in self._fetch_retry or sig in overflow
                    or key in self._fetch_in_flight):
                continue
            aged.append((sig, float(bt)))
        if not aged:
            return 0
        for sig, _bt in aged:
            self._claim((addr, sig))
            self._note_processed(addr, sig)
            backlog.pop(sig, None)
        self.poll_gap_aged_total += len(aged)
        times = [bt for _sig, bt in aged]
        self.audit.write(
            "ingest", "miss", wallet=addr,
            decision="irrecoverable", reason="poll-gap-rows-older-than-max-age",
            evidence={"released": len(aged),
                      "oldest_block_time": min(times),
                      "newest_block_time": max(times),
                      "head_block_time": head_bt,
                      "max_age_s": max_age,
                      "boundary": (self.cursor.get(addr)
                                   or self._fetch_retry_gap.get(addr)),
                      "backlog_left": len(backlog),
                      "total": self.poll_gap_aged_total},
        )
        return len(aged)

    def _head_behind_cursor(self, addr: str, sigs: list) -> bool:
        """record X: is the head page's newest row older than the cursor
        this process holds? Judged by block time, only when both are
        known and the cursor row is not on the page."""
        cursor = self.cursor.get(addr)
        cursor_bt = self._cursor_bt.get(addr)
        head_bt = sigs[0].get("blockTime") if sigs else None
        if cursor is None or cursor_bt is None or head_bt is None:
            return False
        try:
            behind = float(head_bt) < float(cursor_bt)
        except (TypeError, ValueError):
            return False
        return behind and not any(row.get("signature") == cursor
                                  for row in sigs)

    def _attach_heads(self, addr: str, backlog: OrderedDict) -> list[dict]:
        """record X: every backlog row belongs to the head under which it
        was read. Rows not yet assigned (the walk's own rows, or the
        walker's rows after a head hand-off) join the newest head; a
        wallet without one gets a head for its current walk top."""
        segments = self._poll_gap_segments.setdefault(addr, [])
        if not segments:
            segments.append({
                "head": self._poll_gap_latest.get(addr),
                "bt": self._poll_gap_latest_bt.get(addr),
                "at": self._poll_gap_latest_at.get(addr, time.monotonic()),
                "sigs": set()})
        assigned: set[str] = set()
        for seg in segments:
            assigned |= seg["sigs"]
        segments[-1]["sigs"].update(
            sig for sig in backlog if sig not in assigned)
        return segments

    def _commit_settled_heads(self, addr: str, backlog: OrderedDict) -> None:
        """record X (2026-09-23): commit at the newest head whose rows —
        and every older head's rows — have all left the backlog, and
        nothing owed sits outside it. The walk used to commit only when
        the WHOLE backlog was empty, and under continuous WS-missed
        inflow (a burst-guarded wallet lands more rows a poll than the
        drain fetches) it never was: the cursor never moved and the gap
        never recovered. Rows above the committed head are the next
        head's business — the walk never chases the moving head. The
        stamp is the instant that head was READ (the proof instant the
        gap sweep compares with its dispatch). When no head remains the
        walk is over and its state is cleared as before."""
        segments = self._attach_heads(addr, backlog)
        done = -1
        for i, seg in enumerate(segments):
            if any(sig in backlog for sig in seg["sigs"]):
                break
            done = i
        if done < 0 or self._retries_owed(addr, backlog):
            return
        seg = segments[done]
        if not seg.get("head"):
            return
        del segments[:done + 1]
        self._fetch_retry_gap.pop(addr, None)     # the anchor is consumed
        if segments:
            # newer heads still drain: the walk stays ready at its top,
            # and (record AB) the settled rows above this head keep
            # their marks — nothing is trimmed below the newest head
            self._commit_cursor(addr, seg["head"], seg.get("bt"),
                                read_at=seg.get("at"), trim=False)
            return
        latest = self._poll_gap_latest.pop(addr, seg["head"])
        latest_bt = self._poll_gap_latest_bt.pop(addr, seg.get("bt"))
        self._poll_gap_latest_at.pop(addr, None)
        self._poll_gap_segments.pop(addr, None)
        self._poll_gap_rows.pop(addr, None)
        self._poll_gap_ready.discard(addr)
        self._commit_cursor(addr, latest, latest_bt, read_at=seg.get("at"))

    async def _refresh_gap_head(self, addr: str, generation,
                                backlog: OrderedDict) -> bool:
        """A3: the chain head for a wallet whose walk is already complete.
        Rows above the walk's head join the FRONT of the backlog (newest
        first, like the walk left it). True = go on to fetch this poll's
        selection; False = nothing to do this poll (membership lost, no
        page) or the rest of the span was handed to the exact walker.

        Re-attack V (2026-09-22, E1.30/E1.60/E1.threshold): in a real
        outage the in-gap rows are the rows the WS lane did NOT deliver,
        so the drain fetches them max_tx_per_poll at a time over several
        polls, and a busy wallet lands more than one page above the old
        head meanwhile. One head page then never found it; this method
        cleared the drained backlog and restarted the walk from the
        (moving) head — silently, and it never caught up (live: every
        gap-watch row for 7 days "pending", backlogs to 866). Now it
        pages DOWN with ``before`` until the old head is found (bounded
        by POLL_GAP_HEAD_PAGES pages / POLL_GAP_MAX rows), prepends what
        it passed, and keeps the drained backlog. Reaching the cursor
        instead (the old head is gone from this provider's history) is a
        complete walk: the backlog is rebuilt from what was read, in
        order, and the drain settles it as usual. Past the bound the
        walker resumes BELOW the last page read — a fixed continuation,
        never the moving head — and its own strike rules (too large,
        cursor not found) judge the rest. Both hand-offs write one audit
        row. The cursor still never commits while anything is owed (the
        caller's owed/in-flight/strike guards are untouched)."""
        latest = self._poll_gap_latest.get(addr)
        last = self.cursor.get(addr)
        anchor = self._fetch_retry_gap.get(addr) if last is None else None
        boundary = anchor or last
        read_at = time.monotonic()
        try:
            sigs = await self._signatures_page(addr, limit=POLL_SIGNATURE_PAGE)
        except TypeError:
            return False
        if not self._membership_current(addr, generation):
            return False
        if not sigs or sigs[0]["signature"] == latest:
            return True                 # nothing new above the head
        head = sigs[0]
        fresh: list[dict] = []
        found = at_cursor = False
        pages = 1
        last_below = None
        while True:
            for row in sigs:
                signature = row["signature"]
                if signature == latest:
                    found = True
                    break
                if boundary is not None and signature == boundary:
                    if anchor is not None and row.get("err") is None:
                        fresh.append(row)
                    at_cursor = True
                    break
                fresh.append(row)
            if found or at_cursor or not sigs:
                break
            last_below = sigs[-1]["signature"]
            if (pages >= POLL_GAP_HEAD_PAGES
                    or len(backlog) + len(fresh) > POLL_GAP_MAX):
                break
            try:
                sigs = await self._signatures_page(
                    addr, limit=POLL_SIGNATURE_PAGE, before=last_below)
            except TypeError:
                sigs = []
            pages += 1
            if not self._membership_current(addr, generation):
                return False
        if found:
            # record X: the rows read under this head are its own; the
            # older heads commit as their rows settle, whatever lands
            # above them meanwhile (attach the walk's rows to their
            # head BEFORE the new rows join the backlog)
            self._attach_heads(addr, backlog)
            for row in reversed(fresh):
                if row.get("err") is None:
                    backlog.setdefault(row["signature"], row.get("blockTime"))
                    backlog.move_to_end(row["signature"], last=False)
            self._poll_gap_segments[addr].append({
                "head": head["signature"], "bt": head.get("blockTime"),
                "at": read_at,
                "sigs": {row["signature"] for row in fresh
                         if row.get("err") is None}})
            self._poll_gap_latest[addr] = head["signature"]
            self._poll_gap_latest_bt[addr] = head.get("blockTime")
            self._poll_gap_latest_at[addr] = read_at
            return True
        # the old head is gone or beyond the bound: what was read is the
        # top of the span, in order. Rebuild the backlog from it (settled
        # rows are popped again by the seen test, owed ones stay owed) and
        # either finish here (the cursor was reached: a complete walk) or
        # let the walker continue from the fixed point this read reached.
        self.audit.write(
            "ingest", "miss", wallet=addr,
            decision="defer", reason="poll-gap-head-rewalk",
            evidence={"old_head": latest, "new_head": head["signature"],
                      "fresh": len(fresh), "pages": pages,
                      "backlog": len(backlog), "cursor_found": at_cursor,
                      "continue_below": None if at_cursor else last_below,
                      "page_limit": POLL_GAP_HEAD_PAGES,
                      "limit": POLL_GAP_MAX},
        )
        backlog.clear()
        for row in fresh:
            if row.get("err") is None:
                backlog.setdefault(row["signature"], row.get("blockTime"))
        self._poll_gap_latest[addr] = head["signature"]
        self._poll_gap_latest_bt[addr] = head.get("blockTime")
        self._poll_gap_latest_at[addr] = read_at
        # record X: one head for everything read from it; the walker's
        # rows below (when it continues) join this head too
        self._poll_gap_segments[addr] = [{
            "head": head["signature"], "bt": head.get("blockTime"),
            "at": read_at, "sigs": set(backlog)}]
        if at_cursor:
            return True
        self._poll_gap_ready.discard(addr)
        if last_below is not None:
            self._poll_gap_before[addr] = last_below
        else:
            self._poll_gap_before.pop(addr, None)
        return False

    def _resync_irrecoverable_gap(self, addr: str, boundary: str,
                                  strikes: int, generation, *,
                                  reason: str = "poll-gap-irrecoverable",
                                  ) -> None:
        """P6 (2026-09-10): the span between the stored cursor and the
        chain head is beyond POLL_GAP_MAX signatures — three polls in a
        row said so. Honest terminal verdict: one ``irrecoverable`` audit
        row naming the wallet and the backlog floor, the retry lanes for
        that span released, the cursor rebaselined to the page head seen
        at the start of the walk (BASELINE: baseline_only() reports it,
        so no gap sweep reads it as recovered), and normal polling
        resumes from there. Nothing here pretends the span was replayed.
        ``reason`` (A3.3, round 4): the same release for a walk whose
        cursor this provider's history does not hold (backlog = what the
        walk gathered above the empty page, not a floor)."""
        backlog = len(self._poll_gap_rows.pop(addr, ()))
        at_least = (max(backlog, POLL_GAP_MAX)
                    if reason == "poll-gap-irrecoverable" else backlog)
        latest = self._poll_gap_latest.pop(addr, None)
        latest_bt = self._poll_gap_latest_bt.pop(addr, None)
        self._poll_gap_latest_at.pop(addr, None)
        self._poll_gap_segments.pop(addr, None)
        self._poll_gap_before.pop(addr, None)
        self._poll_gap_ready.discard(addr)
        self._poll_gap_too_large.pop(addr, None)
        self._fetch_retry_gap.pop(addr, None)
        released = 0
        for sig in list(self._fetch_retry_overflow.get(addr) or ()):
            self._fetch_finished(addr, sig)
            released += 1
        for key in [key for key in self._fetch_retry if key[0] == addr]:
            self._fetch_finished(*key)
            released += 1
        self.poll_gap_irrecoverable_total += 1
        self.audit.write(
            "ingest", "miss", wallet=addr,
            decision="irrecoverable", reason=reason,
            evidence={"limit": POLL_GAP_MAX, "boundary": boundary,
                      "backlog_at_least": at_least,
                      "strikes": strikes, "retries_released": released,
                      "rebaselined_to": latest,
                      "total": self.poll_gap_irrecoverable_total},
        )
        if latest and self._membership_current(addr, generation):
            # record AB: the walk-start head is hours old by now and the
            # rows the WS lane delivered above it are settled; a trim
            # here forgot them and the next walk fetched them again
            self._commit_cursor(addr, latest, latest_bt, baseline=True,
                                trim=False)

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

    def next_poll_slice(self, wallets: list[str], ws_live: bool) -> list[str]:
        """Return one interval-bounded part of a persistent fair rotation."""
        wallets = list(dict.fromkeys(wallets))
        active = set(wallets)
        self._poll_pending = deque(
            wallet for wallet in self._poll_pending if wallet in active)
        self._poll_cycle_members.intersection_update(active)

        additions = [wallet for wallet in wallets
                     if wallet not in self._poll_cycle_members]
        order = {wallet: index for index, wallet in enumerate(wallets)}
        additions.sort(key=lambda wallet: (
            self.priorities.get(wallet, 100), order[wallet]))
        self._poll_pending.extend(additions)
        self._poll_cycle_members.update(additions)
        self._poll_pending = deque(sorted(
            self._poll_pending,
            key=lambda wallet: self.priorities.get(wallet, 100)))

        if not self._poll_pending:
            self._poll_cycle_members.clear()
            additions = sorted(wallets, key=lambda wallet: (
                self.priorities.get(wallet, 100), order[wallet]))
            self._poll_pending.extend(additions)
            self._poll_cycle_members.update(additions)

        interval = float(self.cfg.tracker.fallback_poll_s if ws_live
                         else self.cfg.tracker.poll_interval_s)
        pace = self.poll_pace(len(wallets), ws_live)
        observed_rpc = (self._poll_duration_total / self._poll_duration_count
                        if self._poll_duration_count else 0.0)
        budget = max(1, int(interval / (pace + observed_rpc)))
        pending = list(self._poll_pending)
        # reconnect catch-up (1D): gap-affected wallets ride the front of
        # the next slices INSIDE the same budget — the slice size and pace
        # are unchanged, so the interval bound and the reported full-sweep
        # bound both still hold; only the rotation order moves.
        selected = []
        # 2026-09-09: per-slice cap too — several gaps (primary + mirror
        # legs each report one; a flapping socket reports many) can queue
        # more than one gap's cap, and the whole queue used to ride one
        # slice, starving the rotation for that slice
        urgent_cap = min(budget, max(0, int(self.catchup_max_per_epoch)))
        while self._catchup_pending and len(selected) < urgent_cap:
            wallet = self._catchup_pending.popleft()
            if wallet in active and wallet not in selected:
                selected.append(wallet)
        if selected:
            chosen = set(selected)
            pending = [wallet for wallet in pending if wallet not in chosen]
        for _ in range(min(budget - len(selected), len(pending))):
            index = 0
            first_priority = self.priorities.get(pending[0], 100)
            if (first_priority < POLL_BACKGROUND_PRIORITY_MIN
                    and self._poll_priority_burst >= POLL_PRIORITY_BURST_MAX):
                index = next((position for position, wallet in enumerate(pending)
                              if self.priorities.get(wallet, 100)
                              >= POLL_BACKGROUND_PRIORITY_MIN), 0)
            wallet = pending.pop(index)
            selected.append(wallet)
            if (self.priorities.get(wallet, 100)
                    < POLL_BACKGROUND_PRIORITY_MIN):
                self._poll_priority_burst += 1
            else:
                self._poll_priority_burst = 0
        self._poll_pending = deque(pending)
        if not self._poll_pending:
            self._poll_cycle_members.clear()
        return selected

    def poll_health(self, ws_live: bool, now: float | None = None) -> dict:
        """Rate-bound full coverage and oldest per-wallet fallback age."""
        now = time.monotonic() if now is None else now
        wallets = list(self.wallets)
        pace = self.poll_pace(len(wallets), ws_live)
        ages = [max(0.0, now - self._wallet_polled_at.get(
            wallet, self._wallet_tracked_at.get(
                wallet, self._poll_started_at))) for wallet in wallets]
        observed_rpc = (self._poll_duration_total / self._poll_duration_count
                        if self._poll_duration_count else 0.0)
        return {
            "estimated_full_sweep_s": len(wallets) * (pace + observed_rpc),
            "estimate_warmed": self._poll_duration_count > 0,
            "pace_only_lower_bound_s": len(wallets) * pace,
            "observed_rpc_avg_s": observed_rpc,
            "oldest_wallet_poll_age_s": max(ages, default=0.0),
            "wallets_never_polled": sum(
                wallet not in self._wallet_polled_at for wallet in wallets),
        }

    def report_poll_health(self, ws_live: bool,
                           now: float | None = None) -> dict:
        health = self.poll_health(ws_live, now=now)
        self.audit.write(
            "ingest", "poll-health",
            decision="observe",
            reason="rate-bound-fallback",
            evidence=health,
        )
        return health

    async def run(self, stop: asyncio.Event):
        """Fast-path workers plus globally paced fallback polling.

        The configured interval bounds each membership snapshot, not full
        roster recovery. `poll_health` exposes that longer rate-bound time.
        """
        workers = [asyncio.create_task(self._worker(stop))
                   for _ in range(WORKERS)]
        workers += [asyncio.create_task(self._worker(stop, lane="leader"))
                    for _ in range(LEADER_WORKERS)]
        try:
            while not stop.is_set():
                wallets = list(self.wallets)
                if not wallets:
                    await asyncio.sleep(2)
                    continue
                ws_live = self.ws is not None and self.ws.connected
                per = self.poll_pace(len(wallets), ws_live)
                self.report_poll_health(ws_live)
                for addr in self.next_poll_slice(wallets, ws_live):
                    if stop.is_set():
                        return
                    poll_started = time.monotonic()
                    poll_generation = self._wallet_generation.get(addr)
                    try:
                        await self.poll_wallet(addr)
                    except PollIncomplete:
                        pass    # no page came back: NOT a completed poll,
                                # no stamp (replay_pending says why)
                    except Exception:
                        pass                       # one bad wallet never kills the loop
                    else:
                        if self._membership_current(addr, poll_generation):
                            self._note_polled(addr)
                    finally:
                        self._poll_duration_total += max(
                            0.0, time.monotonic() - poll_started)
                        self._poll_duration_count += 1
                        self.polls += 1
                    await asyncio.sleep(per)
        finally:
            for w in workers:
                w.cancel()
            if self.cursor_store is not None:
                # clean shutdown forces a checkpoint: the durable cursors
                # are exactly the poll-committed boundaries at stop time
                self.cursor_store.flush(force=True)


async def _history_page(rpc: Rpc, addr: str, **opts) -> list | None:
    """One signature page for the history walker, or None when the call
    did not complete. Rpc.signatures_page tells a failed call from an
    empty page; a plain signatures() double cannot, so its list is
    returned as is and the caller treats an empty FIRST page as unproven
    (cold attack B1(2), 2026-09-21: a dead RPC was cached as "empty
    history, whole window covered" and the wallet was graded on its
    newest page forever)."""
    paged = getattr(rpc, "signatures_page", None)
    if paged is not None:
        return await paged(addr, **opts)
    return await rpc.signatures(addr, **opts)


def _stamp_event_ts(events: list[dict], bt: float) -> list[dict] | None:
    """Cold attack B4.2 (round 5): an event's own time comes from the
    fetched TRANSACTION (parse_swaps reads tx.blockTime, "null if not
    available"), while the walk placed the row by the SIGNATURE row's
    time. A transaction without one handed the swap out at ts 0 (graded
    as 1970), cached it at 0 under a floor that said "covered", and the
    next process's prune deleted it: the warm path then served the rest
    as the whole history. The signature row's time is the event's time
    when the transaction has none. None = an event still has no time at
    all (the caller treats the row as a hole, never a row cached at 0)."""
    for e in events:
        if not e.get("ts"):
            e["ts"] = float(bt or 0)
    if any(not e.get("ts") for e in events):
        return None
    return events


async def _cache_serve(rpc: Rpc, cache, addr: str, horizon: float,
                       max_swaps: int, solp: float,
                       tx_chunk_size: int) -> list[WalletEvent] | None:
    """Serve a wallet's history from the event cache after a cheap top-up.

    None = cache can't serve (never walked, window deeper than coverage,
    or too much new activity since the cursor) — caller does the cold walk,
    which itself repopulates the cache.
    """
    from . import walletcache as wc_mod
    FRESH_SIG_PAGE = wc_mod.FRESH_SIG_PAGE
    cur = cache.cursor(addr)
    if cur is None:
        return None
    newest_sig, _newest_ts, floor_ts = cur
    if floor_ts > horizon:
        return None                    # caller wants deeper than we covered
    sigs = await _history_page(rpc, addr, limit=FRESH_SIG_PAGE)
    if sigs is None:
        return None                    # the call did not complete: the
                                       # cold walk decides, never the cache
    fresh: list[dict] = []
    # cold attack B3.2 (round 4): an empty-history cursor ("") used to
    # read as "all rows fresh" whatever their number, so a wallet that
    # traded 120 times after a proven-empty walk was topped up with the
    # newest page and served, floor 0, as complete forever. A full page
    # above an empty cursor is more than the top-up may vouch for: the
    # cold walk decides, exactly like a full page above a real cursor.
    found = not newest_sig and len(sigs) < FRESH_SIG_PAGE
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
    if any(r.get("blockTime") is None for r in fresh) or (
            sigs and sigs[0].get("blockTime") is None):
        # cold attack B3.1 (round 4): a row whose block time the node
        # does not know cannot be placed on the coverage ruler; the cold
        # walk records the honest edge above it, the cache never stamps
        # a cursor at time 0
        return None
    if fresh and wc_mod.READ_ONLY:
        # cold attack B4.1 (round 5): a viewer's cache takes no writes
        # (F3.1), so the fresh rows fetched here would be parsed and
        # thrown away while the cached, older rows were served as the
        # whole history — a hole at the top, graded as complete. The cold
        # walk decides instead (it returns its own events; its Recorder's
        # writes are the same no-ops). Nothing is fetched here first.
        return None
    good = [(r["signature"], float(r["blockTime"]))
            for r in fresh if r.get("err") is None]
    if good:
        txs = await transactions_for_signatures(rpc, [s for s, _ in good],
                                                chunk_size=tx_chunk_size)
        if any(tx is None for tx in txs):
            return None    # transient fetch miss: don't advance the cursor
                           # past a tx we never parsed — cold walk recovers
        parsed = []
        for (sig, bt), tx in zip(good, txs):
            evs = _stamp_event_ts(parse_swaps(tx, addr, solp), bt)
            if evs is None:
                return None    # B4.2: an event with no time at all is a
                               # hole, never a row cached at 1970
            parsed.append((sig, evs))
        for sig, evs in parsed:
            cache.add_events(addr, sig, evs)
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
            if not items and taken == 0:
                # cold attack B3.2 (round 4): an empty FIRST page from the
                # fast path is what a `{}` / null-data reply turns into —
                # not a proven empty history. The classic walk below
                # proves emptiness (or not) with a signatures page.
                page_ok = False
                break
            page_ok = True
            for item in items:
                sigs_ = (item.get("transaction") or {}).get("signatures") or []
                sig = sigs_[0] if sigs_ else "?"
                raw_bt = item.get("blockTime")
                if raw_bt is None:
                    # cold attack B3.1 (round 4): block time unknown — the
                    # row cannot be placed against the horizon or the
                    # floor. Coverage stops above it; the walk goes on
                    # for the events below, none of which extend coverage
                    rec.incomplete = True
                    taken += 1
                    continue
                bt = float(raw_bt)
                rec.note_sig(sig, bt)
                if bt < horizon:
                    return done(True)
                taken += 1
                evs = _stamp_event_ts(parse_swaps(item, addr, solp), bt)
                if evs is None:
                    rec.incomplete = True      # B4.2: no time at all — a hole
                    continue
                if not rec.incomplete:
                    rec.note_covered(bt)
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
    proves_empty = getattr(rpc, "signatures_page", None) is not None
    while len(out) < max_swaps and fetched < max_tx:
        sigs = await _history_page(rpc, addr, limit=50, before=before)
        if sigs is None:
            # the call did not complete (circuit open, transport error,
            # 429): a hole, never a bottom — coverage stops above it
            # (B1(2)); with nothing above it no cursor is recorded at all
            rec.incomplete = True
            break
        if not sigs:
            if before is None and proves_empty:
                rec.hit_bottom = True     # a proven empty history; a plain
                                          # signatures() double cannot
                                          # prove it, so nothing is cached
            break
        todo: list[str] = []
        # (block time, signature-or-None) newest-first: coverage is granted
        # only once a row's events are actually in hand, in page order, so
        # a transient fetch miss caps the floor ABOVE the missing tx
        # (audit 2026-09-21 finding 2 — the warm path already refuses to
        # advance past a None tx; the cold walk cached the hole as covered)
        rows: list[tuple[float | None, str | None]] = []
        reached = False
        capped = False
        for row in sigs:
            before = row["signature"]
            raw_bt = row.get("blockTime")
            if raw_bt is None:
                # cold attack B3.1 (round 4): "null if not available" is
                # not the year 1970. Reading it as 0 ended the walk at
                # the horizon and cached the rows below as covered; the
                # row is a hole instead — coverage stops above it, the
                # walk continues, the next call re-walks the top
                rows.append((None, None))
                continue
            bt = float(raw_bt)
            rec.note_sig(row["signature"], bt)
            if bt < horizon:
                reached = True
                break
            if fetched >= max_tx or len(out) >= max_swaps:
                capped = True
                break
            if row.get("err") is not None:
                rows.append((bt, None))    # failed tx = provably no events
                continue
            rows.append((bt, row["signature"]))
            todo.append(row["signature"])
            fetched += 1
        txs = await transactions_for_signatures(
            rpc, todo, chunk_size=tx_chunk_size)
        fetched_tx = dict(zip(todo, txs))
        for bt, sig in rows:
            if bt is None:
                rec.incomplete = True      # unknown block time: a hole
                continue
            if sig is None:
                if not rec.incomplete:
                    rec.note_covered(bt)
                continue
            tx = fetched_tx.get(sig)
            if tx is None:
                rec.incomplete = True      # hole: floor stops above it
                continue
            evs = _stamp_event_ts(parse_swaps(tx, addr, solp), bt)
            if evs is None:
                rec.incomplete = True      # B4.2: no time at all — a hole
                continue
            if not rec.incomplete:
                rec.note_covered(bt)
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
