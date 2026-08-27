"""One-minute candles made only from prices Memehound already received."""
from __future__ import annotations

import gzip
import json
import math
import os
import shutil
import time
import zlib
from collections import defaultdict
from collections.abc import Iterable


SCHEMA = 1
ROOT = "price-candles"
ACTIVE = "price-candles-active.json"
BUCKET_S = 60
LATE_GRACE_S = 30
MAX_TAIL_BYTES = 8 * 1024 * 1024
FSYNC_INTERVAL_S = 60.0
ARCHIVE_ERRORS = (OSError, EOFError, zlib.error, TypeError, ValueError)


class PriceCandleStore:
    """RAM OHLC aggregation with crash-safe local checkpoint and rotation."""

    def __init__(self, data_dir: str, log, *, retention_days: int = 90,
                 now: float | None = None):
        self.data_dir = data_dir
        self.root = os.path.join(data_dir, ROOT)
        self.active_path = os.path.join(data_dir, ACTIVE)
        self.log = log
        self.retention_days = max(1, int(retention_days))
        self._candles: dict[tuple, dict] = {}
        self._flushed_before = 0
        self._repaired: set[str] = set()
        self._day = ""
        self._last_fsync = 0.0
        self.observations = 0
        self.written = 0
        self.errors = 0
        self.late_dropped = 0
        self.invalid_dropped = 0
        self.last_error = ""
        self._restore()
        try:
            self._rollover(time.time() if now is None else float(now))
        except ARCHIVE_ERRORS as exc:
            self._error("startup rollover", exc)

    def _error(self, operation: str, exc: BaseException) -> None:
        self.errors += 1
        self.last_error = f"{operation}: {exc}"
        try:
            self.log(f"price candles {operation} failed: {exc}")
        except Exception:
            pass

    @staticmethod
    def _day_for(ts: float) -> str:
        return time.strftime("%Y%m%d", time.gmtime(ts))

    def _path_for(self, ts: float) -> str:
        return os.path.join(self.root, f"candles-{self._day_for(ts)}.jsonl")

    @staticmethod
    def _fsync_dir(path: str) -> None:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(path or ".", flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _atomic_json(self, path: str, payload: dict) -> None:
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

    @staticmethod
    def _key(row: dict) -> tuple:
        return (int(row["minute"]), str(row["mint"]),
                str(row["instrument"]), row.get("amount_raw"))

    @staticmethod
    def _serial(row: dict) -> dict:
        out = {k: v for k, v in row.items() if not k.startswith("_")}
        out["roles"] = sorted(row.get("roles") or ())
        out["contexts"] = sorted(row.get("contexts") or ())
        return out

    @staticmethod
    def _internal(row: dict) -> dict:
        out = dict(row)
        out["roles"] = set(row.get("roles") or ())
        out["contexts"] = set(row.get("contexts") or ())
        saved_seen = out.pop("seen_at", None)
        seen = saved_seen if isinstance(saved_seen, list) else (
            row.get("first_at"), row.get("last_at"))
        out["_seen"] = {
            float(value) for value in seen
            if isinstance(value, (int, float)) and float(value) > 0
        }
        return out

    @classmethod
    def _checkpoint_serial(cls, row: dict) -> dict:
        out = cls._serial(row)
        out["seen_at"] = sorted(float(value)
                                for value in row.get("_seen") or ())
        return out

    def _preserve_bad_checkpoint(self) -> None:
        try:
            os.makedirs(os.path.join(self.root, "interrupted"), exist_ok=True)
            dest = os.path.join(
                self.root, "interrupted",
                f"active-corrupt-{int(time.time() * 1000)}-{os.getpid()}.json")
            os.replace(self.active_path, dest)
        except OSError:
            pass

    def _restore(self) -> None:
        if not os.path.isfile(self.active_path):
            return
        try:
            with open(self.active_path, encoding="utf-8") as fh:
                payload = json.load(fh)
            if not isinstance(payload, dict):
                raise ValueError("active candle checkpoint is not an object")
            if payload.get("schema") != SCHEMA:
                raise ValueError("unsupported active candle schema")
            candles = payload.get("candles", [])
            if candles is None:
                candles = []
            if not isinstance(candles, list):
                raise ValueError("active candle rows are not a list")
            self._flushed_before = max(
                0, int(payload.get("flushed_before") or 0))
            for raw in candles:
                if not isinstance(raw, dict):
                    raise ValueError("active candle row is not an object")
                row = self._internal(raw)
                self._candles[self._key(row)] = row
        except (OSError, KeyError, OverflowError, TypeError, ValueError,
                json.JSONDecodeError) as exc:
            self._error("restore", exc)
            self._preserve_bad_checkpoint()

    @staticmethod
    def _clean_labels(values: Iterable[str] | None, limit: int) -> set[str]:
        out = set()
        for value in values or ():
            value = str(value or "").strip()
            if value:
                out.add(value[:limit])
            if len(out) >= 8:
                break
        return out

    def observe(self, mint: str, price: float, observed_at: float | None = None,
                *, instrument: str, roles: Iterable[str] = (),
                context: str = "", liquidity_usd: float | None = None,
                amount_raw: int | None = None) -> bool:
        try:
            mint = str(mint or "").strip()
            instrument = str(instrument or "").strip()
            price = float(price)
            observed_at = (time.time() if observed_at is None
                           else float(observed_at))
        except (TypeError, ValueError):
            self.invalid_dropped += 1
            return False
        if (not mint or not instrument or price <= 0
                or not math.isfinite(price) or observed_at <= 0
                or not math.isfinite(observed_at)):
            self.invalid_dropped += 1
            return False
        mint = mint[:128]
        instrument = instrument[:64]
        bucket = int(observed_at // BUCKET_S) * BUCKET_S
        if bucket < self._flushed_before:
            self.late_dropped += 1
            return False
        if (not isinstance(amount_raw, int) or isinstance(amount_raw, bool)
                or amount_raw <= 0):
            amount_raw = None
        try:
            liquidity = (None if liquidity_usd is None
                         else float(liquidity_usd))
        except (TypeError, ValueError):
            liquidity = None
        if liquidity is not None and (liquidity < 0
                                      or not math.isfinite(liquidity)):
            liquidity = None
        key = (bucket, mint, instrument, amount_raw)
        row = self._candles.get(key)
        if row is None:
            candle_id = f"{bucket}:{mint}:{instrument}:{amount_raw or 0}"
            row = {
                "schema": SCHEMA,
                "candle_id": candle_id,
                "minute": bucket,
                "mint": mint,
                "instrument": instrument,
                "amount_raw": amount_raw,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "observations": 1,
                "first_at": observed_at,
                "last_at": observed_at,
                "liquidity_usd": liquidity,
                "roles": self._clean_labels(roles, 32),
                "contexts": self._clean_labels((context,), 128),
                "_seen": {observed_at},
            }
            self._candles[key] = row
        else:
            if observed_at in row["_seen"]:
                return False
            row["_seen"].add(observed_at)
            row["high"] = max(float(row["high"]), price)
            row["low"] = min(float(row["low"]), price)
            if observed_at < float(row["first_at"]):
                row["first_at"] = observed_at
                row["open"] = price
            if observed_at >= float(row["last_at"]):
                row["last_at"] = observed_at
                row["close"] = price
                row["liquidity_usd"] = liquidity
            row["observations"] = int(row["observations"]) + 1
            row["roles"].update(self._clean_labels(roles, 32))
            row["contexts"].update(self._clean_labels((context,), 128))
            if len(row["contexts"]) > 8:
                row["contexts"] = set(sorted(row["contexts"])[:8])
        self.observations += 1
        return True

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
                raise ValueError("final candle record exceeds tail bound")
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

    def _append_rows(self, path: str, rows: list[dict], now: float) -> bool:
        try:
            os.makedirs(self.root, exist_ok=True)
            self._repair_torn_tail(path)
            payload = "".join(
                json.dumps(self._serial(row), separators=(",", ":"),
                           ensure_ascii=True, allow_nan=False) + "\n"
                for row in rows).encode("ascii")
            with open(path, "ab") as fh:
                fh.write(payload)
                fh.flush()
                if now - self._last_fsync >= FSYNC_INTERVAL_S:
                    os.fsync(fh.fileno())
                    self._last_fsync = now
            return True
        except ARCHIVE_ERRORS as exc:
            self._error("append", exc)
            return False

    def flush(self, *, now: float | None = None,
              include_open: bool = False) -> int:
        now = time.time() if now is None else float(now)
        due = [key for key, row in self._candles.items()
               if include_open
               or int(row["minute"]) + BUCKET_S <= now - LATE_GRACE_S]
        by_path: dict[str, list[tuple[tuple, dict]]] = defaultdict(list)
        for key in sorted(due):
            row = self._candles[key]
            by_path[self._path_for(float(row["minute"]))].append((key, row))
        removed = 0
        max_end = self._flushed_before
        for path, keyed_rows in by_path.items():
            if not self._append_rows(path, [row for _key, row in keyed_rows], now):
                continue
            for key, row in keyed_rows:
                self._candles.pop(key, None)
                max_end = max(max_end, int(row["minute"]) + BUCKET_S)
                removed += 1
        self._flushed_before = max_end
        self.written += removed
        try:
            self._rollover(now)
        except ARCHIVE_ERRORS as exc:
            self._error("rollover", exc)
        return removed

    def checkpoint(self, *, now: float | None = None) -> bool:
        now = time.time() if now is None else float(now)
        try:
            self._atomic_json(self.active_path, {
                "schema": SCHEMA,
                "captured_at": round(now, 3),
                "flushed_before": self._flushed_before,
                "candles": [self._checkpoint_serial(self._candles[key])
                            for key in sorted(self._candles)],
            })
            return True
        except (OSError, TypeError, ValueError) as exc:
            self._error("checkpoint", exc)
            return False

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
        os.makedirs(self.root, exist_ok=True)
        for name in sorted(os.listdir(self.root)):
            if not (name.startswith("candles-") and name.endswith(".jsonl")):
                continue
            file_day = name[len("candles-"):-len(".jsonl")]
            if file_day < day:
                try:
                    self._compress(os.path.join(self.root, name))
                except ARCHIVE_ERRORS as exc:
                    self._error(f"compress {name}", exc)
        cutoff = self._day_for(now - self.retention_days * 86400.0)
        for name in sorted(os.listdir(self.root)):
            if not (name.startswith("candles-")
                    and name.endswith(".jsonl.gz")):
                continue
            file_day = name[len("candles-"):-len(".jsonl.gz")]
            if file_day < cutoff:
                try:
                    os.remove(os.path.join(self.root, name))
                    self.log(f"price candles pruned {name} "
                             f"(>{self.retention_days} days)")
                except OSError as exc:
                    self._error(f"prune {name}", exc)
        self._day = day

    def close(self, *, now: float | None = None) -> None:
        now = time.time() if now is None else float(now)
        self.flush(now=now)
        if self._candles:
            self.checkpoint(now=now)
            return
        try:
            os.remove(self.active_path)
            self._fsync_dir(self.data_dir)
        except FileNotFoundError:
            pass
        except OSError as exc:
            self._error("remove empty checkpoint", exc)

    def stats(self) -> dict:
        return {
            "observations": self.observations,
            "written": self.written,
            "open_candles": len(self._candles),
            "errors": self.errors,
            "late_dropped": self.late_dropped,
            "invalid_dropped": self.invalid_dropped,
            "last_error": self.last_error,
            "retention_days": self.retention_days,
        }
