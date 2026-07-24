"""SQLite-backed structured event store for memehound logs."""
from __future__ import annotations

import gzip
import json
import os
import sqlite3
import time
from collections.abc import Mapping
from typing import Any


class LogDB:
    """Append-only event database.

    JSONL files remain the compatibility trail; this database mirrors the same
    structured events into indexed columns plus the full payload JSON.
    """

    STAGE_SWEEP_INTERVAL_S = 300.0     # per-stage cap sweeps (tests override)
    # passive consumers (the top viewer) flip this off: retention sweeps are
    # 6 index scans of a multi-GB DB plus gzip archiving — the DAEMON is the
    # sole enforcer; a read-mostly viewer doing it too burned 14%+ CPU
    # (page-2 profile 2026-07-24) and raced the daemon's own sweeps
    enforce_retention = True

    def __init__(self, path: str, retention=None):
        self.path = path
        self.retention = dict(retention or {})
        self._con: sqlite3.Connection | None = None
        self._stage_swept_at = 0.0
        self._archive_pruned_at = 0.0
        # cached live row total for retention checks. A full count(*) per
        # write batch was fine at the 2M cap (7ms measured at 636k rows,
        # 2026-07-11) but extrapolates to ~165ms at the 15M cap — at the
        # event bus's 4 flushes/s that is most of a core spent counting.
        # All inserts/deletes go through this class, so exact O(1)
        # bookkeeping is safe; the 30s stage sweep resyncs it anyway.
        self._live_rows: int | None = None

    @property
    def con(self) -> sqlite3.Connection:
        if self._con is None:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._con = sqlite3.connect(self.path, timeout=5.0,
                                        check_same_thread=False)
            self._con.execute("pragma journal_mode=wal")
            self._con.execute("pragma synchronous=normal")
            self._con.execute("pragma busy_timeout=5000")
            self._ensure_schema()
        return self._con

    def _ensure_schema(self) -> None:
        self._con.execute(
            """
            create table if not exists events (
                id integer primary key autoincrement,
                t real not null,
                stage text not null,
                action text not null,
                decision text,
                reason text,
                mint text,
                symbol text,
                wallet text,
                side text,
                mode text,
                payload_json text not null
            )
            """
        )
        for sql in (
            "create index if not exists idx_events_t on events(t)",
            "create index if not exists idx_events_stage_t on events(stage, t)",
            "create index if not exists idx_events_mint_t on events(mint, t)",
            "create index if not exists idx_events_decision_reason "
            "on events(decision, reason)",
        ):
            self._con.execute(sql)

    @staticmethod
    def _col(row: Mapping[str, Any], key: str) -> Any:
        value = row.get(key)
        if isinstance(value, (str, int, float)) or value is None:
            return value
        return json.dumps(value, separators=(",", ":"), sort_keys=True)

    def write_event(self, row: Mapping[str, Any]) -> None:
        self.write_events([row])

    def write_events(self, rows: list[Mapping[str, Any]]) -> None:
        if not rows:
            return
        payloads = []
        for row in rows:
            payload = json.dumps(row, separators=(",", ":"), sort_keys=True)
            payloads.append(
                (
                    float(row.get("t") or 0.0),
                    str(row.get("stage") or ""),
                    str(row.get("action") or ""),
                    self._col(row, "decision"),
                    self._col(row, "reason"),
                    self._col(row, "mint"),
                    self._col(row, "symbol"),
                    self._col(row, "wallet"),
                    self._col(row, "side"),
                    self._col(row, "mode"),
                    payload,
                )
            )
        self.con.executemany(
            """
            insert into events (
                t, stage, action, decision, reason, mint, symbol, wallet,
                side, mode, payload_json
            ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            payloads,
        )
        self.con.commit()
        if self._live_rows is not None:
            self._live_rows += len(payloads)
        self._enforce_retention()

    def _retention_enabled(self) -> bool:
        return bool(self.retention.get("enabled")) and self._retention_max_rows() > 0

    def _retention_max_rows(self) -> int:
        try:
            return max(0, int(self.retention.get("max_rows") or 0))
        except (TypeError, ValueError):
            return 0

    def _retention_batch_rows(self) -> int:
        try:
            return max(1, int(self.retention.get("batch_rows") or 10_000))
        except (TypeError, ValueError):
            return 10_000

    def _retention_dir(self) -> str:
        root = self.retention.get("archive_dir")
        if not root:
            root = os.path.join(os.path.dirname(self.path), "memehound-db-archive")
        return str(root)

    def _archive_keep_days(self) -> int:
        try:
            return max(0, int(self.retention.get("archive_keep_days") or 0))
        except (TypeError, ValueError):
            return 0

    def _stage_max_rows(self) -> dict[str, int]:
        caps = self.retention.get("stage_max_rows")
        if not isinstance(caps, Mapping):
            return {}
        out = {}
        for stage, cap in caps.items():
            try:
                cap = int(cap)
            except (TypeError, ValueError):
                continue
            if cap > 0:
                out[str(stage)] = cap
        return out

    def _write_retention_rows(self, rows) -> None:
        if not rows:
            return
        ts = float(rows[0][1] or time.time())
        month = time.strftime("%Y-%m", time.localtime(ts))
        root = os.path.join(self._retention_dir(), month)
        os.makedirs(root, exist_ok=True)
        # roll by hour, appending: one file per hour instead of one per purge
        # batch (the old id-range names piled up ~50k files/day in one dir)
        hour = time.strftime("%Y%m%d-%H", time.localtime(ts))
        path = os.path.join(root, f"events-{hour}.jsonl.gz")
        fh = gzip.open(path, "at", encoding="utf-8")
        try:
            for row_id, _ts, payload_json in rows:
                try:
                    payload = json.loads(payload_json)
                except Exception:
                    payload = {"payload_json": payload_json}
                if not isinstance(payload, dict):
                    payload = {"payload": payload}
                payload["_archive"] = {"table": "events", "id": int(row_id)}
                fh.write(json.dumps(payload, separators=(",", ":"),
                                    sort_keys=True) + "\n")
        finally:
            fh.close()

    def _enforce_retention(self) -> None:
        if not self.enforce_retention or not self._retention_enabled():
            return
        max_rows = self._retention_max_rows()
        if self._live_rows is None:
            self._live_rows = self.count()
        over = self._live_rows - max_rows
        if over > 0:
            to_purge = min(over, self._retention_batch_rows())
            rows = self.con.execute(
                "select id, t, payload_json from events order by id limit ?",
                (to_purge,),
            ).fetchall()
            if rows:
                self._write_retention_rows(rows)
                self.con.executemany(
                    "delete from events where id = ?",
                    [(int(row[0]),) for row in rows],
                )
                self.con.commit()
                self._live_rows -= len(rows)
        self._enforce_stage_caps()
        self._prune_archive()

    def _enforce_stage_caps(self) -> None:
        """Per-stage row caps: the radar firehose (85% of rows in production)
        must not evict the copy/scout/wallet decision trail. Throttled — a
        count per capped stage on every write would be pure overhead."""
        caps = self._stage_max_rows()
        if not caps:
            return
        now = time.monotonic()
        # each sweep = a full count + one count per capped stage (~6 index
        # scans of a multi-GB DB). At 30s that was ~10% CPU in every process
        # holding the DB open; at 5min the overshoot between sweeps stays
        # thousands of rows against caps in the millions.
        if now - self._stage_swept_at < self.STAGE_SWEEP_INTERVAL_S:
            return
        self._stage_swept_at = now
        self._live_rows = self.count()      # periodic resync of the cache
        for stage, cap in caps.items():
            total = int(self.con.execute(
                "select count(*) from events where stage = ?", (stage,)
            ).fetchone()[0])
            over = total - cap
            if over <= 0:
                continue
            rows = self.con.execute(
                "select id, t, payload_json from events where stage = ? "
                "order by id limit ?",
                (stage, min(over, self._retention_batch_rows())),
            ).fetchall()
            if not rows:
                continue
            self._write_retention_rows(rows)
            self.con.executemany(
                "delete from events where id = ?",
                [(int(row[0]),) for row in rows],
            )
            self.con.commit()
            if self._live_rows is not None:
                self._live_rows -= len(rows)

    def _prune_archive(self) -> None:
        """Delete archive files older than archive_keep_days (0 = keep all).
        Throttled to one sweep per hour — it walks the archive tree."""
        keep_days = self._archive_keep_days()
        if not keep_days:
            return
        now = time.monotonic()
        if now - self._archive_pruned_at < 3600.0:
            return
        self._archive_pruned_at = now
        cutoff = time.time() - keep_days * 86400
        root = self._retention_dir()
        try:
            months = sorted(os.listdir(root))
        except OSError:
            return
        for month in months:
            mdir = os.path.join(root, month)
            if not os.path.isdir(mdir):
                continue
            try:
                names = os.listdir(mdir)
            except OSError:
                continue
            for name in names:
                path = os.path.join(mdir, name)
                try:
                    if os.path.getmtime(path) < cutoff:
                        os.remove(path)
                except OSError:
                    pass
            try:
                if not os.listdir(mdir):
                    os.rmdir(mdir)
            except OSError:
                pass

    def count(self) -> int:
        return int(self.con.execute("select count(*) from events").fetchone()[0])

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None
            self._live_rows = None


def _cfg_get(obj, name: str, default=None):
    try:
        return getattr(obj, name)
    except AttributeError:
        return default


def retention_config(acfg, data_dir: str) -> dict:
    """The ONE builder of a LogDB retention dict from an audit config section.

    Both consumers (AuditTrail's direct writer and the event bus's sqlite
    subscriber) must use this — a private copy in one of them is how the
    stage caps shipped armed in tests and dead in production (2026-07-10)."""
    enabled = bool(_cfg_get(acfg, "db_retention_enabled", False)) if acfg else False
    max_rows = (int(_cfg_get(acfg, "db_retention_max_rows", 0) or 0)
                if acfg else 0)
    root = (_cfg_get(acfg, "db_retention_" "archive_dir", "memehound-db-archive")
            if acfg else "memehound-db-archive")
    if root and not os.path.isabs(root):
        root = os.path.join(data_dir, root)
    # every firehose stage needs its own cap: with only radar capped, the
    # api+gmgn streams (~535k rows/day) refill the global ceiling in ~3 days
    # and the stage-blind global purge evicts the sparse decision-trail rows
    # (copy/scout/trade/wallet) all over again
    stage_caps = {}
    # gmgn_x/launch joined the cappable set 2026-07-14 (gmgn_x at 258k rows
    # and ~150k/day uncapped) — coordinate with codex before restructuring
    for stage in ("radar", "api", "gmgn", "gmgn_x", "launch"):
        cap = (int(_cfg_get(acfg, f"db_retention_{stage}_max_rows", 0) or 0)
               if acfg else 0)
        if cap > 0:
            stage_caps[stage] = cap
    return {
        "enabled": enabled,
        "max_rows": max_rows,
        "archive_dir": root,
        "batch_rows": (int(_cfg_get(acfg, "db_retention_batch_rows", 10_000)
                           or 10_000) if acfg else 10_000),
        "stage_max_rows": stage_caps,
        "archive_keep_days": (int(_cfg_get(acfg, "db_retention_archive_keep_days",
                                           0) or 0) if acfg else 0),
    }


def db_file_size(path: str) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.path.getsize(path + suffix)
        except OSError:
            pass
    return total
