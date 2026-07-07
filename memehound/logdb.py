"""SQLite-backed structured event store for memehound logs."""
from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Mapping
from typing import Any


class LogDB:
    """Append-only event database.

    JSONL files remain the compatibility trail; this database mirrors the same
    structured events into indexed columns plus the full payload JSON.
    """

    def __init__(self, path: str):
        self.path = path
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
