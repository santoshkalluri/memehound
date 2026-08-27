"""Durable shadow-evidence storage and globally bounded checkpoint claims."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
import uuid

from .shadow_outcomes import (
    CHECKPOINTS, DEAD, LIVE_MAX_LATE_S, PENDING, PRICED, TERMINAL, UNKNOWN,
    normalize_mark, valid_dead_provenance, valid_price,
)


ACTIVE_EVIDENCE_ERA = 2
LEGACY_EVIDENCE_ERA = 1
CLAIM_LEASE_S = 60.0
CLAIM_INTERVAL_S = 60.0
TERMINAL_RETENTION_S = 30 * 86400.0
WRITER_BUSY_TIMEOUT_MS = 500
READER_BUSY_TIMEOUT_MS = 250
MAINTENANCE_BATCH = 500


@dataclass(frozen=True)
class ShadowClaim:
    claim_id: str
    mints: tuple[str, ...]
    lane: str


def unique_export_row(row: dict, seen: set[str]) -> bool:
    """At-least-once JSONL export dedupe; legacy id-less rows stay readable."""
    mark_id = row.get("mark_id") if isinstance(row, dict) else None
    if not mark_id:
        return True
    if mark_id in seen:
        return False
    seen.add(mark_id)
    return True


def load_export_tail(path: str, limit: int, max_bytes: int = 4_000_000):
    """Bounded, read-only compatibility view for dashboards and reports."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(max(0, size - max_bytes))
            if fh.tell():
                fh.readline()
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return []
    rows, seen = [], set()
    for line in lines:
        try:
            row = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(row, dict) or not unique_export_row(row, seen):
            continue
        try:
            rows.append(normalize_mark(row))
        except (TypeError, ValueError):
            continue
    return rows[-max(0, int(limit)):]


def _finite(value, default=0.0) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def fingerprint(mark: dict) -> str:
    payload = json.dumps([
        str(mark.get("mint") or ""), str(mark.get("kind") or ""),
        _finite(mark.get("t0")), _finite(mark.get("p0")),
    ], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def evidence_era(mark: dict) -> int:
    """Only the current explicit era is trusted; old/id-less rows stay legacy."""
    value = mark.get("evidence_era")
    mark_id = mark.get("mark_id")
    try:
        store_minted_id = (isinstance(mark_id, str)
                           and uuid.UUID(hex=mark_id).hex == mark_id)
    except (ValueError, AttributeError):
        store_minted_id = False
    return (ACTIVE_EVIDENCE_ERA
            if (type(value) is int and value == ACTIVE_EVIDENCE_ERA
                and store_minted_id)
            else LEGACY_EVIDENCE_ERA)


def stored_fingerprint(mark: dict, era: int) -> str:
    raw = fingerprint(mark)
    return f"era{era}:{raw}" if era == ACTIVE_EVIDENCE_ERA else raw


class ShadowEvidenceStore:
    """SQLite authority. A read-only instance never creates or mutates files."""

    def __init__(self, db_path: str, export_path: str, *, writable: bool):
        self.db_path = db_path
        self.export_path = export_path
        self.writable = bool(writable)
        self.con: sqlite3.Connection | None = None
        self.last_error = ""
        if self.writable:
            os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
            self.con = sqlite3.connect(
                                       db_path,
                                       timeout=WRITER_BUSY_TIMEOUT_MS / 1000.0,
                                       isolation_level=None)
            self.con.row_factory = sqlite3.Row
            self.con.execute("PRAGMA journal_mode=WAL")
            self.con.execute("PRAGMA synchronous=FULL")
            self.con.execute("PRAGMA foreign_keys=ON")
            self.con.execute(
                f"PRAGMA busy_timeout={WRITER_BUSY_TIMEOUT_MS}")
            self._create_schema()
            self._migrate_jsonl()
        elif os.path.isfile(db_path):
            # Reporting consumers need the SQLite authority, including committed
            # WAL rows. mode=ro + query_only joins SQLite's normal read protocol
            # but cannot migrate or mutate the evidence database.
            uri = f"file:{os.path.abspath(db_path)}?mode=ro"
            self.con = sqlite3.connect(
                                       uri, uri=True,
                                       timeout=READER_BUSY_TIMEOUT_MS / 1000.0,
                                       isolation_level=None)
            self.con.row_factory = sqlite3.Row
            self.con.execute("PRAGMA query_only=ON")
            self.con.execute(
                f"PRAGMA busy_timeout={READER_BUSY_TIMEOUT_MS}")

    def _record_error(self, operation: str, exc: BaseException) -> None:
        self.last_error = f"{operation}: {exc}"
        print(f"shadow store {operation} failed: {exc}", file=sys.stderr)

    def close(self):
        if self.con is not None:
            con, self.con = self.con, None
            if self.writable:
                try:
                    checkpoint = con.execute(
                        "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if checkpoint and int(checkpoint[0] or 0) != 0:
                        self._record_error(
                            "checkpoint",
                            RuntimeError("WAL remained busy during shutdown"))
                except (OSError, sqlite3.Error) as exc:
                    self._record_error("checkpoint", exc)
            con.close()

    def _create_schema(self):
        self.con.executescript("""
            CREATE TABLE IF NOT EXISTS shadow_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS shadow_marks (
                mark_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                mint TEXT NOT NULL,
                symbol TEXT NOT NULL,
                kind TEXT NOT NULL,
                t0 REAL NOT NULL,
                p0 REAL NOT NULL,
                features TEXT NOT NULL,
                evidence_era INTEGER NOT NULL,
                terminal_at REAL,
                exported_at REAL
            );
            CREATE INDEX IF NOT EXISTS shadow_marks_kind_time
                ON shadow_marks(evidence_era, kind, t0 DESC);
            CREATE INDEX IF NOT EXISTS shadow_marks_mint_kind_time
                ON shadow_marks(mint, kind, t0 DESC);
            CREATE INDEX IF NOT EXISTS shadow_marks_recent
                ON shadow_marks(t0 DESC, mark_id DESC);
            CREATE TABLE IF NOT EXISTS shadow_checkpoints (
                mark_id TEXT NOT NULL REFERENCES shadow_marks(mark_id)
                    ON DELETE CASCADE,
                checkpoint TEXT NOT NULL,
                due_at REAL NOT NULL,
                status TEXT NOT NULL,
                price REAL,
                source TEXT NOT NULL DEFAULT '',
                observed_at REAL NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt REAL NOT NULL DEFAULT 0,
                claim_id TEXT,
                claim_lane TEXT NOT NULL DEFAULT '',
                claim_expires_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(mark_id, checkpoint)
            );
            CREATE INDEX IF NOT EXISTS shadow_checkpoints_due
                ON shadow_checkpoints(status, due_at, claim_expires_at);
            CREATE INDEX IF NOT EXISTS shadow_checkpoints_claim
                ON shadow_checkpoints(claim_id);
            CREATE TABLE IF NOT EXISTS export_outbox (
                mark_id TEXT PRIMARY KEY REFERENCES shadow_marks(mark_id)
                    ON DELETE CASCADE,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            );
        """)
        self.con.execute(
            "INSERT OR IGNORE INTO shadow_meta(key,value) VALUES('schema','1')")

    @contextmanager
    def transaction(self):
        if not self.writable or self.con is None:
            raise sqlite3.OperationalError("shadow store is read-only")
        self.con.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.con.execute("ROLLBACK")
            raise
        else:
            self.con.execute("COMMIT")

    def _migration_done(self, key: str) -> bool:
        if self.con is None:
            return False
        row = self.con.execute(
            "SELECT value FROM shadow_meta WHERE key=?", (key,)).fetchone()
        return bool(row and row[0] == "done")

    def _migrate_jsonl(self):
        key = "migration:shadow-jsonl:v1"
        if self._migration_done(key):
            return
        rows = []
        try:
            with open(self.export_path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except FileNotFoundError:
            pass
        with self.transaction():
            for row in rows:
                self._import_mark(row, exported=True)
            self.con.execute(
                "INSERT OR REPLACE INTO shadow_meta(key,value) VALUES(?, 'done')",
                (key,))

    def migrate_state(self, marks: list[dict]) -> int:
        if not self.writable or self.con is None:
            return 0
        inserted = 0
        with self.transaction():
            for mark in marks:
                inserted += self._import_mark(mark, exported=False)
        return inserted

    def _import_mark(self, raw: dict, *, exported: bool) -> int:
        mark = normalize_mark(json.loads(json.dumps(raw)))
        if not mark.get("mint") or not mark.get("kind"):
            return 0
        p0 = valid_price(mark.get("p0"))
        if p0 is None:
            return 0
        era = evidence_era(mark)
        raw_fp = fingerprint(mark)
        fp = stored_fingerprint(mark, era)
        fallback_id = (("active-" if era == ACTIVE_EVIDENCE_ERA else "legacy-")
                       + raw_fp)
        mark_id = str(mark.get("mark_id") or fallback_id)
        evicted = bool(mark.get("evicted_unscored"))
        features = mark.get("f") if isinstance(mark.get("f"), dict) else {}
        cur = self.con.execute("""
            INSERT OR IGNORE INTO shadow_marks
                (mark_id,fingerprint,mint,symbol,kind,t0,p0,features,
                 evidence_era,exported_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)
        """, (mark_id, fp, str(mark["mint"]), str(mark.get("symbol") or ""),
                str(mark["kind"]), _finite(mark.get("t0")), p0,
                json.dumps(features, separators=(",", ":"), sort_keys=True),
                era, time.time() if exported else None))
        if cur.rowcount == 0:
            return 0
        for checkpoint, delay in CHECKPOINTS.items():
            meta = mark["outcomes"][checkpoint]
            status = str(meta["status"])
            source = str(meta.get("source") or "legacy")
            reason = str(meta.get("reason") or "")
            if status == DEAD and not valid_dead_provenance(source, reason):
                status, source, reason = (
                    UNKNOWN, "legacy", "unverified-dead-provenance")
            if status == PENDING and era != ACTIVE_EVIDENCE_ERA:
                status, source, reason = (
                    UNKNOWN, "legacy",
                    "legacy-evicted" if evicted else "legacy-unverifiable")
            price = mark.get(checkpoint) if status == PRICED else (
                0.0 if status == DEAD else None)
            self.con.execute("""
                INSERT INTO shadow_checkpoints
                    (mark_id,checkpoint,due_at,status,price,source,observed_at,reason)
                VALUES(?,?,?,?,?,?,?,?)
            """, (mark_id, checkpoint, _finite(mark.get("t0")) + delay,
                    status, price, source, _finite(meta.get("observed_at")), reason))
        self._finalize(mark_id, now=time.time(), enqueue=not exported)
        return 1

    def insert_mark(self, mark: dict) -> dict | None:
        if not self.writable or self.con is None:
            return None
        # The deployed v1 schema has a table-wide UNIQUE(fingerprint). Keep it
        # intact, but namespace new evidence so an identical imported legacy
        # observation cannot reject the first active-era mark.
        fp = stored_fingerprint(mark, ACTIVE_EVIDENCE_ERA)
        mark_id = uuid.uuid4().hex
        try:
            with self.transaction():
                self.con.execute("""
                    INSERT INTO shadow_marks
                        (mark_id,fingerprint,mint,symbol,kind,t0,p0,features,evidence_era)
                    VALUES(?,?,?,?,?,?,?,?,?)
                """, (mark_id, fp, str(mark["mint"]),
                        str(mark.get("symbol") or ""), str(mark["kind"]),
                        float(mark["t0"]), float(mark["p0"]),
                        json.dumps(mark.get("f") or {}, separators=(",", ":"),
                                   sort_keys=True), ACTIVE_EVIDENCE_ERA))
                for checkpoint, delay in CHECKPOINTS.items():
                    self.con.execute("""
                        INSERT INTO shadow_checkpoints
                            (mark_id,checkpoint,due_at,status)
                        VALUES(?,?,?,?)
                    """, (mark_id, checkpoint, float(mark["t0"]) + delay,
                            PENDING))
        except (OSError, sqlite3.Error) as exc:
            self._record_error("insert", exc)
            return None
        return self.get_mark(mark_id)

    def is_duplicate(self, mint: str, kind: str, now: float,
                     window_s: float = 21600.0) -> bool:
        if self.con is None:
            return False
        return self.con.execute("""
            SELECT 1 FROM shadow_marks
            WHERE mint=? AND kind=? AND t0>? AND evidence_era=? LIMIT 1
        """, (mint, kind, now - window_s,
                ACTIVE_EVIDENCE_ERA)).fetchone() is not None

    def _row_to_mark(self, row, checkpoints=None) -> dict:
        mark = {"mark_id": row["mark_id"], "mint": row["mint"],
                "symbol": row["symbol"], "kind": row["kind"],
                "t0": row["t0"], "p0": row["p0"],
                "p15": None, "p60": None, "p240": None,
                "f": json.loads(row["features"] or "{}"), "outcomes": {},
                "evidence_era": row["evidence_era"]}
        cps = (checkpoints if checkpoints is not None else
               self.con.execute("""
                   SELECT * FROM shadow_checkpoints WHERE mark_id=?
               """, (row["mark_id"],)).fetchall())
        for cp in cps:
            key = cp["checkpoint"]
            status = cp["status"]
            mark[key] = cp["price"] if status in (PRICED, DEAD) else None
            meta = {"status": status, "source": cp["source"],
                    "observed_at": cp["observed_at"]}
            if cp["reason"]:
                meta["reason"] = cp["reason"]
            mark["outcomes"][key] = meta
        return normalize_mark(mark)

    def get_mark(self, mark_id: str) -> dict | None:
        if self.con is None:
            return None
        row = self.con.execute(
            "SELECT * FROM shadow_marks WHERE mark_id=?", (mark_id,)).fetchone()
        return self._row_to_mark(row) if row else None

    def get_latest(self, mint: str, kind: str) -> dict | None:
        if self.con is None:
            return None
        row = self.con.execute("""
            SELECT * FROM shadow_marks WHERE mint=? AND kind=?
            ORDER BY t0 DESC LIMIT 1
        """, (mint, kind)).fetchone()
        return self._row_to_mark(row) if row else None

    def has_recent(self, mint: str, kind: str, since: float) -> bool:
        if self.con is None:
            return False
        return self.con.execute("""
            SELECT 1 FROM shadow_marks
            WHERE mint=? AND kind=? AND t0>=? AND evidence_era=? LIMIT 1
        """, (mint, kind, float(since),
                ACTIVE_EVIDENCE_ERA)).fetchone() is not None

    def recent_marks(self, limit: int, *, evidence_era: int | None = None
                     ) -> list[dict]:
        if self.con is None:
            return []
        limit = max(0, int(limit))
        if evidence_era is None:
            rows = self.con.execute(
                "SELECT * FROM shadow_marks "
                "ORDER BY t0 DESC, mark_id DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = self.con.execute(
                "SELECT * FROM shadow_marks WHERE evidence_era=? "
                "ORDER BY t0 DESC, mark_id DESC LIMIT ?",
                (int(evidence_era), limit)).fetchall()
        checkpoints = {row["mark_id"]: [] for row in rows}
        ids = list(checkpoints)
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            placeholders = ",".join("?" for _ in chunk)
            for checkpoint in self.con.execute(f"""
                SELECT * FROM shadow_checkpoints
                WHERE mark_id IN ({placeholders})
            """, chunk):
                checkpoints[checkpoint["mark_id"]].append(checkpoint)
        return [self._row_to_mark(row, checkpoints[row["mark_id"]])
                for row in reversed(rows)]

    def pending_mints(self) -> set[str]:
        if self.con is None:
            return set()
        return {row[0] for row in self.con.execute("""
            SELECT DISTINCT m.mint FROM shadow_marks m
            JOIN shadow_checkpoints c ON c.mark_id=m.mark_id
            WHERE c.status=? AND m.evidence_era=?
        """, (PENDING, ACTIVE_EVIDENCE_ERA))}

    def amend(self, mark_id: str, extra: dict) -> bool:
        if not self.writable or self.con is None or not extra:
            return False
        with self.transaction():
            row = self.con.execute(
                "SELECT features FROM shadow_marks WHERE mark_id=?", (mark_id,)
            ).fetchone()
            if row is None:
                return False
            features = json.loads(row[0] or "{}")
            features.update(extra)
            self.con.execute("UPDATE shadow_marks SET features=? WHERE mark_id=?",
                             (json.dumps(features, separators=(",", ":"),
                                         sort_keys=True), mark_id))
        return True

    def rebase(self, mint: str, price: float, now: float,
               window_s: float) -> list[str]:
        price = valid_price(price)
        if not self.writable or self.con is None or price is None:
            return []
        changed = []
        with self.transaction():
            rows = self.con.execute("""
                SELECT m.* FROM shadow_marks m
                JOIN shadow_checkpoints c ON c.mark_id=m.mark_id
                WHERE m.mint=? AND m.t0>=? AND c.checkpoint='p15'
                  AND c.status=?
            """, (mint, now - window_s, PENDING)).fetchall()
            for row in rows:
                features = json.loads(row["features"] or "{}")
                if features.get("p0_src"):
                    continue
                features["p0_feed"] = row["p0"]
                features["p0_src"] = "jup"
                self.con.execute("""
                    UPDATE shadow_marks SET p0=?, features=? WHERE mark_id=?
                """, (price, json.dumps(features, separators=(",", ":"),
                                      sort_keys=True), row["mark_id"]))
                changed.append(row["mark_id"])
        return changed

    def claim_due(self, now: float, *, limit: int = 50,
                  lane: str = "shadow") -> ShadowClaim | None:
        if not self.writable or self.con is None or limit <= 0:
            return None
        now = float(now)
        with self.transaction():
            row = self.con.execute(
                "SELECT value FROM shadow_meta WHERE key='next_shadow_claim_at'"
            ).fetchone()
            if row and _finite(row[0]) > now:
                return None
            rows = self.con.execute("""
                SELECT m.mint, MIN(c.due_at) AS first_due
                FROM shadow_checkpoints c
                JOIN shadow_marks m ON m.mark_id=c.mark_id
                WHERE c.status=? AND c.due_at<=?
                  AND c.claim_expires_at<=? AND m.evidence_era=?
                GROUP BY m.mint ORDER BY first_due, m.mint LIMIT ?
            """, (PENDING, now, now, ACTIVE_EVIDENCE_ERA,
                    min(50, int(limit)))).fetchall()
            mints = tuple(row["mint"] for row in rows)
            if not mints:
                return None
            claim_id = uuid.uuid4().hex
            placeholders = ",".join("?" for _ in mints)
            self.con.execute(f"""
                UPDATE shadow_checkpoints SET claim_id=?,claim_lane=?,
                    claim_expires_at=?,attempts=attempts+1,last_attempt=?
                WHERE status=? AND due_at<=? AND claim_expires_at<=?
                  AND mark_id IN (SELECT mark_id FROM shadow_marks
                                  WHERE evidence_era=? AND mint IN ({placeholders}))
            """, (claim_id, lane, now + CLAIM_LEASE_S, now, PENDING, now, now,
                    ACTIVE_EVIDENCE_ERA, *mints))
            self.con.execute("""
                INSERT OR REPLACE INTO shadow_meta(key,value)
                VALUES('next_shadow_claim_at',?)
            """, (str(now + CLAIM_INTERVAL_S),))
        return ShadowClaim(claim_id, mints, lane)

    def _set_checkpoint(self, mark_id: str, checkpoint: str, status: str,
                        *, price=None, source: str, observed_at: float,
                        reason: str = ""):
        if status == PRICED:
            price = valid_price(price)
            if price is None:
                raise ValueError("priced shadow outcome needs a valid price")
        elif status == DEAD:
            if not valid_dead_provenance(source, reason):
                raise ValueError("dead shadow outcome needs verified route")
            price = 0.0
        else:
            price = None
        self.con.execute("""
            UPDATE shadow_checkpoints SET status=?,price=?,source=?,observed_at=?,
                reason=?,claim_id=NULL,claim_lane='',claim_expires_at=0
            WHERE mark_id=? AND checkpoint=? AND status=?
        """, (status, price, source, observed_at, reason, mark_id, checkpoint,
                PENDING))

    def _finalize(self, mark_id: str, *, now: float, enqueue: bool = True):
        pending = self.con.execute("""
            SELECT 1 FROM shadow_checkpoints WHERE mark_id=? AND status=? LIMIT 1
        """, (mark_id, PENDING)).fetchone()
        if pending:
            return
        self.con.execute("""
            UPDATE shadow_marks SET terminal_at=COALESCE(terminal_at,?)
            WHERE mark_id=?
        """, (now, mark_id))
        if enqueue:
            payload = json.dumps(self.get_mark(mark_id), separators=(",", ":"),
                                 sort_keys=True)
            self.con.execute("""
                INSERT OR IGNORE INTO export_outbox(mark_id,payload,created_at)
                VALUES(?,?,?)
            """, (mark_id, payload, now))

    def fill_claim(self, claim_id: str, prices: dict[str, float], *,
                   attempted_mints=None, dead_mints=None, source: str,
                   observed_at: float) -> int:
        if not self.writable or self.con is None:
            return 0
        attempted = set(prices if attempted_mints is None else attempted_mints)
        dead = set(dead_mints or ())
        if dead and not valid_dead_provenance(source, "verified-no-route"):
            raise ValueError("dead outcomes require verified router provenance")
        changed, touched = 0, set()
        with self.transaction():
            rows = self.con.execute("""
                SELECT c.*,m.mint FROM shadow_checkpoints c
                JOIN shadow_marks m ON m.mark_id=c.mark_id
                WHERE c.claim_id=? AND c.status=?
            """, (claim_id, PENDING)).fetchall()
            for row in rows:
                mint, now = row["mint"], float(observed_at)
                late = now > row["due_at"] + LIVE_MAX_LATE_S
                price = valid_price(prices.get(mint))
                if mint in dead:
                    self._set_checkpoint(row["mark_id"], row["checkpoint"], DEAD,
                                         source=source, observed_at=now,
                                         reason="verified-no-route")
                elif late and mint in attempted:
                    self._set_checkpoint(row["mark_id"], row["checkpoint"],
                                         UNKNOWN, source=source, observed_at=now,
                                         reason="provider-missing")
                elif not late and price is not None:
                    self._set_checkpoint(row["mark_id"], row["checkpoint"],
                                         PRICED, price=price, source=source,
                                         observed_at=now)
                else:
                    self.con.execute("""
                        UPDATE shadow_checkpoints SET claim_id=NULL,claim_lane='',
                            claim_expires_at=0 WHERE mark_id=? AND checkpoint=?
                    """, (row["mark_id"], row["checkpoint"]))
                    continue
                changed += 1
                touched.add(row["mark_id"])
            for mark_id in touched:
                self._finalize(mark_id, now=float(observed_at))
        return changed

    def fill(self, prices: dict[str, float], *, attempted_mints=None,
             dead_mints=None, source: str, observed_at: float) -> int:
        if not self.writable or self.con is None:
            return 0
        attempted = set(prices if attempted_mints is None else attempted_mints)
        dead = set(dead_mints or ())
        if dead and not valid_dead_provenance(source, "verified-no-route"):
            raise ValueError("dead outcomes require verified router provenance")
        scope = attempted | set(prices) | dead
        if not scope:
            return 0
        placeholders = ",".join("?" for _ in scope)
        changed, touched = 0, set()
        with self.transaction():
            rows = self.con.execute(f"""
                SELECT c.*,m.mint FROM shadow_checkpoints c
                JOIN shadow_marks m ON m.mark_id=c.mark_id
                WHERE c.status=? AND c.due_at<=? AND m.evidence_era=?
                  AND m.mint IN ({placeholders})
            """, (PENDING, observed_at, ACTIVE_EVIDENCE_ERA,
                    *scope)).fetchall()
            for row in rows:
                mint = row["mint"]
                late = observed_at > row["due_at"] + LIVE_MAX_LATE_S
                price = valid_price(prices.get(mint))
                if mint in dead:
                    self._set_checkpoint(row["mark_id"], row["checkpoint"], DEAD,
                                         source=source, observed_at=observed_at,
                                         reason="verified-no-route")
                elif late and mint in attempted:
                    self._set_checkpoint(row["mark_id"], row["checkpoint"],
                                         UNKNOWN, source=source,
                                         observed_at=observed_at,
                                         reason="provider-missing")
                elif not late and price is not None:
                    self._set_checkpoint(row["mark_id"], row["checkpoint"],
                                         PRICED, price=price, source=source,
                                         observed_at=observed_at)
                else:
                    continue
                changed += 1
                touched.add(row["mark_id"])
            for mark_id in touched:
                self._finalize(mark_id, now=observed_at)
        return changed

    def expire_unattempted(self, now: float) -> int:
        if not self.writable or self.con is None:
            return 0
        cutoff = float(now) - LIVE_MAX_LATE_S
        candidate = self.con.execute("""
            SELECT 1 FROM shadow_checkpoints c
            JOIN shadow_marks m ON m.mark_id=c.mark_id
            WHERE c.status=? AND c.due_at<?
              AND m.evidence_era=? LIMIT 1
        """, (PENDING, cutoff,
                ACTIVE_EVIDENCE_ERA)).fetchone()
        if candidate is None:
            return 0
        changed, touched = 0, set()
        with self.transaction():
            rows = self.con.execute("""
                SELECT c.mark_id,c.checkpoint,c.attempts
                FROM shadow_checkpoints c
                JOIN shadow_marks m ON m.mark_id=c.mark_id
                WHERE c.status=? AND c.due_at<?
                  AND m.evidence_era=?
                ORDER BY c.due_at,c.mark_id,c.checkpoint LIMIT ?
            """, (PENDING, cutoff, ACTIVE_EVIDENCE_ERA,
                    MAINTENANCE_BATCH)).fetchall()
            for row in rows:
                attempted = int(row["attempts"] or 0) > 0
                self._set_checkpoint(row["mark_id"], row["checkpoint"], UNKNOWN,
                                     source="shadow-scheduler", observed_at=now,
                                     reason=("provider-missing" if attempted
                                             else "scheduler-backlog"))
                changed += 1
                touched.add(row["mark_id"])
            for mark_id in touched:
                self._finalize(mark_id, now=now)
        return changed

    def prune_terminal(self, now: float, retention_s: float,
                       *, daily_throttle: bool = False) -> int:
        if not self.writable or self.con is None:
            return 0
        with self.transaction():
            if daily_throttle:
                row = self.con.execute("""
                    SELECT value FROM shadow_meta WHERE key='last_shadow_prune_at'
                """).fetchone()
                if row and _finite(row[0]) > now - 86400:
                    return 0
            cur = self.con.execute("""
                DELETE FROM shadow_marks
                WHERE mark_id IN (
                    SELECT m.mark_id FROM shadow_marks m
                    WHERE m.terminal_at IS NOT NULL AND m.terminal_at<?
                      AND m.exported_at IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM export_outbox o
                                      WHERE o.mark_id=m.mark_id)
                    ORDER BY m.terminal_at,m.mark_id LIMIT ?)
            """, (float(now) - max(0.0, float(retention_s)),
                    MAINTENANCE_BATCH))
            if daily_throttle:
                self.con.execute("""
                    INSERT OR REPLACE INTO shadow_meta(key,value)
                    VALUES('last_shadow_prune_at',?)
                """, (str(float(now)),))
            return cur.rowcount

    def force_outcome(self, mark_id: str, checkpoint: str, *, price: float,
                      observed_at: float):
        if not self.writable or self.con is None:
            return False
        with self.transaction():
            self._set_checkpoint(mark_id, checkpoint, PRICED, price=price,
                                 source="test", observed_at=observed_at)
            self._finalize(mark_id, now=observed_at)
        return True

    def _active_rows(self, kinds, checkpoint="p60", lookback=12):
        if self.con is None:
            return []
        kinds = tuple(kinds)
        if not kinds:
            return []
        placeholders = ",".join("?" for _ in kinds)
        rows = self.con.execute(f"""
            SELECT m.*,c.status,c.price FROM shadow_marks m
            JOIN shadow_checkpoints c ON c.mark_id=m.mark_id
            WHERE m.evidence_era=? AND m.kind IN ({placeholders})
              AND c.checkpoint=? AND c.status IN (?,?)
            ORDER BY m.t0 DESC LIMIT ?
        """, (ACTIVE_EVIDENCE_ERA, *kinds, checkpoint, PRICED, DEAD,
                int(lookback))).fetchall()
        return rows

    def recent_hit_rate(self, kinds, lookback: int, path_aware: bool):
        rows = self._active_rows(kinds, "p60", lookback * 4 if path_aware
                                 else lookback)
        scored = []
        for row in rows:
            if path_aware:
                cp = self.con.execute("""
                    SELECT status,price FROM shadow_checkpoints
                    WHERE mark_id=? AND checkpoint='p240'
                """, (row["mark_id"],)).fetchone()
                if cp is None or cp["status"] not in (PRICED, DEAD):
                    continue
                scored.append((row, cp))
                if len(scored) >= lookback:
                    break
            else:
                scored.append((row, None))
        if not scored:
            return 0.5, 0
        hits = 0
        for row, p240 in scored:
            hit = float(row["price"]) > float(row["p0"])
            if p240 is not None:
                hit = hit and float(p240["price"]) > float(row["p0"])
            hits += int(hit)
        return hits / len(scored), len(scored)

    def stats(self) -> dict:
        if self.con is None:
            return {}
        kinds = [row[0] for row in self.con.execute("""
            SELECT DISTINCT kind FROM shadow_marks WHERE evidence_era=?
            ORDER BY kind
        """, (ACTIVE_EVIDENCE_ERA,))]
        out = {}
        for kind in kinds:
            rows = self._active_rows((kind,), "p60", 1_000_000)
            if not rows:
                out[kind] = {"n": 0}
                continue
            rets = sorted((float(row["price"]) / float(row["p0"]) - 1) * 100
                          for row in rows)
            out[kind] = {
                "n": len(rows),
                "hit_rate_60m": round(sum(r > 0 for r in rets) / len(rows), 2),
                "median_60m_pct": round(rets[len(rets) // 2], 1),
            }
        return out

    def flush_exports(self) -> int:
        if not self.writable or self.con is None:
            return 0
        rows = self.con.execute(
            "SELECT mark_id,payload FROM export_outbox ORDER BY created_at"
        ).fetchall()
        if not rows:
            return 0
        delivered = []
        try:
            os.makedirs(os.path.dirname(self.export_path) or ".", exist_ok=True)
            with open(self.export_path, "a", encoding="utf-8") as fh:
                for row in rows:
                    # At-least-once delivery: a crash after fsync but before DB
                    # acknowledgement may append a duplicate. Stable mark_id
                    # makes every compatibility reader remove it cheaply.
                    fh.write(row["payload"] + "\n")
                    delivered.append(row["mark_id"])
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            return 0
        with self.transaction():
            for mark_id in delivered:
                self.con.execute(
                    "DELETE FROM export_outbox WHERE mark_id=?", (mark_id,))
                self.con.execute("""
                    UPDATE shadow_marks SET exported_at=? WHERE mark_id=?
                """, (time.time(), mark_id))
        return len(delivered)
