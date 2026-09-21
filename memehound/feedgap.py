"""Durable feed-gap ledger: every live-feed outage becomes a row with a
lifecycle, and reconnect is never allowed to impersonate recovery.

Category 1D. The transport layer (ws.py, feeds.py) reports disconnect and
reconnect boundaries; source-specific reconcilers later move each gap to its
honest terminal state:

  OPEN              disconnected, transport still down
  RECOVERY_PENDING  transport back — the MISSED SPAN is still owed
  RECOVERED         exact replay produced the missed events (evidence held)
  PARTIAL           some events recovered; the rest honestly unknown
  IRRECOVERABLE     the span is beyond replay — marked, never faked

Rows persist in one small JSON file (atomic tmp+rename with file and
directory fsync), so restarts inherit open obligations and the passive pulse
can read gap truth without constructing the engine. Boundaries hold scalar
anchors only — cursors, slots, times — never credentials, payloads or raw
signed transactions. History is bounded: terminal rows age out oldest-first,
open obligations are never evicted, and the irrecoverable count survives
both restart and eviction.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum
from types import MappingProxyType

_BOUNDARY_MAX_KEYS = 12
_BOUNDARY_STR_MAX = 128
_TEXT_MAX = 96


class GapState(Enum):
    OPEN = "open"
    RECOVERY_PENDING = "recovery-pending"
    RECOVERED = "recovered"
    PARTIAL = "partial"
    IRRECOVERABLE = "irrecoverable"
    # P2 (2026-09-10): a row whose state string this code does not know
    # (newer/foreign schema) is kept as UNKNOWN — an obligation of
    # unknown kind, counted, never terminal, never silently dropped
    UNKNOWN = "unknown"


_TERMINAL = frozenset({GapState.RECOVERED, GapState.PARTIAL,
                       GapState.IRRECOVERABLE})


@dataclass(frozen=True)
class FeedGap:
    id: str
    feed: str
    shard: str
    started_at: float
    reconnected_at: float | None
    boundary: Mapping[str, object]
    state: GapState
    recovered_rows: int
    oldest_recovered_at: float | None
    reason: str

    @property
    def terminal(self) -> bool:
        return self.state in _TERMINAL


def _finite(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == value and abs(value) != float("inf"))


def _clean_boundary(raw: Mapping | None) -> dict:
    """Scalar anchors only. Payload-shaped values (mappings, sequences,
    bytes) are dropped wholesale — the ledger records WHERE a gap is, never
    what flowed through it."""
    out: dict = {}
    for key, value in dict(raw or {}).items():
        if len(out) >= _BOUNDARY_MAX_KEYS:
            break
        key = str(key)[:_TEXT_MAX]
        if isinstance(value, bool) or value is None:
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = value if _finite(value) else None
        elif isinstance(value, str):
            out[key] = value[:_BOUNDARY_STR_MAX]
    return out


class FeedGapStore:
    """The durable ledger. One instance per process per file.

    Checkpoint honesty (audit FIX-3): a failed save marks the store
    dirty, counts, says ONE rate-limited operator line, and the app's
    recovery loop re-flushes via ``flush_if_dirty`` on its next tick.

    Durability (audit BLOCKER-2): every transition appends one small
    fsynced line to a write-ahead file (``<path>.wal``) BEFORE memory
    mutates; the snapshot save consolidates state and truncates the
    WAL; boot loads the snapshot then replays the WAL tail (idempotent,
    last-writer-wins by gap id, torn tails skipped). A failed snapshot
    rename therefore no longer risks the row — the WAL line already
    holds the truth, and a crash before any retry still boots it. The
    ONE honest absolute bound: if EVERY write to the filesystem fails
    (total disk outage), nothing can persist — the store keeps serving
    from memory, counts both failure kinds, says so loudly, reads
    ``persist_degraded`` in health, and lands everything on the first
    successful write. Everything short of that bound is strictly
    durable."""

    def __init__(self, path: str, max_rows: int = 200, say=None):
        self.path = str(path)
        self._wal_path = str(path) + ".wal"
        self.max_rows = max(1, int(max_rows))
        self.say = say                     # optional operator log
        self.failed_saves = 0
        self.wal_failures = 0
        self.persist_degraded = False
        self._dirty = False
        self._save_warned_at = 0.0
        self._degraded_warned_at = 0.0
        self._rows: dict[str, FeedGap] = {}
        self._irrecoverable_total = 0
        self._seq = 0
        # P2 (2026-09-10): a corrupt snapshot is quarantined, salvaged and
        # rebuilt from the WAL mirror — and SAID (health + snapshot marker)
        self.load_error = ""
        self.quarantined = ""
        self.salvaged_rows = 0
        self.rows_rejected_at_load = 0
        self._quarantine_marker: dict | None = None
        self._load()
        self._repair_wal()
        self._replay_wal()
        self._prune()                  # replay may resurrect pruned rows
        if self._quarantine_marker is not None:
            self._quarantine_marker["rows"] = len(self._rows)
            self._save()               # a valid file exists again at once

    # ------------------------------------------------------------- loading

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except FileNotFoundError:
            try:
                if os.path.getsize(self._wal_path) > 0:
                    # a WAL with no snapshot: the snapshot was lost —
                    # rebuilt below, and flagged (never a silent fresh boot)
                    self._flag_corrupt("snapshot-missing", quarantine=False)
            except OSError:
                pass
            return
        except OSError as exc:
            self._flag_corrupt(f"read-failed:{type(exc).__name__}",
                               quarantine=False)
            return
        try:
            payload = json.loads(text)
        except ValueError:
            self._flag_corrupt("invalid-json", quarantine=True, text=text)
            return
        if not isinstance(payload, dict):
            self._flag_corrupt("root-not-an-object", quarantine=True,
                               text=text)
            return
        try:
            self._irrecoverable_total = max(
                0, int(payload.get("irrecoverable_total") or 0))
        except (TypeError, ValueError):
            self._irrecoverable_total = 0
        self._load_rows(payload.get("gaps"))

    def _load_rows(self, rows) -> None:
        for row in rows if isinstance(rows, list) else []:
            gap = self._row_from(row)
            if gap is None:
                self.rows_rejected_at_load += 1
                continue
            self._rows[gap.id] = gap

    def _flag_corrupt(self, reason: str, *, quarantine: bool,
                      text: str = "") -> None:
        """The snapshot cannot be trusted: move it aside (never
        overwritten — the operator can still diff it), salvage every
        complete row the tear left, and remember why. The WAL replay that
        follows restores the rest; the marker rides every later snapshot
        so the passive pulse can see what happened."""
        self.load_error = reason
        moved = ""
        if quarantine:
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            target = f"{self.path}.corrupt-{stamp}"
            serial = 0
            while os.path.exists(target):
                serial += 1
                target = f"{self.path}.corrupt-{stamp}.{serial}"
            try:
                os.replace(self.path, target)
                moved = os.path.basename(target)
            except OSError as exc:
                self.load_error = f"{reason}; quarantine failed: " \
                                  f"{type(exc).__name__}"
            self._load_rows(self._salvage_rows(text))
            self.salvaged_rows = len(self._rows)
        self.quarantined = moved
        self._quarantine_marker = {
            "file": moved, "reason": self.load_error,
            "at": time.time(), "salvaged_rows": self.salvaged_rows,
            "rows": 0}
        if self.say is not None:
            self.say(f"⚠ gap ledger snapshot {reason}: "
                     f"{'moved to ' + moved if moved else 'kept'}, "
                     f"{self.salvaged_rows} rows salvaged, rebuilding from "
                     "the WAL")

    @staticmethod
    def _salvage_rows(text: str) -> list:
        """Every complete object inside ``"gaps": [`` of a torn snapshot,
        decoded one at a time; stops at the first one the tear cut."""
        decoder = json.JSONDecoder()
        start = text.find('"gaps"')
        if start < 0:
            return []
        pos = text.find("[", start + len('"gaps"'))
        if pos < 0:
            return []
        pos += 1
        rows = []
        length = len(text)
        while True:
            while pos < length and text[pos] in " \t\r\n,":
                pos += 1
            if pos >= length or text[pos] != "{":
                break
            try:
                value, pos = decoder.raw_decode(text, pos)
            except ValueError:
                break
            rows.append(value)
        return rows

    @staticmethod
    def _row_from(row) -> FeedGap | None:
        if not isinstance(row, dict):
            return None
        try:
            raw_state = row["state"]
            if not isinstance(raw_state, str):
                return None
            unknown_reason = ""
            try:
                state = GapState(raw_state)
            except ValueError:
                # P2: a state this code does not know is kept, not dropped
                state = GapState.UNKNOWN
                unknown_reason = f"unknown-state:{raw_state[:24]}"
            started = float(row["started_at"])
            reconnected = row.get("reconnected_at")
            reconnected = None if reconnected is None else float(reconnected)
            oldest = row.get("oldest_recovered_at")
            oldest = None if oldest is None else float(oldest)
            gap_id = str(row["id"])
            feed = str(row["feed"])
            shard = str(row["shard"])
            if not gap_id or not feed or not _finite(started):
                return None
            return FeedGap(
                id=gap_id, feed=feed, shard=shard, started_at=started,
                reconnected_at=reconnected,
                boundary=MappingProxyType(_clean_boundary(
                    row.get("boundary") or {})),
                state=state, recovered_rows=int(row.get("recovered_rows", 0)),
                oldest_recovered_at=oldest,
                reason=" ".join(part for part in (
                    unknown_reason, str(row.get("reason") or ""))
                    if part)[:_TEXT_MAX],
            )
        except (KeyError, TypeError, ValueError):
            return None

    # ------------------------------------------------------------- saving

    @staticmethod
    def _row_payload(gap: FeedGap) -> dict:
        return {
            "id": gap.id, "feed": gap.feed, "shard": gap.shard,
            "started_at": gap.started_at,
            "reconnected_at": gap.reconnected_at,
            "boundary": dict(gap.boundary),
            "state": gap.state.value,
            "recovered_rows": gap.recovered_rows,
            "oldest_recovered_at": gap.oldest_recovered_at,
            "reason": gap.reason,
        }

    # ------------------------------------------- write-ahead log (BLOCKER-2)

    def _repair_wal(self) -> None:
        """Boot repair (re-verdict blocker): truncate the WAL to its last
        complete newline-terminated line — the torn tail is REMOVED, not
        merely skipped, so a later append can never fuse with it. House
        pattern: agbook's ``Tail`` (mcaptape's tailer, byte-verified in
        the tape validation) consumes only newline-terminated lines;
        this applies the same fence law on the writer's own file.
        Crash-safety: ``os.truncate`` to a byte offset either lands or
        leaves the old length (in which case this repair simply re-runs
        on the next boot) — no intermediate state the line parser cannot
        handle."""
        try:
            size = os.path.getsize(self._wal_path)
        except OSError:
            return
        if size <= 0:
            return
        try:
            keep = 0
            with open(self._wal_path, "rb") as fh:
                pos = size
                while pos > 0:                 # bounded scan from the end
                    start = max(0, pos - 4096)
                    fh.seek(start)
                    chunk = fh.read(pos - start)
                    index = chunk.rfind(b"\n")
                    if index != -1:
                        keep = start + index + 1
                        break
                    pos = start
            if keep < size:
                os.truncate(self._wal_path, keep)
        except OSError:
            pass    # unrepaired tail is still fenced at the next append

    def _wal_write(self, line: str) -> None:
        """The raw fsynced append — the fault-injection seam. Fence
        check on EVERY append (belt and braces for torn bytes appearing
        mid-run): when the file's last byte exists and is not a newline,
        a ``\\n`` fence lands first so this record can never fuse with a
        torn tail. A fence that itself tears is still a boundary."""
        os.makedirs(os.path.dirname(self._wal_path) or ".", exist_ok=True)
        fence = b""
        try:
            size = os.path.getsize(self._wal_path)
            if size > 0:
                with open(self._wal_path, "rb") as fh:
                    fh.seek(size - 1)
                    if fh.read(1) != b"\n":
                        fence = b"\n"
        except OSError:
            pass                               # no file yet: nothing to fence
        with open(self._wal_path, "ab") as fh:
            fh.write(fence + line.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        try:                       # best-effort directory entry durability
            dir_fd = os.open(os.path.dirname(self._wal_path) or ".",
                             os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass

    def _wal_append(self, gap: FeedGap) -> bool:
        """One durable intent line BEFORE memory mutates. Carries the
        whole row plus the irrecoverable counter so a boot can
        reconstruct from the WAL alone."""
        try:
            self._wal_write(json.dumps(
                {"row": self._row_payload(gap),
                 "irrecoverable_total": self._irrecoverable_total},
                separators=(",", ":")) + "\n")
            return True
        except OSError:
            self.wal_failures += 1
            return False

    def _replay_wal(self) -> None:
        """Boot replay: apply whole WAL lines over the snapshot,
        last-writer-wins by gap id. Torn tails and garbage lines are
        skipped; replaying already-consolidated lines is a no-op by
        construction."""
        try:
            # errors="replace": a tail torn inside a multibyte character
            # must degrade to a skipped garbage line, never a boot crash
            with open(self._wal_path, encoding="utf-8",
                      errors="replace") as fh:
                lines = fh.readlines()
        except OSError:
            return
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue           # torn tail / partial append: skipped
            if not isinstance(record, dict):
                continue
            gap = self._row_from(record.get("row"))
            if gap is not None:
                self._rows[gap.id] = gap
            try:
                total = int(record.get("irrecoverable_total") or 0)
            except (TypeError, ValueError):
                total = 0
            self._irrecoverable_total = max(self._irrecoverable_total,
                                            total)

    def _note_persist(self, wal_ok: bool, save_ok: bool) -> None:
        """The one honest absolute bound, loudly: when NEITHER the WAL
        nor the snapshot could land a transition, its state is
        memory-only until a write succeeds — counted, degraded in
        health, one operator line per rate window. Degradation clears
        only when a full snapshot persists everything."""
        if save_ok or wal_ok:
            return
        self.persist_degraded = True
        if self.say is not None \
                and time.time() - self._degraded_warned_at > 3600:
            self._degraded_warned_at = time.time()
            self.say("⚠ gap ledger degraded: WAL and snapshot both "
                     "failing — truth is memory-only until a write lands")

    def _wal_compact(self) -> None:
        """P2 (2026-09-10): after a successful snapshot the WAL is
        rewritten as a full MIRROR (one line per live row, atomic
        tmp+rename) instead of truncated to zero bytes. A torn snapshot
        is therefore always rebuildable from the WAL alone, and pruned
        rows never resurrect (the mirror holds only live rows). A
        compaction that fails leaves the old WAL: a superset, harmless."""
        tmp = self._wal_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                for gap in self._rows.values():
                    fh.write(json.dumps(
                        {"row": self._row_payload(gap),
                         "irrecoverable_total": self._irrecoverable_total},
                        separators=(",", ":")) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._wal_path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _save(self) -> bool:
        self._prune()
        payload = {
            "v": 1,
            "irrecoverable_total": self._irrecoverable_total,
            "gaps": [self._row_payload(gap)
                     for gap in self._rows.values()],
        }
        if self._quarantine_marker is not None:
            payload["quarantined"] = dict(self._quarantine_marker)
        tmp = self.path + ".tmp"
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            self._dirty = False
            self.persist_degraded = False   # everything just persisted
            self._wal_compact()             # consolidated: WAL = mirror
            try:
                dir_fd = os.open(directory, os.O_RDONLY)
            except OSError:
                return True
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return True
        except OSError as exc:
            # a failed checkpoint never takes the in-memory ledger down —
            # but it can no longer hide either (FIX-3): dirty flag for the
            # loop-tick retry, a counter, and one line per rate window
            self._dirty = True
            self.failed_saves += 1
            if self.say is not None \
                    and time.time() - self._save_warned_at > 3600:
                self._save_warned_at = time.time()
                self.say(f"⚠ gap ledger checkpoint failed (will retry): "
                         f"{exc}")
            return False

    def flush_if_dirty(self) -> bool:
        """Loop-tick retry: land a failed checkpoint without waiting for
        the next transition. True when the disk matches memory."""
        if not self._dirty:
            return True
        return self._save()

    def _prune(self) -> None:
        if len(self._rows) <= self.max_rows:
            return
        terminal = [gap for gap in self._rows.values() if gap.terminal]
        terminal.sort(key=lambda gap: gap.started_at)
        excess = len(self._rows) - self.max_rows
        for gap in terminal[:excess]:
            del self._rows[gap.id]       # obligations are never evicted

    # -------------------------------------------------------- transitions

    def open_gap(self, feed: str, shard: str, at: float | None = None,
                 **boundary) -> FeedGap:
        """Record a disconnect. A second disconnect while the same
        feed/shard gap is still OPEN collapses into the existing row — one
        outage, one obligation."""
        for gap in self._rows.values():
            if (gap.feed == feed and gap.shard == shard
                    and gap.state is GapState.OPEN):
                return gap
        at = time.time() if at is None or not _finite(at) else float(at)
        self._seq += 1
        gap_id = f"{feed}:{shard}:{int(at * 1000)}:{self._seq}"
        while gap_id in self._rows:
            self._seq += 1
            gap_id = f"{feed}:{shard}:{int(at * 1000)}:{self._seq}"
        gap = FeedGap(
            id=gap_id, feed=str(feed), shard=str(shard), started_at=at,
            reconnected_at=None,
            boundary=MappingProxyType(_clean_boundary(boundary)),
            state=GapState.OPEN, recovered_rows=0,
            oldest_recovered_at=None, reason="",
        )
        wal_ok = self._wal_append(gap)     # durable intent FIRST
        self._rows[gap.id] = gap
        self._note_persist(wal_ok, self._save())
        return gap

    def _transition(self, gap_id: str, **changes) -> FeedGap | None:
        gap = self._rows.get(str(gap_id))
        if gap is None:
            return None
        gap = replace(gap, **changes)
        wal_ok = self._wal_append(gap)     # durable intent FIRST
        self._rows[gap.id] = gap
        self._note_persist(wal_ok, self._save())
        return gap

    def close_transport(self, gap_id: str,
                        at: float | None = None) -> FeedGap | None:
        """Transport reconnected. Recovery is still owed: the state moves to
        RECOVERY_PENDING, never to any terminal state."""
        gap = self._rows.get(str(gap_id))
        if gap is None or gap.state is not GapState.OPEN:
            return gap
        at = time.time() if at is None or not _finite(at) else float(at)
        return self._transition(
            gap.id, state=GapState.RECOVERY_PENDING,
            reconnected_at=max(at, gap.started_at))   # clock-regression clamp

    def mark_recovered(self, gap_id: str, rows: int = 0,
                       oldest_recovered_at: float | None = None,
                       evidence: Mapping | None = None,
                       at: float | None = None) -> FeedGap | None:
        """RECOVERED demands boundary evidence — the replay proof (cursor,
        pages, slot span). Without it the claim degrades to PARTIAL, named
        as such: a recovery nobody can show their work for is not one."""
        gap = self._rows.get(str(gap_id))
        if gap is None or gap.terminal:
            return gap
        proof = _clean_boundary(evidence)
        if not proof:
            return self._transition(
                gap.id, state=GapState.PARTIAL,
                recovered_rows=max(0, int(rows)),
                oldest_recovered_at=oldest_recovered_at,
                reason="no-boundary-evidence")
        merged = dict(gap.boundary)
        merged.update(proof)
        return self._transition(
            gap.id, state=GapState.RECOVERED,
            boundary=MappingProxyType(_clean_boundary(merged)),
            recovered_rows=max(0, int(rows)),
            oldest_recovered_at=oldest_recovered_at, reason="")

    def mark_partial(self, gap_id: str, reason: str, rows: int = 0,
                     oldest_recovered_at: float | None = None,
                     at: float | None = None) -> FeedGap | None:
        gap = self._rows.get(str(gap_id))
        if gap is None or gap.terminal:
            return gap
        return self._transition(
            gap.id, state=GapState.PARTIAL,
            recovered_rows=max(0, int(rows)),
            oldest_recovered_at=oldest_recovered_at,
            reason=str(reason or "")[:_TEXT_MAX])

    def mark_irrecoverable(self, gap_id: str,
                           reason: str,
                           at: float | None = None) -> FeedGap | None:
        gap = self._rows.get(str(gap_id))
        if gap is None or gap.terminal:
            return gap
        self._irrecoverable_total += 1
        return self._transition(
            gap.id, state=GapState.IRRECOVERABLE,
            reason=str(reason or "")[:_TEXT_MAX])

    # ------------------------------------------------------------- reading

    def get(self, gap_id: str) -> FeedGap | None:
        return self._rows.get(str(gap_id))

    def rows(self) -> list[FeedGap]:
        return sorted(self._rows.values(), key=lambda gap: gap.started_at)

    def open_gaps(self, feed: str | None = None) -> list[FeedGap]:
        return [gap for gap in self.rows()
                if gap.state is GapState.OPEN
                and (feed is None or gap.feed == feed)]

    def pending_gaps(self, feed: str | None = None) -> list[FeedGap]:
        return [gap for gap in self.rows()
                if gap.state is GapState.RECOVERY_PENDING
                and (feed is None or gap.feed == feed)]

    def health(self, now: float | None = None) -> dict:
        """Counts per state plus oldest-obligation ages, for diagnostics and
        the pulse. ``connected=True`` upstream can never hide these rows."""
        now = time.time() if now is None else float(now)
        counts = {state: 0 for state in GapState}
        oldest_open = None
        oldest_pending = None
        for gap in self._rows.values():
            counts[gap.state] += 1
            if gap.state is GapState.OPEN:
                age = max(0.0, now - gap.started_at)
                oldest_open = age if oldest_open is None \
                    else max(oldest_open, age)
            elif gap.state is GapState.RECOVERY_PENDING:
                age = max(0.0, now - gap.started_at)
                oldest_pending = age if oldest_pending is None \
                    else max(oldest_pending, age)
        return {
            "open": counts[GapState.OPEN],
            "recovery_pending": counts[GapState.RECOVERY_PENDING],
            "recovered": counts[GapState.RECOVERED],
            "partial": counts[GapState.PARTIAL],
            "irrecoverable": counts[GapState.IRRECOVERABLE],
            "unknown": counts[GapState.UNKNOWN],
            "irrecoverable_total": self._irrecoverable_total,
            "oldest_open_age_s": oldest_open,
            "oldest_pending_age_s": oldest_pending,
            "dirty": self._dirty,
            "failed_saves": self.failed_saves,
            "wal_failures": self.wal_failures,
            "persist_degraded": self.persist_degraded,
            # P2 (2026-09-10): what the boot found
            "load_error": self.load_error,
            "quarantined": self.quarantined,
            "salvaged_rows": self.salvaged_rows,
            "rows_rejected_at_load": self.rows_rejected_at_load,
        }


class RecoveryBudget:
    """One recovery lane's daily RPC ration — the house governor shape.

    Hourly pro-rata accrual through the UTC day with a one-hour headstart,
    a persisted spent file so restarts never refund the day (the 2026-07-07
    lesson: 8 same-day restarts each granted a fresh budget), and a refused
    spend consumes nothing. ``per_day`` 0 means the lane may not spend at
    all — recovery is a convenience lane and fails closed.

    Fail-closed receipts (audit BLOCKER-1): a spend is granted ONLY when
    its receipt is durably on disk. The NEW count is written
    (fsync+rename) BEFORE memory commits; a failed write refuses the
    spend — nothing counted, nothing granted, one rate-limited operator
    line, and the lane reads degraded in ``stats()`` until a receipt
    lands again. A budget that cannot persist receipts must not spend:
    disk therefore always shows EXACTLY the granted count — a restart
    can never refund a grant and a refusal can never charge. The one
    honest bound: if every write to the filesystem fails, the lane
    simply stops spending — it degrades loudly instead of lying."""

    def __init__(self, path: str, per_day: int, say=None):
        self.path = str(path)
        self.per_day = max(0, int(per_day))
        self.say = say                     # optional operator log
        self.receipt_failures = 0
        self.degraded = False
        self._receipt_warned_at = 0.0
        self._day: int | None = None
        self._count = 0

    def allowance(self, now: float | None = None) -> float:
        now = time.time() if now is None else float(now)
        g = time.gmtime(now)
        utc_s = g.tm_hour * 3600 + g.tm_min * 60 + g.tm_sec
        return self.per_day * min(1.0, (utc_s + 3600) / 86400.0)

    def _roll_day(self, now: float) -> None:
        day = time.gmtime(now).tm_yday
        if day == self._day:
            return
        self._day = day
        self._count = 0
        try:                       # restart carry: never refund the day
            with open(self.path, encoding="utf-8") as fh:
                row = json.load(fh)
            if int(row.get("day", -1)) == day:
                self._count = int(row.get("calls", 0) or 0)
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def spend(self, n: int = 1, now: float | None = None) -> bool:
        """Charge n calls to the lane's ration; False = refused (and
        nothing is consumed). BLOCKER-1 order: roll day -> check
        allowance -> land the NEW count durably -> only then commit
        memory. A spend without a durable receipt is refused."""
        if self.per_day <= 0:
            return False
        now = time.time() if now is None else float(now)
        self._roll_day(now)
        if self._count + n > self.allowance(now):
            return False
        if not self._write_receipt(self._count + n):
            self.degraded = True
            self.receipt_failures += 1
            if self.say is not None \
                    and now - self._receipt_warned_at > 3600:
                self._receipt_warned_at = now
                self.say("⚠ recovery budget receipt failed — spend "
                         "refused, lane degraded until receipts land")
            return False
        self._count += n
        self.degraded = False
        return True

    def _write_receipt(self, calls: int) -> bool:
        """Durably land one receipt: tmp + fsync + atomic rename. A torn
        write can only ever hit the tmp file — the receipt itself always
        holds the last GRANTED count."""
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"day": self._day, "calls": calls}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def flush(self, now: float | None = None) -> None:
        """Best-effort re-land of the current count (receipts already
        land per spend; this remains for explicit checkpoint callers)."""
        if self._write_receipt(self._count):
            self.degraded = False

    def stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        self._roll_day(now)
        return {"per_day": self.per_day, "day_calls": self._count,
                "allowance": round(self.allowance(now), 1),
                "degraded": self.degraded,
                "receipt_failures": self.receipt_failures}


async def _signatures_page(rpc, addr: str, **opts) -> list | None:
    """One signature page that keeps the failure/empty distinction:
    Rpc.signatures_page is None when the call did not complete and [] only
    for a real empty page; Rpc.signatures() collapses both to [], which
    let an RPC outage read as a proven history bottom (audit 2026-09-21
    finding 6). A provider without the paged form is taken as-is."""
    paged = getattr(rpc, "signatures_page", None)
    if callable(paged):
        return await paged(addr, **opts)
    return await rpc.signatures(addr, **opts)


class TapeGapReconciler:
    """Bounded mint-tape replay for CRITICAL mints after an observed gap.

    For each critical mint, pages getSignaturesForAddress bounded by the
    gap's [started_at, reconnected_at] block-time window and the page cap,
    fetches only in-window transactions, decodes them with the SAME live
    tape decoder (launch.parse_trade_event over "Program data:" log lines)
    and emits normal trade events, deduplicated by signature. The verdict
    is honest: RECOVERED only when every mint's pre-gap boundary was proven
    by paging past it; a page cap, budget exhaustion or a fetch miss marks
    PARTIAL with the reason; a gap older than max_gap_age_s is
    IRRECOVERABLE and costs nothing. Trades that land in the seconds
    between socket reconnect and per-mint resubscription remain part of
    the transport imprecision the live tape always had — the window is
    never widened past the boundary, so replay can never double-count a
    live-delivered trade from before the disconnect."""

    def __init__(self, rpc, store: FeedGapStore, budget: RecoveryBudget,
                 emit, say, *, max_pages: int = 3, page_limit: int = 100,
                 max_mints: int = 12, max_gap_age_s: float = 900.0,
                 audit=None):
        from .launch import parse_trade_event   # lazy: pulls solders
        self._parse_trade = parse_trade_event
        self.rpc = rpc
        self.store = store
        self.budget = budget
        self.emit = emit
        self.say = say
        self.max_pages = max(1, int(max_pages))
        self.page_limit = max(1, int(page_limit))
        self.max_mints = max(1, int(max_mints))
        self.max_gap_age_s = float(max_gap_age_s)
        self.audit = audit
        self._seen_sigs: dict[str, None] = {}

    def _sig_seen(self, sig: str) -> bool:
        return sig in self._seen_sigs

    def _mark_sig_seen(self, sig: str) -> None:
        """Dedup marks only AFTER a successful fetch (the pump lane's
        post-success rule): a budget-stopped or transiently-missed
        signature stays OWED and is fetched on the next replay instead of
        being skipped forever (1D validator WARN-A)."""
        self._seen_sigs[sig] = None
        while len(self._seen_sigs) > 4000:
            self._seen_sigs.pop(next(iter(self._seen_sigs)))

    def _decode_and_emit(self, tx) -> int:
        """Replayed trades are TAGGED (1D validator WARN-B): every event
        carries ``backfill=True`` plus the tx blockTime as ``ts`` so
        consumers use the REAL trade time in age/decay math. Without the
        tag they stamped arrival time — a block-second-5 trade polluted
        velocity windows and dev-sell age as if it printed at recovery
        time."""
        import base64
        emitted = 0
        block_time = (tx or {}).get("blockTime")
        if isinstance(block_time, bool) \
                or not isinstance(block_time, (int, float)) \
                or block_time <= 0:
            block_time = None    # nonpositive = unplaceable (validator W4)
        logs = ((tx or {}).get("meta") or {}).get("logMessages") or []
        for line in logs:
            if not isinstance(line, str) \
                    or not line.startswith("Program data: "):
                continue
            try:
                raw = base64.b64decode(line[14:])
            except Exception:
                continue
            trade = self._parse_trade(raw)
            if trade:
                event = {"kind": "trade", "backfill": True, **trade}
                if block_time is not None:
                    event["ts"] = float(block_time)
                self.emit(event)
                emitted += 1
        return emitted

    async def _replay_mint(self, mint: str, start: float, end: float
                           ) -> tuple[int, float | None, str]:
        """(events emitted, oldest block time emitted, stop reason).
        Reason "" means the pre-gap boundary was proven for this mint."""
        todo: list[str] = []
        before = None
        proven = False
        for _page in range(self.max_pages):
            if not self.budget.spend():
                return 0, None, "budget-exhausted"
            try:
                sigs = await _signatures_page(
                    self.rpc, mint, limit=self.page_limit,
                    **({"before": before} if before else {}))
            except Exception:
                sigs = None
            if sigs is None:
                # a call that did not complete proves nothing: never
                # "history bottom" (audit 2026-09-21 finding 6)
                return 0, None, "signatures-error"
            if not sigs:
                proven = True          # history bottom is a proven boundary
                break
            for row in sigs:
                block_time = row.get("blockTime")
                if block_time is None:
                    continue           # unbounded row: cannot place it
                if block_time < start:
                    proven = True
                    break
                if block_time <= end and row.get("err") is None:
                    todo.append(row["signature"])
            if proven:
                break
            before = sigs[-1]["signature"]
        reason = "" if proven else "pages-capped"
        emitted = 0
        oldest: float | None = None
        for sig in reversed(todo):     # oldest-first, like every replay lane
            if self._sig_seen(sig):
                continue
            if not self.budget.spend():
                return emitted, oldest, "budget-exhausted"
            try:
                tx = await self.rpc.transaction(sig)
            except Exception:
                tx = None
            if tx is None:
                reason = reason or "tx-fetch-miss"
                continue
            self._mark_sig_seen(sig)
            count = self._decode_and_emit(tx)
            if count:
                emitted += count
                block_time = tx.get("blockTime")
                if isinstance(block_time, (int, float)):
                    oldest = (block_time if oldest is None
                              else min(oldest, block_time))
        return emitted, oldest, reason

    async def recover(self, gap: FeedGap, mints,
                      now: float | None = None) -> FeedGap:
        """Reconcile one tape gap against a SNAPSHOT of the critical set.
        Returns the gap's terminal row."""
        now = time.time() if now is None else float(now)
        if now - gap.started_at > self.max_gap_age_s:
            return self.store.mark_irrecoverable(
                gap.id, reason="gap-older-than-max-age")
        start = gap.started_at
        end = gap.reconnected_at or now
        mints = list(dict.fromkeys(mints))[:self.max_mints]
        total = 0
        oldest: float | None = None
        pages_reason = ""
        for mint in mints:
            emitted, mint_oldest, reason = await self._replay_mint(
                mint, start, end)
            total += emitted
            if mint_oldest is not None:
                oldest = (mint_oldest if oldest is None
                          else min(oldest, mint_oldest))
            if reason == "budget-exhausted":
                # the ration aborts every REMAINING mint too — exhaustion
                # wins the verdict over an earlier per-mint miss, or the
                # PARTIAL is mislabeled and the operator line is skipped
                # (validator W2, the A-then-B scenario)
                pages_reason = reason
                break
            if reason and not pages_reason:
                pages_reason = reason
        if pages_reason == "budget-exhausted":
            # one operator-visible line per gap: the ration stopped the
            # replay — never only a silent PARTIAL row in the ledger
            self.say(f"🩹 tape gap {gap.id}: recovery budget exhausted "
                     f"after {total} event(s) — marked partial")
        if self.audit is not None:
            self.audit.write(
                "ingest", "tape-gap-recovery",
                decision=("partial" if pages_reason else "recovered"),
                reason=pages_reason or "boundary-proven",
                evidence={"gap": gap.id, "mints": len(mints),
                          "events": total,
                          "span_s": round(max(0.0, end - start), 1)},
            )
        if pages_reason:
            return self.store.mark_partial(
                gap.id, reason=pages_reason, rows=total,
                oldest_recovered_at=oldest)
        return self.store.mark_recovered(
            gap.id, rows=total, oldest_recovered_at=oldest,
            evidence={"mints": len(mints),
                      "span_s": round(max(0.0, end - start), 1),
                      "window_end": end})


class PumpGapReconciler:
    """Outage-only birth/migration reconciliation over bounded PUMP program
    signature history (category 1D task 5).

    Runs ONLY after an observed pumpportal gap — never as a permanent
    firehose poll. Pages the Pump program's signatures bounded by the gap's
    block-time window, the page cap and the lane's budget; fetches only
    in-window transactions and decodes them with the existing launch
    decoders (``decode_create_logs``; migrations via the Migrate log marker
    + token balances). Each decoded event becomes ONE normalized nomination
    — ``(mint, "pumpportal-backfill:create")`` or ``:migration`` — into the
    durable discovery inbox, where every normal market/safety gate still
    judges it. Nominations are deduplicated so a replayed span never
    submits twice.

    The verdict is honest by construction: the same socket also carries
    foreign-launchpad births with no replayable program/decoder, so even a
    boundary-proven pump replay terminates PARTIAL with reason
    ``foreign-launchpads-unreplayable`` — those births are left to ordinary
    radar rediscovery. Caps and budget stops carry their own reasons; a gap
    older than the lane's max age is IRRECOVERABLE and costs nothing."""

    FOREIGN_REASON = "foreign-launchpads-unreplayable"

    def __init__(self, rpc, store: FeedGapStore, budget: RecoveryBudget,
                 nominate, say, *, program: str | None = None,
                 max_pages: int = 3, page_limit: int = 200,
                 max_events: int = 40, max_gap_age_s: float = 900.0,
                 audit=None):
        from .launch import (PUMP_PROGRAM, decode_create_logs,
                             decode_migration_mint)
        self._decode_create = decode_create_logs
        self._decode_migration = decode_migration_mint
        self.rpc = rpc
        self.store = store
        self.budget = budget
        self.nominate = nominate       # (mint, source) -> None
        self.say = say
        self.program = program or PUMP_PROGRAM
        self.max_pages = max(1, int(max_pages))
        self.page_limit = max(1, int(page_limit))
        self.max_events = max(1, int(max_events))
        self.max_gap_age_s = float(max_gap_age_s)
        self.audit = audit
        self._nominated: dict[tuple[str, str], None] = {}
        self.undurable_total = 0       # P5: sink refused (not durable)

    def _nominate_once(self, mint: str, kind: str) -> bool:
        """P5 (2026-09-10): the sink's verdict is the truth. A sink that
        returns False did NOT take the nomination durably (spill full,
        disk fault): the coin is not deduped, not counted as recovered,
        and gets its own audit row — the gap's terminal reason says so."""
        key = (mint, kind)
        if key in self._nominated:
            return False
        src = f"pumpportal-backfill:{kind}"
        if self.nominate(mint, src) is False:
            self.undurable_total += 1
            if self.audit is not None:
                self.audit.write(
                    "ingest", "pump-gap-recovery", mint=mint,
                    decision="drop", reason="nomination-not-durable",
                    evidence={"source": src,
                              "undurable_total": self.undurable_total})
            return False
        self._nominated[key] = None
        while len(self._nominated) > 4000:
            self._nominated.pop(next(iter(self._nominated)))
        return True

    def _decode_tx(self, tx) -> tuple[str, str] | None:
        """(mint, kind) for a create/migration transaction, else None."""
        logs = ((tx or {}).get("meta") or {}).get("logMessages") or []
        if any(isinstance(line, str) and "Instruction: Create" in line
               for line in logs):
            ev = self._decode_create(logs)
            if ev and ev.get("mint"):
                return ev["mint"], "create"
            return None
        mint = self._decode_migration(tx)
        if mint:
            return mint, "migration"
        return None

    async def recover(self, gap: FeedGap,
                      now: float | None = None) -> FeedGap:
        now = time.time() if now is None else float(now)
        if now - gap.started_at > self.max_gap_age_s:
            return self.store.mark_irrecoverable(
                gap.id, reason="gap-older-than-max-age")
        start = gap.started_at
        end = gap.reconnected_at or now
        todo: list[str] = []
        before = None
        proven = False
        reason = ""
        for _page in range(self.max_pages):
            if not self.budget.spend():
                reason = "budget-exhausted"
                break
            try:
                sigs = await _signatures_page(
                    self.rpc, self.program, limit=self.page_limit,
                    **({"before": before} if before else {}))
            except Exception:
                sigs = None
            if sigs is None:
                reason = "signatures-error"   # failed call != empty page
                break
            if not sigs:
                proven = True
                break
            for row in sigs:
                block_time = row.get("blockTime")
                if block_time is None:
                    continue
                if block_time < start:
                    proven = True
                    break
                if block_time <= end and row.get("err") is None:
                    todo.append(row["signature"])
            if proven:
                break
            before = sigs[-1]["signature"]
        if not reason and not proven:
            reason = "pages-capped"
        events = 0
        undurable = 0
        oldest: float | None = None
        for sig in reversed(todo):     # oldest-first, like every replay lane
            if events >= self.max_events:
                reason = reason or "events-capped"
                break
            if not self.budget.spend():
                reason = "budget-exhausted"
                break
            try:
                tx = await self.rpc.transaction(sig)
            except Exception:
                tx = None
            if tx is None:
                reason = reason or "tx-fetch-miss"
                continue
            decoded = self._decode_tx(tx)
            if decoded is None:
                continue
            mint, kind = decoded
            undurable_before = self.undurable_total
            if self._nominate_once(mint, kind):
                events += 1
                block_time = tx.get("blockTime")
                if isinstance(block_time, (int, float)):
                    oldest = (block_time if oldest is None
                              else min(oldest, block_time))
            elif self.undurable_total > undurable_before:
                undurable += 1
        if undurable:
            # P5: a nomination the sink could not hold durably is a loss
            # this gap must own — its terminal reason, not a footnote
            reason = "nomination-not-durable"
        if reason == "budget-exhausted":
            # one operator-visible line per gap: the ration stopped the
            # replay — never only a silent PARTIAL row in the ledger
            self.say(f"🩹 pump gap {gap.id}: recovery budget exhausted "
                     f"after {events} nomination(s) — marked partial")
        if self.audit is not None:
            self.audit.write(
                "ingest", "pump-gap-recovery",
                decision="partial",
                reason=reason or self.FOREIGN_REASON,
                evidence={"gap": gap.id, "events": events,
                          "undurable": undurable,
                          "span_s": round(max(0.0, end - start), 1)},
            )
        # even a full pump replay leaves the socket's foreign-launchpad
        # births unreplayable: the honest terminal state is PARTIAL
        return self.store.mark_partial(
            gap.id, reason=reason or self.FOREIGN_REASON, rows=events,
            oldest_recovered_at=oldest)
