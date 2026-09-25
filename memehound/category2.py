"""Category 2 worker spine (spec 2J + 2E frame + 2C offload).

One runtime with its own lifecycle, its own bounded priority set, and
crash isolation: slow RugCheck/GMGN/holder/round-trip/tape work runs on
THIS clock, never on discovery's. Phase B2 ships the SLOW lane's cargo —
the enrichment refresh scan() used to await inline — behind
category2.enrichment_offloaded; the class ordering and the lane frame
already exist so Phase C can drop Fomo streaming into the immediate/fast
lanes without reshaping anything here.

Concurrency law: the runtime reuses the scanner's ONE Enricher instance,
its caches and its Semaphore(4) — and GMGN CLI subprocesses stay behind
the process-global Semaphore(1) in sources.py regardless of who awaits
them. The offload adds no new provider parallelism; it only takes the
waiting off the discovery clock. Per-scan quotas (gmgn deep_max_per_scan,
radar gecko_tape_max_per_scan) become per-CYCLE quotas at the same
cadence (scan_interval_s), so aggregate GMGN/gecko load cannot rise.
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from dataclasses import dataclass

from . import field_provenance, safety

# 2E priority classes, strict order.
CLASS_POSITION = 1
CLASS_PENDING = 2
CLASS_CANDIDATE = 3
CLASS_MENTION = 4
CLASS_WATCHLIST = 5
CLASS_FOMO_TREND = 6
CLASS_NAMES = {
    CLASS_POSITION: "position", CLASS_PENDING: "pending",
    CLASS_CANDIDATE: "candidate", CLASS_MENTION: "mention",
    CLASS_WATCHLIST: "watchlist", CLASS_FOMO_TREND: "fomo-trending",
}
# positions/pending have reserved headroom: never shed, always admitted
PROTECTED_MAX_CLASS = CLASS_PENDING

# 2E cadence lanes. B2 serves only "slow" (enrichment refresh); the other
# three exist as frame so Phase C adds cargo without reshaping health or
# serving structure.
LANES = ("immediate", "fast", "normal", "slow")
LANE_SLOW = "slow"

DEFAULT_QUEUE_BOUND = 64
# ---- producer knobs (PRODUCERS round). Classes 1/2/4/5/6 are fed on THIS
# runtime's clock from state that already exists — no new I/O sources.
# Position refresh is capped per cycle and cooled per mint so held coins
# get their 2E slow-lane security/rug/holder/roundtrip refresh WITHOUT
# monopolizing the queue away from discovery candidates.
DEFAULT_POSITIONS_REFRESH_PER_CYCLE = 2
DEFAULT_POSITION_REFRESH_MIN_S = 300.0
# class-4 recency: the AG combo study's lever was "called <= 60 min ago"
# (+$335 inside the hour, ~nothing after) — older marks are history, not
# a reason to spend an enrichment seat
MENTION_RECENT_S = 3600.0
# class-6 spare capacity: trending may only fill the queue's idle half —
# it must never compete with discovery for the contended half
TREND_SPARE_CAPACITY_DIVISOR = 2
# classes with a producer in this runtime (3 stays the scan seam's)
PRODUCER_CLASSES = (CLASS_POSITION, CLASS_PENDING, CLASS_MENTION,
                    CLASS_WATCHLIST, CLASS_FOMO_TREND)
# one hung provider must not freeze the slow lane forever: GMGN deep is
# ~85s worst case for one token (4 CLI calls behind the global
# Semaphore(1)), so the per-item ceiling sits above that with margin
SERVE_TIMEOUT_S = 150.0
CRASH_BACKOFF_CAP_S = 300.0
HEALTH_INTERVAL_S = 10.0
CATEGORY2_HEALTH_FILE = "category2-health.json"
# Round-2 repair 2026-09-09: an ARMED producer class that has produced
# nothing for longer than this is listed in health's starved_classes
# (fomo-trending produced 7 items in 20 min under the idle-half rule and
# nothing showed it). category2.class_idle_alert_s overrides.
DEFAULT_CLASS_IDLE_ALERT_S = 600.0
CATEGORY2_HEALTH_MAX_BYTES = 64 * 1024


def _secret_values(cfg) -> tuple[str, ...]:
    """Credential strings that must never reach the health file, even
    embedded inside a provider exception message. Longest first so a
    nested match cannot leave a suffix behind."""
    values = []
    for key in ("gmgn_key", "jupiter_key", "jupiter_key_2", "birdeye_key",
                "rpc_url", "rpc_url_2"):
        values.append(str(getattr(cfg, key, "") or ""))
    jupiter = getattr(cfg, "jupiter", None)
    values.append(str(getattr(jupiter, "developer_key", "") or ""))
    values.extend(str(v or "") for v in
                  (getattr(jupiter, "free_keys", None) or []))
    values.append(str(getattr(getattr(cfg, "alerts", None),
                              "webhook_url", "") or ""))
    values.append(str(getattr(getattr(cfg, "alchemy", None),
                              "grader_url", "") or ""))
    values.append(str(getattr(getattr(cfg, "grade", None),
                              "rpc_url", "") or ""))
    values.append(str(getattr(getattr(cfg, "dune", None),
                              "api_key", "") or ""))
    return tuple(sorted({v for v in values if len(v) >= 6},
                        key=len, reverse=True))


@dataclass
class _QueueItem:
    mint: str
    klass: int
    seq: int
    submitted_at: float
    receipt: object | None = None


class Category2Queue:
    """The prioritized mint set (2E): one bounded queue, one row per mint.

    Admission law: dedupe keeps the highest class already queued (class
    only ever rises, arrival age kept). At the bound, the shed victim is
    the WORST sheddable row — highest class number first, newest arrival
    within it — and only when it sits strictly below the incoming
    priority; an incoming row no better than everything present sheds
    itself. Classes 1-2 are never victims and always admit: when nothing
    sheddable exists they grow past the bound (that overflow is capped by
    position count, not by trending volume). Every shed is counted by
    class."""

    def __init__(self, bound: int = DEFAULT_QUEUE_BOUND):
        self.bound = max(1, int(bound))
        self._items: dict[str, _QueueItem] = {}
        self._seq = 0
        self.admitted = 0
        self.deduped = 0
        self.upgraded = 0
        self.shed_by_class: dict[int, int] = {}

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, mint: str) -> bool:
        return mint in self._items

    def _serve_order(self) -> list[_QueueItem]:
        return sorted(self._items.values(),
                      key=lambda item: (item.klass, item.seq))

    def entries(self) -> list[tuple[str, int]]:
        return [(item.mint, item.klass) for item in self._serve_order()]

    def depth_by_class(self) -> dict[int, int]:
        depth: dict[int, int] = {}
        for item in self._items.values():
            depth[item.klass] = depth.get(item.klass, 0) + 1
        return depth

    def _count_shed(self, klass: int) -> None:
        self.shed_by_class[klass] = self.shed_by_class.get(klass, 0) + 1

    def _shed_victim(self, incoming_klass: int) -> _QueueItem | None:
        worst = None
        for item in self._items.values():
            if item.klass <= PROTECTED_MAX_CLASS:
                continue                    # positions/pending: never shed
            if worst is None or (item.klass, item.seq) > (worst.klass,
                                                          worst.seq):
                worst = item
        if worst is None:
            return None
        if (incoming_klass <= PROTECTED_MAX_CLASS
                or worst.klass > incoming_klass):
            return worst
        return None

    def submit(self, mint: str, klass: int, *, receipt: object | None = None,
               now: float | None = None) -> str:
        klass = min(CLASS_FOMO_TREND, max(CLASS_POSITION, int(klass)))
        now = time.time() if now is None else float(now)
        held = self._items.get(mint)
        if held is not None:
            if receipt is not None:
                held.receipt = receipt      # freshest seat provenance rides
            if klass < held.klass:
                held.klass = klass
                self.upgraded += 1
                return "upgraded"
            self.deduped += 1
            return "deduped"
        if len(self._items) >= self.bound:
            victim = self._shed_victim(klass)
            if victim is not None:
                del self._items[victim.mint]
                self._count_shed(victim.klass)
            elif klass > PROTECTED_MAX_CLASS:
                self._count_shed(klass)
                return "shed"
            # else: protected class over an unsheddable queue — reserved
            # headroom, admit past the bound
        self._seq += 1
        self._items[mint] = _QueueItem(mint, klass, self._seq, now, receipt)
        self.admitted += 1
        return "admitted"

    def take(self, n: int) -> list[_QueueItem]:
        served = self._serve_order()[:max(0, int(n))]
        for item in served:
            del self._items[item.mint]
        return served


class Category2Runtime:
    """2J: the worker lifecycle. app.py constructs it only when
    category2.enabled, starts run(stop) with the other workers, and the
    same shutdown finally cancels it. scan() calls submit() inline —
    submit never raises into the discovery clock (providers guarded,
    queue ops pure) — and everything network-shaped happens only inside
    _cycle on this runtime's own task."""

    def __init__(self, cfg, scanner, *, positions_fn=None, pending_fn=None,
                 trader=None, kolbook=None, log=None):
        self.cfg = cfg
        self.scanner = scanner
        c2cfg = getattr(cfg, "category2", None)
        self.queue = Category2Queue(int(
            getattr(c2cfg, "queue_bound", DEFAULT_QUEUE_BOUND)
            or DEFAULT_QUEUE_BOUND))
        self.positions_fn = positions_fn
        self.pending_fn = pending_fn
        # producer state owners (PRODUCERS round): the trader carries
        # second_look + the AG stamp index, the kolbook carries the X
        # mention sightings. Read-only here — the destructive drains
        # (x_first_mints, agbook.mints) stay the scanner's alone.
        self.trader = trader
        self.kolbook = kolbook
        self.log = log or (lambda *_a, **_k: None)
        # producers arm ONLY under category2.enabled: dark builds nothing
        # and produce() touches no provider at all
        self._producers_armed = bool(getattr(c2cfg, "enabled", False))
        self.produced_by_class = {klass: 0 for klass in PRODUCER_CLASSES}
        self.producer_errors = 0
        self._produced_at: dict[str, float] = {}
        # per-class idle visibility (round 2): when each producer last
        # RAN and when it last produced >= 1 item; None = never since boot
        self.started_at = time.time()
        self.class_last_run_at = {klass: None for klass in PRODUCER_CLASSES}
        self.class_last_produced_at = {
            klass: None for klass in PRODUCER_CLASSES}
        # cold review 2026-09-10 (F4): the scan seam (class 3, candidate)
        # has no producer, so it gets its own row — when the scan last
        # submitted to it and when the slow lane last served an item
        self.seam_submitted = 0
        self.seam_served = 0
        self.seam_last_submitted_at: float | None = None
        self.seam_last_served_at: float | None = None
        self.class_idle_alert_s = max(1.0, float(
            getattr(c2cfg, "class_idle_alert_s", DEFAULT_CLASS_IDLE_ALERT_S)
            or DEFAULT_CLASS_IDLE_ALERT_S))
        self.positions_refresh_per_cycle = max(1, int(
            getattr(c2cfg, "positions_refresh_per_cycle",
                    DEFAULT_POSITIONS_REFRESH_PER_CYCLE)
            or DEFAULT_POSITIONS_REFRESH_PER_CYCLE))
        self.position_refresh_min_s = max(0.0, float(
            getattr(c2cfg, "position_refresh_min_s",
                    DEFAULT_POSITION_REFRESH_MIN_S)
            or DEFAULT_POSITION_REFRESH_MIN_S))
        self.served = 0
        self.expired = 0
        self.enrich_ok = 0
        self.enrich_fail = 0
        self.crashes = 0
        self.cycles = 0
        self.health_write_errors = 0
        self.last_error = ""
        self._crash_streak = 0
        self.lane_stats = {
            lane: {"last_cycle_at": None, "last_cycle_s": None, "served": 0}
            for lane in LANES}
        self._secrets = _secret_values(cfg)
        self.defer_shadow_context = False
        self._context_entries = None
        self.context_stats = dict(cycles=0, errors=0, batches_replaced=0,
                                  last_prepared_at=None)
        # phase C (2D): the fomo attach rides THIS runtime's lifecycle on
        # its own slow cadence — flag off builds nothing, and the attacher
        # inherits the runtime's credential scrub for its error strings
        self.fomo = None
        if bool(getattr(c2cfg, "fomo_evidence", False)):
            from .fomo_evidence import FomoEvidenceAttacher
            self.fomo = FomoEvidenceAttacher(cfg, scanner,
                                             err_fn=self._err)
        # phase D (2G SHADOW): the scan's post-rank hook enqueues each
        # cycle's captured outputs here; assembly runs on _shadow_loop,
        # this runtime's own task. Flag off builds nothing. The records
        # are consumed by NOTHING — category 3 wiring (evidence_serving)
        # is a later phase, after live soak.
        self.shadow = None
        if bool(getattr(c2cfg, "evidence_shadow", False)):
            from .evidence_shadow import EvidenceShadow
            self.shadow = EvidenceShadow(cfg, scanner, err_fn=self._err,
                routes_fn=getattr(trader, "route_evidence", None))
        self.monitor = None
        if bool(getattr(c2cfg, "opportunity_monitor", False)):
            from .opportunity_runtime import OpportunityMonitor
            self.monitor = OpportunityMonitor(cfg, scanner,
                positions_fn=positions_fn, trader=trader, kolbook=kolbook,
                fomo=self.fomo)

    # ------------------------------------------------------------ admission

    def _true_class(self, mint: str, klass: int) -> int:
        """Positions and pending exits outrank whatever class the producer
        claimed (2E classes 1-2). A broken provider downgrades to the
        submitted class instead of breaking admission — submit runs on the
        discovery clock."""
        try:
            if (self.positions_fn is not None
                    and mint in (self.positions_fn() or ())):
                return CLASS_POSITION
            if (self.pending_fn is not None
                    and mint in (self.pending_fn() or ())):
                return min(int(klass), CLASS_PENDING)
        except Exception:
            pass
        return klass

    def submit(self, mint: str, klass: int = CLASS_CANDIDATE, *,
               receipt: object | None = None,
               now: float | None = None) -> str:
        mint = str(mint or "")
        if not mint:
            return "ignored"
        outcome = self.queue.submit(mint, self._true_class(mint, klass),
                                    receipt=receipt, now=now)
        if klass == CLASS_CANDIDATE:
            self.seam_submitted += 1
            self.seam_last_submitted_at = (time.time() if now is None
                                           else float(now))
        return outcome

    def shadow_enqueue(self, entries) -> str:
        """Scan-seam entry for the 2G shadow: bounded (one batch store +
        one event set), and inert while the flag is dark. Runs on the
        discovery clock, so it must never raise — enqueue is pure."""
        if self.shadow is None:
            return "off"
        if self.defer_shadow_context:
            if self._context_entries is not None:
                self.context_stats["batches_replaced"] += 1
            self._context_entries = tuple(entries)
            return "staged"
        return self.shadow.enqueue(entries)

    def prepare_context(self):
        """Same full-pass cadence, before strategies; no new provider work."""
        from .evidence_context import prepare_social_context
        self.context_stats["errors"] += prepare_social_context(
            self.scanner, self.trader, self.kolbook,
            getattr(self.scanner, "audit", None), self.log,
            kol_presence=getattr(self, "kol_presence", None))
        self.context_stats["cycles"] += 1
        self.context_stats["last_prepared_at"] = time.time()
        entries, self._context_entries = self._context_entries, None
        if self.shadow is not None and entries is not None:
            try:
                self.shadow.enqueue(self.shadow.capture_context(entries))
            except Exception as exc:
                self.context_stats["errors"] += 1
                self.last_error = self._err(exc)

    # ------------------------------------------------------------ producers

    def _tracked(self) -> dict:
        return getattr(self.scanner, "tokens", None) or {}

    def _cooldown_ok(self, mint: str, now: float) -> bool:
        return (now - self._produced_at.get(mint, 0.0)
                >= self.position_refresh_min_s)

    def _submit_produced(self, mint: str, klass: int, now: float) -> None:
        self.submit(mint, klass, now=now)
        self.produced_by_class[klass] += 1
        # one shared per-mint stamp across classes 1/4/5/6: a mint just
        # refreshed for ANY producer reason was just enriched — spending
        # another seat on it under a different label is the same waste
        self._produced_at[mint] = now

    def _produce_positions(self, now: float) -> int:
        """Class 1 (2E slow lane): held mints get their security/rug/
        holder/roundtrip evidence re-earned, least-recently-enriched
        first, capped per cycle and cooled per mint so positions never
        monopolize the queue away from discovery."""
        if self.positions_fn is None:
            return 0
        held = sorted({str(m) for m in (self.positions_fn() or ()) if m})
        eligible = [m for m in held if self._cooldown_ok(m, now)]
        eligible.sort(key=lambda m: (self._produced_at.get(m, 0.0), m))
        batch = eligible[:self.positions_refresh_per_cycle]
        for mint in batch:
            self._submit_produced(mint, CLASS_POSITION, now)
        return len(batch)

    def _produce_pending(self, now: float) -> int:
        """Class 2: exits ordered but not booked — few and short-lived,
        submitted every cycle, never cooled, never stamped (a stamp here
        would push the same mint's class-1 refresh back)."""
        if self.pending_fn is None:
            return 0
        pending = sorted({str(m) for m in (self.pending_fn() or ()) if m})
        for mint in pending:
            self.submit(mint, CLASS_PENDING, now=now)
            self.produced_by_class[CLASS_PENDING] += 1
        return len(pending)

    def _produce_mentions(self, now: float) -> int:
        """Class 4: mints socially marked within MENTION_RECENT_S, read
        from the in-RAM stamp stores that already exist — KolBook's X
        sighting map and the trader's AG call index. Pure attribute
        reads; the destructive x-first/ag drains are never touched."""
        recent: set[str] = set()
        sightings = getattr(self.kolbook, "_x_sightings", None) or {}
        for mint, handles in list(sightings.items()):
            try:
                last = max(float(t) for t in handles.values())
            except (AttributeError, TypeError, ValueError):
                continue
            if now - last <= MENTION_RECENT_S:
                recent.add(str(mint))
        ag_mints = getattr(getattr(self.trader, "ag", None),
                           "mints", None) or {}
        for mint, rec in list(ag_mints.items()):
            try:
                first_call = float(rec[0])
            except (IndexError, TypeError, ValueError):
                continue
            if now - first_call <= MENTION_RECENT_S:
                recent.add(str(mint))
        tracked = self._tracked()
        produced = 0
        for mint in sorted(recent):
            # 2D-style policy: a mentioned mint the scanner does not
            # track is never created here — mentions annotate, the
            # nomination lanes own creation
            if mint not in tracked or not self._cooldown_ok(mint, now):
                continue
            self._submit_produced(mint, CLASS_MENTION, now)
            produced += 1
        return produced

    def _produce_watchlist(self, now: float) -> int:
        """Class 5: the trader's second_look set (skipped entries under
        re-examination) plus coins our watch-tier wallets are in
        (Token.in_watch), on the position-cooldown cadence."""
        wanted = {str(m) for m in
                  (getattr(self.trader, "second_look", None) or {}) if m}
        tracked = self._tracked()
        for mint, tok in list(tracked.items()):
            if getattr(tok, "in_watch", None):
                wanted.add(str(mint))
        produced = 0
        for mint in sorted(wanted):
            if mint not in tracked or not self._cooldown_ok(mint, now):
                continue
            self._submit_produced(mint, CLASS_WATCHLIST, now)
            produced += 1
        return produced

    def _produce_trending(self, now: float) -> int:
        """Class 6: the fomo attach layer's retained trending rows —
        structurally dark unless category2.fomo_evidence built the
        attacher, and spare-capacity only: trending fills at most the
        queue's idle half, freshest rows first."""
        if self.fomo is None:
            return 0
        budget = (self.queue.bound // TREND_SPARE_CAPACITY_DIVISOR
                  - len(self.queue))
        if budget <= 0:
            return 0
        latest = getattr(self.fomo, "trending_latest", None) or {}
        fresh_s = max(1.0, float(getattr(self.fomo, "freshness_s", 300.0)
                                 or 300.0))
        tracked = self._tracked()
        eligible = []
        for mint, stamp in list(latest.items()):
            mint = str(mint)
            try:
                stamp = float(stamp)
            except (TypeError, ValueError):
                continue
            if now - stamp > fresh_s:
                continue
            if mint not in tracked or not self._cooldown_ok(mint, now):
                continue
            eligible.append((stamp, mint))
        eligible.sort(reverse=True)
        batch = eligible[:budget]
        for _stamp, mint in batch:
            self._submit_produced(mint, CLASS_FOMO_TREND, now)
        return len(batch)

    def produce(self, *, now: float | None = None) -> int:
        """One producer pass on THIS runtime's clock (start of every
        cycle). Each producer is guarded alone: one broken source costs
        only its own class, counted and scrubbed, never raised — and the
        dark flag produces nothing and touches no provider."""
        if not self._producers_armed:
            return 0
        now = time.time() if now is None else float(now)
        produced = 0
        for klass, producer in (
                (CLASS_POSITION, self._produce_positions),
                (CLASS_PENDING, self._produce_pending),
                (CLASS_MENTION, self._produce_mentions),
                (CLASS_WATCHLIST, self._produce_watchlist),
                (CLASS_FOMO_TREND, self._produce_trending)):
            self.class_last_run_at[klass] = now
            try:
                count = int(producer(now) or 0)
            except Exception as exc:
                self.producer_errors += 1
                self.last_error = self._err(exc)
                continue
            produced += count
            if count > 0:
                self.class_last_produced_at[klass] = now
        horizon = 2.0 * max(self.position_refresh_min_s, MENTION_RECENT_S)
        for mint in [m for m, stamp in self._produced_at.items()
                     if now - stamp > horizon]:
            del self._produced_at[mint]     # cooldown memory stays bounded
        return produced

    # -------------------------------------------------------------- serving

    def _err(self, exc: BaseException) -> str:
        text = f"{type(exc).__name__}: {exc}"
        for secret in self._secrets:
            text = text.replace(secret, "[redacted]")
        return text[:200]

    def _cycle_delay(self, elapsed: float = 0.0) -> float:
        interval = max(0.05, float(getattr(self.cfg, "scan_interval_s", 45)
                                   or 45))
        if self._crash_streak:
            interval = min(CRASH_BACKOFF_CAP_S,
                           interval * (2.0 ** min(self._crash_streak, 5)))
        return max(0.05, interval - max(0.0, elapsed))

    async def _serve(self, item: _QueueItem, tok) -> bool:
        try:
            enrich = self.scanner.enricher.enrich
            if item.receipt is not None:
                await asyncio.wait_for(enrich(tok, receipt=item.receipt),
                                       SERVE_TIMEOUT_S)
            else:
                await asyncio.wait_for(enrich(tok), SERVE_TIMEOUT_S)
            # the inline path's post-enrich re-score, verbatim shape: the
            # verdict must flip the moment the evidence lands (2C)
            safety.score(tok, self.cfg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.enrich_fail += 1
            self.crashes += 1
            self.last_error = self._err(exc)
            return False
        self.enrich_ok += 1
        self.served += 1
        if item.klass == CLASS_CANDIDATE:
            self.seam_served += 1
            self.seam_last_served_at = time.time()
        return True

    async def _cycle(self) -> int:
        """One slow-lane batch: at most enrich_top_n tokens (the same
        breadth the inline block enriched per scan), deep/tape quota sets
        mirroring scanner.scan()'s exactly, shared-enricher state restored
        afterwards so a concurrent deep_check never inherits this cycle's
        restriction."""
        self.cycles += 1
        started = time.monotonic()
        now = time.time()
        self.produce(now=now)
        batch_n = max(1, int(getattr(self.cfg, "enrich_top_n", 10) or 10))
        pairs = []
        for item in self.queue.take(batch_n):
            tok = self.scanner.tokens.get(item.mint)
            if tok is None:
                self.expired += 1       # pruned while queued: nothing to do
                continue
            pairs.append((item, tok))
        fails = 0
        if pairs:
            enricher = self.scanner.enricher
            mints = [tok.mint for _, tok in pairs]
            prev_deep = enricher.gmgn_deep_allowed
            touched_tape = enricher.tape_window is not None
            prev_tape = enricher.gecko_tape_allowed
            if touched_tape:
                tape_cap = int(getattr(self.cfg.radar,
                                       "gecko_tape_max_per_scan", 4))
                enricher.gecko_tape_allowed = set(mints[:tape_cap])
            deep_limit = getattr(getattr(self.cfg, "gmgn", None),
                                 "deep_max_per_scan", None)
            enricher.gmgn_deep_allowed = (
                None if deep_limit is None
                else set(mints[:max(0, int(deep_limit))]))
            try:
                results = await asyncio.gather(
                    *(self._serve(item, tok) for item, tok in pairs))
            finally:
                enricher.gmgn_deep_allowed = prev_deep
                if touched_tape:
                    enricher.gecko_tape_allowed = prev_tape
            fails = sum(1 for ok in results if not ok)
        self._crash_streak = self._crash_streak + 1 if fails else 0
        stats = self.lane_stats[LANE_SLOW]
        stats["last_cycle_at"] = now
        stats["last_cycle_s"] = round(time.monotonic() - started, 3)
        stats["served"] += len(pairs) - fails
        return fails

    async def _worker_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            started = time.monotonic()
            try:
                await self._cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # crash isolation (2J): count, back off, keep the task —
                # this stack must never reach discovery or trading
                self.crashes += 1
                self._crash_streak += 1
                self.last_error = self._err(exc)
            delay = self._cycle_delay(time.monotonic() - started)
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                pass

    async def _health_loop(self, stop: asyncio.Event) -> None:
        self._write_health_guarded()        # early testimony after boot
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(),
                                       timeout=HEALTH_INTERVAL_S)
                break
            except asyncio.TimeoutError:
                pass
            self._write_health_guarded()
        self._write_health_guarded()        # parting snapshot on clean stop

    async def _fomo_loop(self, stop: asyncio.Event) -> None:
        """2D attach on its own cadence. The cycle guards every phase
        internally; this outer guard exists so even a counter-code bug
        can only ever cost fomo evidence, never discovery or trading."""
        c2cfg = getattr(self.cfg, "category2", None)
        interval = max(0.05, float(
            getattr(c2cfg, "fomo_attach_interval_s", 60) or 60))
        while not stop.is_set():
            try:
                self.fomo.attach_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.fomo.note_crash(exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                pass

    async def _monitor_loop(self, stop: asyncio.Event) -> None:
        interval = float(getattr(self.cfg.category2, "monitor_interval_s", 1))
        try:
            while not stop.is_set():
                started = time.monotonic()
                try:
                    self.monitor.cycle()
                    stats = self.lane_stats["fast"]
                    stats["last_cycle_at"] = time.time()
                    stats["last_cycle_s"] = round(time.monotonic() - started, 4)
                    stats["served"] += len(self.monitor.views)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.crashes += 1
                    self.last_error = self._err(exc)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=max(
                        .05, interval - (time.monotonic() - started)))
                except asyncio.TimeoutError:
                    pass
        finally:
            self.monitor.close()

    async def _shadow_loop(self, stop: asyncio.Event) -> None:
        """2G shadow assembly on THIS runtime's task, woken by the scan
        seam's enqueue. Every cycle is guarded: a counter-code bug can
        only ever cost shadow records, never discovery or trading."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(self.shadow.wake.wait(),
                                       timeout=1.0)
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                return
            try:
                self.shadow.assemble_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.shadow.note_crash(exc)

    async def run(self, stop: asyncio.Event) -> None:
        loops = [self._worker_loop(stop), self._health_loop(stop)]
        if self.fomo is not None:
            loops.append(self._fomo_loop(stop))
        if self.monitor is not None:
            loops.append(self._monitor_loop(stop))
        if self.shadow is not None:
            loops.append(self._shadow_loop(stop))
        await asyncio.gather(*loops)

    # --------------------------------------------------- health surface (2I)

    def _class_armed(self, klass: int) -> bool:
        """A class with no source wired cannot produce: idle is not
        starvation. Mention/watchlist read RAM stores through getattr and
        are always armed."""
        if klass == CLASS_POSITION:
            return self.positions_fn is not None
        if klass == CLASS_PENDING:
            return self.pending_fn is not None
        if klass == CLASS_FOMO_TREND:
            return self.fomo is not None
        return True

    def _class_health(self, wall: float) -> tuple[dict, list]:
        classes, starved = {}, []
        armed_at_all = self._producers_armed
        for klass in PRODUCER_CLASSES:
            name = CLASS_NAMES[klass]
            last_run = self.class_last_run_at.get(klass)
            last_prod = self.class_last_produced_at.get(klass)
            armed = armed_at_all and self._class_armed(klass)
            classes[name] = {
                "armed": armed,
                "produced": self.produced_by_class.get(klass, 0),
                "last_run_age_s": (None if last_run is None
                                   else max(0.0, wall - last_run)),
                "last_produced_age_s": (None if last_prod is None
                                        else max(0.0, wall - last_prod)),
            }
            # idle counts from the last item produced, or from boot when
            # the class has never produced — a class that never runs
            # must show up, not hide behind a null age
            anchor = last_prod if last_prod is not None else self.started_at
            if armed and wall - anchor > self.class_idle_alert_s:
                starved.append(name)
        # the scan seam's row (F4): not a producer, never "starved" —
        # a quiet seam is the scan's business, its ages show it
        submitted_at, served_at = (self.seam_last_submitted_at,
                                   self.seam_last_served_at)
        classes[CLASS_NAMES[CLASS_CANDIDATE]] = {
            "armed": bool(getattr(getattr(self.cfg, "category2", None),
                                  "enrichment_offloaded", False)),
            "submitted": self.seam_submitted,
            "served": self.seam_served,
            "last_submitted_age_s": (None if submitted_at is None
                                     else max(0.0, wall - submitted_at)),
            "last_served_age_s": (None if served_at is None
                                  else max(0.0, wall - served_at)),
        }
        return classes, starved

    def health_payload(self, *, now: float | None = None) -> dict:
        wall = time.time() if now is None else float(now)
        c2cfg = getattr(self.cfg, "category2", None)
        classes, starved = self._class_health(wall)
        payload = {
            "version": 1,
            "generated_at": wall,
            "flags": {
                "enabled": bool(getattr(c2cfg, "enabled", False)),
                "enrichment_offloaded": bool(
                    getattr(c2cfg, "enrichment_offloaded", False)),
                "fomo_evidence": bool(
                    getattr(c2cfg, "fomo_evidence", False)),
                "evidence_shadow": bool(
                    getattr(c2cfg, "evidence_shadow", False)),
            },
            "queue": {
                "bound": self.queue.bound,
                "depth": len(self.queue),
                "by_class": {
                    CLASS_NAMES[klass]: depth for klass, depth
                    in sorted(self.queue.depth_by_class().items())},
            },
            "counters": {
                "admitted": self.queue.admitted,
                "deduped": self.queue.deduped,
                "upgraded": self.queue.upgraded,
                "shed_total": sum(self.queue.shed_by_class.values()),
                "shed_by_class": {
                    CLASS_NAMES[klass]: count for klass, count
                    in sorted(self.queue.shed_by_class.items())},
                "served": self.served,
                "expired": self.expired,
                "enrich_ok": self.enrich_ok,
                "enrich_fail": self.enrich_fail,
                "produced_by_class": {
                    CLASS_NAMES[klass]: count for klass, count
                    in sorted(self.produced_by_class.items())},
                "producer_errors": self.producer_errors,
            },
            "lanes": {lane: dict(stats)
                      for lane, stats in self.lane_stats.items()},
            "runtime": {
                "cycles": self.cycles,
                "crashes": self.crashes,
                "last_error": self.last_error,
                "health_write_errors": self.health_write_errors,
            },
            "context": dict(self.context_stats),
            "classes": classes,
            "starved_classes": starved,
            "class_idle_alert_s": self.class_idle_alert_s,
        }
        # round 2: field-writer refusals by typed reason (older-receipt
        # is an outcome, never a conflict) — process-wide counters
        payload["counters"]["provenance_refusals"] = \
            field_provenance.refusal_counts()
        conflict_sink = getattr(self.scanner, "conflict_sink", None)
        if conflict_sink is not None:
            # scanner-held refusal-conflict counter; absent when the
            # scanner has no sink — unknown is not zero
            payload["counters"]["conflicts_recorded"] = int(
                getattr(conflict_sink, "recorded", 0) or 0)
        if self.fomo is not None:
            # 2I fomo block — same file, same atomic writer; absent
            # entirely while the flag is dark
            payload["fomo"] = self.fomo.health_fragment(now=wall)
        if self.shadow is not None:
            # 2G shadow parity metrics — absent entirely while dark
            payload["evidence"] = self.shadow.health_fragment(now=wall)
        if self.monitor is not None:
            payload["opportunity"] = self.monitor.health(now=wall)
        return payload

    def write_health(self, *, now: float | None = None) -> None:
        """Atomic tmp+rename in the discovery-health.json style: a reader
        can never see a torn snapshot, a failed write leaves the previous
        one whole."""
        payload = (json.dumps(self.health_payload(now=now),
                              separators=(",", ":"), sort_keys=True,
                              allow_nan=False) + "\n").encode("utf-8")
        if len(payload) > CATEGORY2_HEALTH_MAX_BYTES:
            raise ValueError("category2 health snapshot exceeds size limit")
        directory_path = getattr(self.cfg, "data_dir", "data")
        os.makedirs(directory_path, exist_ok=True)
        path = os.path.join(directory_path, CATEGORY2_HEALTH_FILE)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{CATEGORY2_HEALTH_FILE}.", suffix=".tmp",
            dir=directory_path)
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path)
            directory = os.open(directory_path, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def _write_health_guarded(self) -> None:
        try:
            self.write_health()
        except Exception:
            self.health_write_errors += 1   # testimony must not kill the
                                            # worker that testifies
