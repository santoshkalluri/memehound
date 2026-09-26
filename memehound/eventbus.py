"""Small in-process event bus for non-blocking data fan-out.

The bus is deliberately local and boring: producers publish once, subscribers
receive the same event on bounded background queues. Slow storage/archive work
can lag or drop its own queue without blocking trading or scan code.
"""
from __future__ import annotations

import gzip
import json
import os
import queue
import re
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .logdb import LogDB, retention_config

SECRET_QUERY_KEYS = {
    "api-key", "apikey", "api_key", "key", "token", "access_token",
    "auth", "authorization",
}
SECRET_PATH_RE = re.compile(r"/[A-Za-z0-9_-]{6,}(?=/|$)")
PUBLIC_PATH_HOSTS = {
    "api.dexscreener.com",
    "api.geckoterminal.com",
    "api.rugcheck.xyz",
    "lite-api.jup.ag",
    "api.jup.ag",                  # keyed tier: the key rides a header,
                                   # never the path/query on these hosts
    "api.mainnet-beta.solana.com",
    "mainnet.helius-rpc.com",
    "public-api.birdeye.so",
}


def _get(obj, name: str, default=None):
    try:
        return getattr(obj, name)
    except AttributeError:
        return default


def sanitize_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in SECRET_QUERY_KEYS:
            value = "REDACTED"
        query.append((key, value))
    path = (parts.path if parts.netloc in PUBLIC_PATH_HOSTS
            else SECRET_PATH_RE.sub("/REDACTED", parts.path))
    return urlunsplit((parts.scheme, parts.netloc, path,
                       urlencode(query), parts.fragment))


class _Subscriber:
    def __init__(self, name: str, handler: Callable[[list[dict]], None],
                 max_queue: int, batch_size: int, flush_interval_s: float):
        self.name = name
        self.handler = handler
        self.max_queue = max(1, int(max_queue))
        self.queue: queue.Queue = queue.Queue(maxsize=self.max_queue)
        self.batch_size = max(1, int(batch_size))
        self.flush_interval_s = max(0.01, float(flush_interval_s))
        self.dropped = 0
        self.errors = 0
        self.last_error = ""
        self._stop = object()
        self._thread = threading.Thread(target=self._run,
                                        name=f"memehound-{name}-subscriber",
                                        daemon=True)
        self._thread.start()

    def publish(self, envelope: dict) -> None:
        try:
            self.queue.put_nowait(envelope)
        except queue.Full:
            self.dropped += 1

    def _run(self) -> None:
        while True:
            first = self.queue.get()
            if first is self._stop:
                self.queue.task_done()
                break
            batch = [first]
            deadline = time.monotonic() + self.flush_interval_s
            while len(batch) < self.batch_size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    item = self.queue.get(timeout=remaining)
                except queue.Empty:
                    break
                if item is self._stop:
                    self.queue.task_done()
                    self.queue.put(self._stop)
                    break
                batch.append(item)
            try:
                self.handler(batch)
            except Exception as e:
                self.errors += 1
                self.last_error = str(e)
            finally:
                for _ in batch:
                    self.queue.task_done()

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.queue.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return self.queue.unfinished_tasks == 0

    def close(self, timeout: float = 0.25) -> None:
        self.flush(timeout=min(timeout, 0.1))
        try:
            self.queue.put_nowait(self._stop)
        except queue.Full:
            self.dropped += 1
        self._thread.join(timeout=timeout)
        close = getattr(self.handler, "close", None)
        if close is not None and not self._thread.is_alive():
            close()

    def stats(self) -> dict[str, Any]:
        return {
            "queued": self.queue.qsize(),
            "max_queue": self.max_queue,
            "dropped": self.dropped,
            "errors": self.errors,
            "last_error": self.last_error,
        }


class EventBus:
    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self._subs: dict[str, _Subscriber] = {}

    def subscribe(self, name: str, handler: Callable[[list[dict]], None],
                  max_queue: int = 5000, batch_size: int = 100,
                  flush_interval_s: float = 0.25) -> None:
        if name in self._subs:
            self._subs[name].close()
        self._subs[name] = _Subscriber(name, handler, max_queue, batch_size,
                                       flush_interval_s)

    def publish(self, row: Mapping[str, Any], raw: Any = None) -> None:
        if not self.enabled:
            return
        envelope = {"row": dict(row), "raw": raw}
        for sub in list(self._subs.values()):
            sub.publish(envelope)

    def flush(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        ok = True
        for sub in list(self._subs.values()):
            remaining = max(0.01, deadline - time.monotonic())
            ok = sub.flush(remaining) and ok
        return ok

    def unsubscribe(self, name: str) -> bool:
        """Drop one subscriber (closed, its queue drained). True when it
        existed. cold attack F3.1 (round 4): a passive App drops the
        SQLite writer so a viewer never INSERTs into the daemon's DB."""
        sub = self._subs.pop(name, None)
        if sub is None:
            return False
        sub.close()
        return True

    def close(self) -> None:
        for sub in list(self._subs.values()):
            sub.close()
        self._subs.clear()

    def stats(self) -> dict[str, dict[str, Any]]:
        return {name: sub.stats() for name, sub in self._subs.items()}

    def handlers(self) -> list:
        """The subscriber handlers, for owners that must reach the
        writers behind the bus (e.g. a passive process switching off DB
        retention on the SQLite writer it never sees directly)."""
        return [sub.handler for sub in self._subs.values()]


class SQLiteEventSubscriber:
    def __init__(self, path: str, retention=None):
        self.db = LogDB(path, retention=retention)

    def __call__(self, batch: list[dict]) -> None:
        self.db.write_events([event["row"] for event in batch])

    def close(self) -> None:
        self.db.close()


class RawArchiveSubscriber:
    def __init__(self, root: str, max_payload_bytes: int = 2_000_000,
                 keep_days: int = 0):
        self.root = root
        self.max_payload_bytes = int(max_payload_bytes)
        self.keep_days = int(keep_days or 0)     # 0 = keep forever
        self._pruned_at = 0.0

    def _prune(self) -> None:
        """Drop whole day-directories older than keep_days (day names are
        %Y-%m-%d, so string compare == date compare). Hourly throttle —
        this was 8.5GB of unbounded growth inside every nightly backup."""
        if not self.keep_days:
            return
        now = time.monotonic()
        if now - self._pruned_at < 3600.0:
            return
        self._pruned_at = now
        cutoff = time.strftime(
            "%Y-%m-%d", time.localtime(time.time() - self.keep_days * 86400))
        try:
            days = os.listdir(self.root)
        except OSError:
            return
        for day in days:
            if not (len(day) == 10 and day < cutoff):
                continue
            ddir = os.path.join(self.root, day)
            try:
                for name in os.listdir(ddir):
                    os.remove(os.path.join(ddir, name))
                os.rmdir(ddir)
            except OSError:
                pass

    def _path(self, ts: float) -> str:
        day = time.strftime("%Y-%m-%d", time.localtime(ts))
        hour = time.strftime("%H", time.localtime(ts))
        path = os.path.join(self.root, day, f"{hour}.jsonl.gz")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return path

    def _raw(self, raw: Any) -> Any:
        try:
            encoded = json.dumps(raw, separators=(",", ":"), sort_keys=True,
                                 default=str)
        except TypeError:
            encoded = json.dumps(str(raw))
        if len(encoded.encode("utf-8")) <= self.max_payload_bytes:
            return raw
        return {
            "truncated": True,
            "bytes": len(encoded.encode("utf-8")),
            "prefix": encoded[: self.max_payload_bytes],
        }

    def __call__(self, batch: list[dict]) -> None:
        self._prune()
        by_path: dict[str, list[dict]] = {}
        for event in batch:
            if event.get("raw") is None:
                continue
            row = dict(event["row"])
            ts = float(row.get("t") or time.time())
            row["raw"] = self._raw(event["raw"])
            by_path.setdefault(self._path(ts), []).append(row)
        for path, rows in by_path.items():
            with gzip.open(path, "at", encoding="utf-8") as f:
                for row in rows:
                    f.write(json.dumps(row, separators=(",", ":"),
                                       sort_keys=True, default=str) + "\n")



def build_event_bus(cfg) -> EventBus | None:
    ecfg = _get(cfg, "event_bus")
    if ecfg is not None and not bool(_get(ecfg, "enabled", True)):
        return None
    data_dir = _get(cfg, "data_dir", "data")
    bus = EventBus()
    queue_size = max(1, int(_get(ecfg, "subscriber_queue", 5000)))
    batch_size = int(_get(ecfg, "db_batch_size", 100))
    flush_s = float(_get(ecfg, "flush_interval_s", 0.25))
    acfg = _get(cfg, "audit")
    if acfg is None or bool(_get(acfg, "db_enabled", True)):
        db_name = _get(acfg, "db_file", "memehound.db") if acfg else "memehound.db"
        bus.subscribe(
            "sqlite",
            SQLiteEventSubscriber(
                os.path.join(data_dir, db_name),
                retention=retention_config(acfg, data_dir),
            ),
            max_queue=queue_size,
            batch_size=batch_size,
            flush_interval_s=flush_s,
        )
    if bool(_get(ecfg, "raw_archive_enabled", False)):
        raw_dir = _get(ecfg, "raw_archive_dir", "raw")
        if not os.path.isabs(raw_dir):
            raw_dir = os.path.join(data_dir, raw_dir)
        bus.subscribe(
            "raw-archive",
            RawArchiveSubscriber(
                raw_dir,
                max_payload_bytes=int(
                    _get(ecfg, "raw_archive_max_payload_bytes", 2_000_000)),
                keep_days=int(_get(ecfg, "raw_archive_keep_days", 14) or 0),
            ),
            max_queue=queue_size,
            batch_size=int(_get(ecfg, "raw_batch_size", 50)),
            flush_interval_s=flush_s,
        )
    return bus


_DEFAULT_BUS: EventBus | None = None


def set_default_bus(bus: EventBus | None) -> None:
    global _DEFAULT_BUS
    _DEFAULT_BUS = bus


def get_default_bus() -> EventBus | None:
    return _DEFAULT_BUS


# Category 3 part 1 (2026-09-25): one hook call per PHYSICAL api response
# published here, as (method, host), before the bus sees it — the grading
# governor charges the call it just saw sent, so its number and the events
# table's row count are the same number. Fires with or without a bus; a
# hook that raises loses that one call, never the publish.
API_CALL_HOOKS: list = []
# extra fields for the api row itself, each hook () -> dict: the grading
# governor labels a row sent inside a walk with walk_line / walk_key, so
# the events table can be compared with the governor's book row for row
API_ROW_HOOKS: list = []


def _fire_api_call(method: str, host: str) -> None:
    for hook in list(API_CALL_HOOKS):
        try:
            hook(method, host)
        except Exception:
            pass


def _api_row_fields() -> dict:
    out: dict = {}
    for hook in list(API_ROW_HOOKS):
        try:
            fields = hook()
        except Exception:
            continue
        if isinstance(fields, dict):
            out.update(fields)
    return out


def publish_api_response(method: str, url: str, status_code: int,
                         payload: Any) -> None:
    clean = sanitize_url(url)
    host = urlsplit(clean).netloc
    _fire_api_call(method, host)
    bus = get_default_bus()
    if bus is None:
        return
    try:
        encoded = json.dumps(payload, separators=(",", ":"), default=str)
        payload_bytes = len(encoded.encode("utf-8"))
    except TypeError:
        payload_bytes = 0
    size = len(payload) if isinstance(payload, (list, dict)) else 1
    bus.publish(
        {
            "t": round(time.time(), 1),
            "stage": "api",
            "action": "response",
            "decision": "ok",
            "reason": host,
            "provider": host,
            "method": method,
            "url": clean,
            "status_code": status_code,
            "payload_bytes": payload_bytes,
            "payload_items": size,
            **_api_row_fields(),
        },
        raw=payload,
    )


def publish_api_failure(method: str, url: str, status_code: int | None,
                        error: str, raw: Any = None) -> None:
    clean = sanitize_url(url)
    host = urlsplit(clean).netloc
    _fire_api_call(method, host)
    bus = get_default_bus()
    if bus is None:
        return
    bus.publish(
        {
            "t": round(time.time(), 1),
            "stage": "api",
            "action": "response",
            "decision": "error",
            "reason": host,
            "provider": host,
            "method": method,
            "url": clean,
            "status_code": status_code,
            "error": str(error)[:300],
            **_api_row_fields(),
        },
        raw=raw,
    )
