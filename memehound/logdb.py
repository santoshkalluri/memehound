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

    def __init__(self, path: str, retention=None):
        self.path = path
        self.retention = dict(retention or {})
        self._con: sqlite3.Connection | None = None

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

    def _write_retention_rows(self, rows) -> None:
        if not rows:
            return
        ts = float(rows[0][1] or time.time())
        month = time.strftime("%Y-%m", time.localtime(ts))
        root = os.path.join(self._retention_dir(), month)
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, f"events-{rows[0][0]}-{rows[-1][0]}.jsonl.gz")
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
        if not self._retention_enabled():
            return
        max_rows = self._retention_max_rows()
        total = self.count()
        over = total - max_rows
        if over <= 0:
            return
        to_purge = min(over, self._retention_batch_rows())
        rows = self.con.execute(
            "select id, t, payload_json from events order by id limit ?",
            (to_purge,),
        ).fetchall()
        if not rows:
            return
        self._write_retention_rows(rows)
        self.con.executemany(
            "delete from events where id = ?",
            [(int(row[0]),) for row in rows],
        )
        self.con.commit()

    def count(self) -> int:
        return int(self.con.execute("select count(*) from events").fetchone()[0])

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None


def db_file_size(path: str) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.path.getsize(path + suffix)
        except OSError:
            pass
    return total
