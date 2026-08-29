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
    """The durable ledger. One instance per process per file."""

    def __init__(self, path: str, max_rows: int = 200):
        self.path = str(path)
        self.max_rows = max(1, int(max_rows))
        self._rows: dict[str, FeedGap] = {}
        self._irrecoverable_total = 0
        self._seq = 0
        self._load()

    # ------------------------------------------------------------- loading

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        try:
            self._irrecoverable_total = max(
                0, int(payload.get("irrecoverable_total") or 0))
        except (TypeError, ValueError):
            self._irrecoverable_total = 0
        for row in payload.get("gaps") or []:
            gap = self._row_from(row)
            if gap is not None:
                self._rows[gap.id] = gap

    @staticmethod
    def _row_from(row) -> FeedGap | None:
        if not isinstance(row, dict):
            return None
        try:
            state = GapState(str(row["state"]))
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
                reason=str(row.get("reason") or "")[:_TEXT_MAX],
            )
        except (KeyError, TypeError, ValueError):
            return None

    # ------------------------------------------------------------- saving

    def _save(self) -> bool:
        self._prune()
        payload = {
            "v": 1,
            "irrecoverable_total": self._irrecoverable_total,
            "gaps": [{
                "id": gap.id, "feed": gap.feed, "shard": gap.shard,
                "started_at": gap.started_at,
                "reconnected_at": gap.reconnected_at,
                "boundary": dict(gap.boundary),
                "state": gap.state.value,
                "recovered_rows": gap.recovered_rows,
                "oldest_recovered_at": gap.oldest_recovered_at,
                "reason": gap.reason,
            } for gap in self._rows.values()],
        }
        tmp = self.path + ".tmp"
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            try:
                dir_fd = os.open(directory, os.O_RDONLY)
            except OSError:
                return True
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return True
        except OSError:
            # a failed checkpoint never takes the in-memory ledger down;
            # the next transition retries the save
            return False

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
        self._rows[gap.id] = gap
        self._save()
        return gap

    def _transition(self, gap_id: str, **changes) -> FeedGap | None:
        gap = self._rows.get(str(gap_id))
        if gap is None:
            return None
        gap = replace(gap, **changes)
        self._rows[gap.id] = gap
        self._save()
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
            "irrecoverable_total": self._irrecoverable_total,
            "oldest_open_age_s": oldest_open,
            "oldest_pending_age_s": oldest_pending,
        }
