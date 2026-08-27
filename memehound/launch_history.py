"""Crash-safe local history for Pump.fun bonding-curve observations.

The launch lane already pays for and keeps these observations in RAM.  This
store only preserves them for analysis; failures are counted and logged but
never escape into the trading path.
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import time
import zlib
from collections.abc import Mapping


SCHEMA = 1
COLUMNS = (
    "observed_at",
    "age_s",
    "sol_raised",
    "price_sol",
    "sol_usd",
    "supply_tokens",
    "market_cap_usd",
    "complete",
)
ROOT = "launch-history"
ACTIVE = "launch-history-active.json"
MAX_TAIL_BYTES = 8 * 1024 * 1024
FSYNC_INTERVAL_S = 60.0
ARCHIVE_ERRORS = (OSError, EOFError, zlib.error, TypeError, ValueError)


class LaunchHistoryStore:
    """One compact record per launch plus an atomic active-run checkpoint."""

    def __init__(self, data_dir: str, log, *, now: float | None = None):
        self.data_dir = data_dir
        self.root = os.path.join(data_dir, ROOT)
        self.active_path = os.path.join(data_dir, ACTIVE)
        self.log = log
        self.appended = 0
        self.checkpoints = 0
        self.errors = 0
        self.last_error = ""
        self._repaired: set[str] = set()
        self._last_fsync = 0.0
        self._day = ""
        self._preserve_interrupted(time.time() if now is None else now)

    def _error(self, operation: str, exc: BaseException) -> None:
        self.errors += 1
        self.last_error = f"{operation}: {exc}"
        try:
            self.log(f"launch history {operation} failed: {exc}")
        except Exception:
            pass

    @staticmethod
    def _day_for(now: float) -> str:
        return time.strftime("%Y%m%d", time.gmtime(now))

    def _path_for(self, now: float) -> str:
        return os.path.join(self.root, f"launches-{self._day_for(now)}.jsonl")

    @staticmethod
    def _history(launch) -> dict:
        return {
            "columns": list(COLUMNS),
            "samples": list(getattr(launch, "curve_history", ()) or ()),
        }

    def _launch_row(self, launch, *, outcome: str | None = None,
                    finalized_at: float | None = None) -> dict:
        row = {
            "schema": SCHEMA,
            "mint": str(launch.mint),
            "symbol": str(getattr(launch, "symbol", "") or ""),
            "t0": round(float(launch.t0), 3),
            "curve_history_v1": self._history(launch),
        }
        if outcome is not None:
            row["outcome"] = str(outcome)
        if finalized_at is not None:
            row["finalized_at"] = round(float(finalized_at), 3)
        return row

    @staticmethod
    def _fsync_dir(path: str) -> None:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(path or ".", flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _atomic_json(self, path: str, payload: Mapping) -> None:
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        tmp = os.path.join(
            parent, f".{os.path.basename(path)}.{os.getpid()}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            self._fsync_dir(parent)
        finally:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass

    def _preserve_interrupted(self, now: float) -> None:
        if not os.path.isfile(self.active_path):
            return
        try:
            interrupted = os.path.join(self.root, "interrupted")
            os.makedirs(interrupted, exist_ok=True)
            stem = f"active-{int(now * 1000)}-{os.getpid()}"
            dest = os.path.join(interrupted, stem + ".json")
            suffix = 1
            while os.path.exists(dest):
                dest = os.path.join(interrupted, f"{stem}-{suffix}.json")
                suffix += 1
            os.replace(self.active_path, dest)
            self._fsync_dir(interrupted)
            self._fsync_dir(self.data_dir)
        except OSError as exc:
            self._error("preserve interrupted checkpoint", exc)

    def _repair_torn_tail(self, path: str) -> None:
        if path in self._repaired or not os.path.isfile(path):
            self._repaired.add(path)
            return
        with open(path, "r+b") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size == 0:
                self._repaired.add(path)
                return
            fh.seek(-1, os.SEEK_END)
            if fh.read(1) == b"\n":
                self._repaired.add(path)
                return
            start = max(0, size - MAX_TAIL_BYTES)
            fh.seek(start)
            tail = fh.read()
            split = tail.rfind(b"\n")
            if split < 0 and start:
                raise ValueError("final launch-history record exceeds tail bound")
            record_start = start + split + 1 if split >= 0 else 0
            candidate = tail[split + 1:] if split >= 0 else tail
            try:
                json.loads(candidate)
            except (json.JSONDecodeError, UnicodeDecodeError):
                fh.truncate(record_start)
            else:
                fh.seek(0, os.SEEK_END)
                fh.write(b"\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._repaired.add(path)

    def _compress(self, path: str) -> None:
        self._repair_torn_tail(path)
        target = path + ".gz"
        tmp = f"{target}.{os.getpid()}.tmp"
        try:
            with gzip.open(tmp, "wb", compresslevel=6) as dst:
                if os.path.isfile(target):
                    with gzip.open(target, "rb") as old:
                        shutil.copyfileobj(old, dst, length=1024 * 1024)
                with open(path, "rb") as src:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
            with open(tmp, "rb") as fh:
                os.fsync(fh.fileno())
            # Read through the complete gzip stream before deleting authority.
            with gzip.open(tmp, "rb") as check:
                while check.read(1024 * 1024):
                    pass
            os.replace(tmp, target)
            self._fsync_dir(self.root)
            os.remove(path)
            self._fsync_dir(self.root)
            self._repaired.discard(path)
        finally:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass

    def _rollover(self, now: float) -> None:
        day = self._day_for(now)
        if day == self._day:
            return
        os.makedirs(self.root, exist_ok=True)
        for name in sorted(os.listdir(self.root)):
            if not (name.startswith("launches-") and name.endswith(".jsonl")):
                continue
            file_day = name[len("launches-"):-len(".jsonl")]
            if file_day < day:
                try:
                    self._compress(os.path.join(self.root, name))
                except ARCHIVE_ERRORS as exc:
                    # Old evidence stays authoritative and retryable.  One bad
                    # historical file must not stop today's collection.
                    self._error(f"compress {name}", exc)
        self._day = day

    def finalize(self, launch, outcome: str, *, now: float | None = None) -> bool:
        now = time.time() if now is None else float(now)
        try:
            self._rollover(now)
            path = self._path_for(now)
            self._repair_torn_tail(path)
            payload = json.dumps(
                self._launch_row(launch, outcome=outcome, finalized_at=now),
                separators=(",", ":"), ensure_ascii=True, allow_nan=False,
            ).encode("ascii") + b"\n"
            os.makedirs(self.root, exist_ok=True)
            with open(path, "ab") as fh:
                fh.write(payload)
                fh.flush()
                if now - self._last_fsync >= FSYNC_INTERVAL_S:
                    os.fsync(fh.fileno())
                    self._last_fsync = now
            self.appended += 1
            return True
        except ARCHIVE_ERRORS as exc:
            self._error("finalize", exc)
            return False

    def checkpoint(self, launches: Mapping[str, object], *,
                   now: float | None = None) -> bool:
        now = time.time() if now is None else float(now)
        try:
            self._rollover(now)
            rows = [self._launch_row(launch)
                    for _mint, launch in sorted(launches.items())]
            self._atomic_json(self.active_path, {
                "schema": SCHEMA,
                "captured_at": round(now, 3),
                "launches": rows,
            })
            self.checkpoints += 1
            return True
        except ARCHIVE_ERRORS as exc:
            self._error("checkpoint", exc)
            return False

    def close(self) -> None:
        """The store holds no open descriptor; present for lifecycle symmetry."""
