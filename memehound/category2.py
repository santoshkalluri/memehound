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

from . import safety

# 2E priority classes, strict order. Class 6 is a PLACEHOLDER label until
# Phase C wires Fomo trending — nothing in B2 reads any Fomo feed.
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
# one hung provider must not freeze the slow lane forever: GMGN deep is
# ~85s worst case for one token (4 CLI calls behind the global
# Semaphore(1)), so the per-item ceiling sits above that with margin
SERVE_TIMEOUT_S = 150.0
CRASH_BACKOFF_CAP_S = 300.0
HEALTH_INTERVAL_S = 10.0
CATEGORY2_HEALTH_FILE = "category2-health.json"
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
                 log=None):
        self.cfg = cfg
        self.scanner = scanner
        c2cfg = getattr(cfg, "category2", None)
        self.queue = Category2Queue(int(
            getattr(c2cfg, "queue_bound", DEFAULT_QUEUE_BOUND)
            or DEFAULT_QUEUE_BOUND))
        self.positions_fn = positions_fn
        self.pending_fn = pending_fn
        self.log = log or (lambda *_a, **_k: None)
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
            self.shadow = EvidenceShadow(cfg, scanner, err_fn=self._err)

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
        return self.queue.submit(mint, self._true_class(mint, klass),
                                 receipt=receipt, now=now)

    def shadow_enqueue(self, entries) -> str:
        """Scan-seam entry for the 2G shadow: bounded (one batch store +
        one event set), and inert while the flag is dark. Runs on the
        discovery clock, so it must never raise — enqueue is pure."""
        if self.shadow is None:
            return "off"
        return self.shadow.enqueue(entries)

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
        if self.shadow is not None:
            loops.append(self._shadow_loop(stop))
        await asyncio.gather(*loops)

    # --------------------------------------------------- health surface (2I)

    def health_payload(self, *, now: float | None = None) -> dict:
        wall = time.time() if now is None else float(now)
        c2cfg = getattr(self.cfg, "category2", None)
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
            },
            "lanes": {lane: dict(stats)
                      for lane, stats in self.lane_stats.items()},
            "runtime": {
                "cycles": self.cycles,
                "crashes": self.crashes,
                "last_error": self.last_error,
                "health_write_errors": self.health_write_errors,
            },
        }
        if self.fomo is not None:
            # 2I fomo block — same file, same atomic writer; absent
            # entirely while the flag is dark
            payload["fomo"] = self.fomo.health_fragment(now=wall)
        if self.shadow is not None:
            # 2G shadow parity metrics — absent entirely while dark
            payload["evidence"] = self.shadow.health_fragment(now=wall)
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
