"""Read-only health snapshots for the live dashboard."""
from __future__ import annotations

import asyncio
import json
import math
import os
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from time import perf_counter

from . import sources as S
from .eventbus import sanitize_url
from .logdb import db_file_size
from .rpc import Rpc

STATUS_ORDER = {"OK": 0, "UNKNOWN": 1, "WARN": 2, "FAIL": 3}
DISCOVERY_HEALTH_FILE = "discovery-health.json"
DISCOVERY_HEALTH_MAX_BYTES = 128 * 1024
_DISCOVERY_HEALTH_MAX_SOURCES = 64
_DISCOVERY_HEALTH_FUTURE_TOLERANCE_S = 5.0
_DISCOVERY_HEALTH_MAX_COUNT = (1 << 63) - 1


@dataclass(frozen=True)
class DiagnosticRow:
    group: str
    name: str
    status: str
    detail: str
    latency_ms: float | None = None


@dataclass(frozen=True)
class DiagnosticSnapshot:
    generated_at: float
    rows: list[DiagnosticRow]
    active_at: float = 0.0

    @property
    def worst_status(self) -> str:
        if not self.rows:
            return "UNKNOWN"
        return max(self.rows, key=lambda r: STATUS_ORDER.get(r.status, 1)).status


def redact_url(url: str) -> str:
    return sanitize_url(url or "")


def _section(obj, name: str):
    try:
        return getattr(obj, name)
    except AttributeError:
        return None


_json_count_cache: dict[str, tuple] = {}   # path -> ((mtime, size), result)


def _read_json_count(path: str) -> tuple[str, str]:
    import json

    try:
        stt = os.stat(path)
    except OSError:
        return "UNKNOWN", "missing"
    key = (stt.st_mtime, stt.st_size)
    hit = _json_count_cache.get(path)
    if hit and hit[0] == key:               # graded.json is 4.5k wallets —
        return hit[1]                       # parse on change, not per frame
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        return "FAIL", f"unreadable: {type(e).__name__}"
    if isinstance(data, (dict, list)):
        result = ("OK", str(len(data)))
    else:
        result = ("WARN", type(data).__name__)
    _json_count_cache[path] = (key, result)
    return result


# data-dir size is display-only garnish, but walking it was the single
# hottest call in the dashboard: measured 2026-07-11 at ~2.2 s per walk with
# 557k files (memehound-db-archive/ alone holds 555k) — and passive_snapshot
# ran it on EVERY top tick, stretching the 1 s render loop to ~3.7 s.  A 60 s
# TTL cache keeps the row honest (sizes drift slowly) at ~0 ms per tick.
_DIR_SIZE_TTL_S = 60.0
_dir_size_cache: dict[str, tuple[float, int]] = {}


def _dir_size(path: str, *, now: float | None = None) -> int:
    now = time.time() if now is None else now
    hit = _dir_size_cache.get(path)
    if hit is not None and now - hit[0] < _DIR_SIZE_TTL_S:
        return hit[1]
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    _dir_size_cache[path] = (now, total)
    return total


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n:.0f} B"
        n /= 1024
    return f"{n:.1f} TB"


def _disk_row(data_dir: str) -> DiagnosticRow:
    path = data_dir if os.path.exists(data_dir) else os.path.dirname(data_dir)
    try:
        st = os.statvfs(path or ".")
    except OSError as e:
        return DiagnosticRow("data", "disk", "UNKNOWN",
                             f"stat failed: {type(e).__name__}")
    free = st.f_bavail * st.f_frsize
    total = st.f_blocks * st.f_frsize
    used_pct = 0.0 if total <= 0 else 100 * (1 - free / total)
    status = "FAIL" if free < 1 * 1024 ** 3 else "WARN" if used_pct > 90 else "OK"
    return DiagnosticRow("data", "disk", status,
                         f"{_fmt_bytes(free)} free ({used_pct:.0f}% used)")


def _memory_row() -> DiagnosticRow:
    vals: dict[str, int] = {}
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                key, rest = line.split(":", 1)
                vals[key] = int(rest.split()[0]) * 1024
    except (OSError, ValueError):
        return DiagnosticRow("host", "memory", "UNKNOWN", "no /proc/meminfo")
    avail = vals.get("MemAvailable", 0)
    total = vals.get("MemTotal", 0)
    swap_total = vals.get("SwapTotal", 0)
    swap_free = vals.get("SwapFree", 0)
    swap_used = max(0, swap_total - swap_free)
    swap_pct = 0 if swap_total <= 0 else 100 * swap_used / swap_total
    status = "WARN" if swap_total and swap_pct > 90 else "OK"
    return DiagnosticRow(
        "host", "memory", status,
        f"mem {_fmt_bytes(avail)} available"
        + (f", swap {swap_pct:.0f}% used" if swap_total else ", no swap"),
    )


def _due_age(now: float, due_at: float) -> str:
    if due_at <= now:
        return f"due {max(0.0, now - due_at):.0f}s ago"
    return f"due in {due_at - now:.0f}s"


def _snapshot_wall_time(
        wall_now: float, monotonic_now: float,
        timestamp: float) -> float | None:
    if timestamp <= 0:
        return None
    return wall_now - max(0.0, monotonic_now - timestamp)


def _http_health_block(http=None) -> dict:
    """JSON-safe copy of Http.health() (memehound.http.HTTP by default):
    finite numbers and host names only, bounded, and an empty dict — not a
    guess — when the layer cannot report."""
    if http is None:
        from .http import HTTP as http
    try:
        raw = http.health()
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in ("started_at", "rebuilds", "last_rebuild_at",
                "last_success_at", "inflight", "phantoms"):
        value = raw.get(key)
        if value is None:
            out[key] = None
        elif (type(value) in (int, float) and math.isfinite(float(value))):
            out[key] = value
    out["last_rebuild_reason"] = str(raw.get("last_rebuild_reason")
                                     or "")[:120]
    hosts = raw.get("hosts")
    out["hosts"] = {
        str(name)[:128]: float(stamp)
        for name, stamp in (hosts.items() if isinstance(hosts, dict)
                            else ())
        if type(stamp) in (int, float) and math.isfinite(float(stamp))
    } if hosts else {}
    if len(out["hosts"]) > _DISCOVERY_HEALTH_MAX_SOURCES:
        newest = sorted(out["hosts"].items(), key=lambda kv: -kv[1])
        out["hosts"] = dict(newest[:_DISCOVERY_HEALTH_MAX_SOURCES])
    return out


def write_discovery_health_snapshot(
        cfg, scanner, *, now: float | None = None,
        monotonic_now: float | None = None,
        wallet_ws: dict | None = None) -> None:
    """Publish a bounded, secret-free daemon view for passive readers.

    wallet_ws (2026-09-09, 1E): the wallet feed's liveness block
    (WsFeed.liveness(): connected, notifications, generation, bytes_in,
    last_message_age_s) so pulsecheck can see an open-but-silent socket.
    Absent when the app has no wallet feed — never invented."""
    discovery_cfg = getattr(cfg, "discovery", None)
    if getattr(discovery_cfg, "inbox_enabled", False) is not True:
        return
    work = getattr(scanner, "discovery_work", None)
    if work is None:
        return
    wall_now = time.time() if now is None else float(now)
    if monotonic_now is None:
        clock = getattr(scanner, "_discovery_now", time.monotonic)
        monotonic_now = float(clock())
    else:
        monotonic_now = float(monotonic_now)
    schedule = getattr(scanner, "_source_schedule", None)
    health = work.health(now=wall_now)
    sources = {}
    if schedule is not None:
        for name, source in list(schedule.clocks.items())[
                :_DISCOVERY_HEALTH_MAX_SOURCES]:
            sources[name] = {
                "next_due_at": (wall_now if source.last_attempt <= 0 else
                                wall_now + source.next_due - monotonic_now),
                "last_attempt_at": _snapshot_wall_time(
                    wall_now, monotonic_now, source.last_attempt),
                "last_success_at": _snapshot_wall_time(
                    wall_now, monotonic_now, source.last_success),
                "last_failure_at": _snapshot_wall_time(
                    wall_now, monotonic_now, source.last_failure),
                "failures": source.failures,
            }
    persistence_error = (
        "persistence failed" if health["persistence_error"] else "")
    load_error = "load failed" if health.get("load_error") else ""
    inbox = {
        "max_items": work.max_items,
        "pending": health["pending"],
        "due": health["due"],
        "evaluation_pending": health["evaluation_pending"],
        "retrying": health["retrying"],
        "parked": health.get("parked", 0),
        "oldest_age_s": health["oldest_age_s"],
        "acked_total": health["acked_total"],
        "expired_total": health["expired_total"],
        "capacity_refused_total": health["capacity_refused_total"],
        "accepted_total": health.get("accepted_total", 0),
        "resolved_total": health.get("resolved_total", 0),
        "refused_total": health.get("refused_total", 0),
        "lost_total": health.get("lost_total", 0),
        "shed_total": health.get("shed_total", 0),
        "load_error_total": health.get("load_error_total", 0),
        "policy_pending": health.get("policy_pending", health["pending"]),
        "saturated": health.get("saturated", False),
        "optional_saturated": health.get("optional_saturated", False),
        "persistence_dirty": health["persistence_dirty"],
        "persistence_error": persistence_error,
        "load_error": load_error,
        # K3 (2026-09-10): a corrupt file the store quarantined at load
        "quarantined": str(health.get("quarantined") or "")[:128],
        "quarantined_at": float(health.get("quarantined_at") or 0.0),
        "salvaged_rows": int(health.get("salvaged_rows") or 0),
        # P8 (2026-09-10): rows set aside at load (validation), said once
        "rows_rejected_at_load": int(
            health.get("rows_rejected_at_load") or 0),
        "rejected_at": float(health.get("rejected_at") or 0.0),
        "rejected_rows_file": str(
            health.get("rejected_rows_file") or "")[:128],
    }
    # Pure relay of the in-process second-resolver counters
    # (DiscoveryWorkStore.health()["second_resolver"]): copied verbatim,
    # absent when the store did not ship it. No type whitelist — the block
    # never comes from a parsed file, only from our own counters.
    if "second_resolver" in health:
        inbox["second_resolver"] = health["second_resolver"]
    doc = {
        "version": 1,
        "generated_at": wall_now,
        "sources": sources,
        "inbox": inbox,
        # 2026-09-21 (audit record A): the shared HTTP layer's own view —
        # per-host time of the last response, pool rebuild count, requests
        # still running after their caller gave up. pulsecheck's HARD
        # trading-dead probe judges "loop alive, market unreachable" from
        # this block. Numbers only; never invented when the layer has none.
        "http": _http_health_block(),
    }
    if isinstance(wallet_ws, dict):
        doc["wallet_ws"] = {
            k: v for k, v in wallet_ws.items()
            if k in ("connected", "notifications", "generation", "bytes_in",
                     "last_message_age_s", "last_push_age_s",
                     "last_frame_age_s")
            and (v is None or isinstance(v, (bool, int, float)))}
    payload = (json.dumps(
        doc, separators=(",", ":"), sort_keys=True, allow_nan=False) + "\n").encode(
        "utf-8")
    if len(payload) > DISCOVERY_HEALTH_MAX_BYTES:
        raise ValueError("discovery health snapshot exceeds size limit")

    path = os.path.join(cfg.data_dir, DISCOVERY_HEALTH_FILE)
    directory_path = os.path.dirname(path) or "."
    os.makedirs(directory_path, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{DISCOVERY_HEALTH_FILE}.", suffix=".tmp",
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


def _snapshot_number(value: object, *, nullable: bool = False) -> bool:
    if nullable and value is None:
        return True
    return (type(value) in (int, float)
            and math.isfinite(float(value)) and float(value) >= 0.0)


def _valid_discovery_snapshot(payload: object, *, now: float) -> bool:
    if type(payload) is not dict or payload.get("version") != 1:
        return False
    if not _snapshot_number(payload.get("generated_at")):
        return False
    generated_at = float(payload["generated_at"])
    if generated_at > now + _DISCOVERY_HEALTH_FUTURE_TOLERANCE_S:
        return False
    sources = payload.get("sources")
    inbox = payload.get("inbox")
    if (type(sources) is not dict
            or len(sources) > _DISCOVERY_HEALTH_MAX_SOURCES
            or type(inbox) is not dict):
        return False
    for name, source in sources.items():
        if (type(name) is not str or not name or len(name) > 128
                or type(source) is not dict
                or not _snapshot_number(source.get("next_due_at"))
                or not _snapshot_number(
                    source.get("last_attempt_at"), nullable=True)
                or not _snapshot_number(
                    source.get("last_success_at"), nullable=True)
                or not _snapshot_number(
                    source.get("last_failure_at"), nullable=True)
                or type(source.get("failures")) is not int
                or not 0 <= source["failures"]
                <= _DISCOVERY_HEALTH_MAX_COUNT):
            return False
        attempt = source["last_attempt_at"]
        success = source["last_success_at"]
        failure = source["last_failure_at"]
        # A healthy source's next due time is normally in the future.
        # Only completed clock observations must not lead the daemon.
        timestamps = (attempt, success, failure)
        if any(timestamp is not None and float(timestamp) > (
                generated_at + _DISCOVERY_HEALTH_FUTURE_TOLERANCE_S)
                for timestamp in timestamps):
            return False
        if ((success is not None or failure is not None)
                and attempt is None):
            return False
        if (attempt is not None
                and float(source["next_due_at"])
                + _DISCOVERY_HEALTH_FUTURE_TOLERANCE_S < float(attempt)):
            return False
    for name in ("max_items", "pending", "due", "evaluation_pending",
                 "retrying", "parked", "acked_total", "expired_total",
                 "capacity_refused_total", "accepted_total",
                 "resolved_total", "refused_total", "lost_total",
                 "shed_total", "load_error_total", "policy_pending"):
        if (type(inbox.get(name)) is not int
                or not 0 <= inbox[name] <= _DISCOVERY_HEALTH_MAX_COUNT):
            return False
    pending = inbox["pending"]
    return (inbox["max_items"] > 0
            and pending <= inbox["max_items"]
            and inbox["due"] <= pending
            and inbox["evaluation_pending"] <= pending
            and inbox["retrying"] <= pending
            and inbox["parked"] <= pending
            and inbox["policy_pending"] <= pending
            and _snapshot_number(inbox.get("oldest_age_s"))
            and (pending > 0 or float(inbox["oldest_age_s"]) == 0.0)
            and float(inbox["oldest_age_s"])
            <= generated_at + _DISCOVERY_HEALTH_FUTURE_TOLERANCE_S
            and type(inbox.get("persistence_dirty")) is bool
            and type(inbox.get("saturated")) is bool
            and type(inbox.get("optional_saturated")) is bool
            and type(inbox.get("persistence_error")) is str
            and len(inbox["persistence_error"]) <= 512
            and type(inbox.get("load_error")) is str
            and len(inbox["load_error"]) <= 512)


def _read_discovery_health_snapshot(
        cfg, *, now: float) -> tuple[str, dict | None]:
    path = os.path.join(cfg.data_dir, DISCOVERY_HEALTH_FILE)
    try:
        with open(path, "rb") as file:
            raw = file.read(DISCOVERY_HEALTH_MAX_BYTES + 1)
    except FileNotFoundError:
        return "missing", None
    except OSError:
        return "unreadable", None
    if len(raw) > DISCOVERY_HEALTH_MAX_BYTES:
        return "oversized", None
    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "corrupt", None
    if not _valid_discovery_snapshot(payload, now=now):
        return "corrupt", None
    return "ok", payload


def _snapshot_age(now: float, timestamp: object) -> str:
    if timestamp is None:
        return "never"
    return f"{max(0.0, now - float(timestamp)):.0f}s ago"


def discovery_health_rows(cfg, *,
                          now: float | None = None) -> list[DiagnosticRow]:
    """Read only health last authored by the running discovery daemon."""
    discovery_cfg = getattr(cfg, "discovery", None)
    if getattr(discovery_cfg, "inbox_enabled", False) is not True:
        return []
    wall_now = time.time() if now is None else float(now)
    state, payload = _read_discovery_health_snapshot(cfg, now=wall_now)
    if payload is None:
        status = "UNKNOWN" if state == "missing" else "FAIL"
        return [DiagnosticRow(
            "discovery", "discovery snapshot", status,
            f"snapshot {state}")]

    generated_at = float(payload["generated_at"])
    age = max(0.0, wall_now - generated_at)
    stale_after = 3 * float(getattr(cfg, "scan_interval_s", 45)) + 60
    stale = age > stale_after
    rows = [DiagnosticRow(
        "discovery", "discovery snapshot", "WARN" if stale else "OK",
        f"stale {age:.0f}s" if stale else f"age {age:.0f}s")]
    for name, source in payload["sources"].items():
        failures = source["failures"]
        status = ("WARN" if failures else "OK"
                  if source["last_success_at"] is not None else "UNKNOWN")
        if stale:
            status = "WARN"
        due = ("due now" if source["last_attempt_at"] is None else
               _due_age(wall_now, float(source["next_due_at"])))
        rows.append(DiagnosticRow(
            "discovery", f"discovery {name}", status,
            f"{due}; attempt "
            f"{_snapshot_age(wall_now, source['last_attempt_at'])}; "
            f"success {_snapshot_age(wall_now, source['last_success_at'])}; "
            f"failure {_snapshot_age(wall_now, source['last_failure_at'])} "
            f"({failures})",
        ))

    inbox = payload["inbox"]
    refused = inbox["capacity_refused_total"]
    dirty = inbox["persistence_dirty"]
    persistence_failed = bool(
        dirty or inbox["persistence_error"] or inbox["load_error"])
    saturated = inbox["saturated"] or inbox["optional_saturated"]
    status = "FAIL" if persistence_failed else "WARN" if saturated else "OK"
    if stale and status != "FAIL":
        status = "WARN"
    detail = (
        f"pending {inbox['pending']}/{inbox['max_items']}, "
        f"due {inbox['due']}, parked {inbox['parked']}, "
        f"retrying {inbox['retrying']}, oldest {inbox['oldest_age_s']:.0f}s; "
        f"acked {inbox['acked_total']}, expired {inbox['expired_total']}, "
        f"shed {inbox['shed_total']}, capacity-refused {refused}; "
        f"accepted {inbox['accepted_total']}, "
        f"resolved {inbox['resolved_total']}, "
        f"refused {inbox['refused_total']}, lost {inbox['lost_total']}, "
        f"load-errors {inbox['load_error_total']}"
    )
    if persistence_failed:
        detail += (f"; persistence {inbox['persistence_error'] or 'dirty'}"
                   + (f"; load {inbox['load_error']}"
                      if inbox["load_error"] else ""))
    rows.append(DiagnosticRow(
        "discovery", "discovery inbox", status, detail))
    return rows


def _event_bus_rows(app) -> list[DiagnosticRow]:
    bus = getattr(app, "bus", None)
    if bus is None:
        audit = getattr(app, "audit", None)
        bus = getattr(audit, "bus", None)
    if bus is None:
        return [DiagnosticRow("runtime", "event bus", "UNKNOWN", "not attached")]
    try:
        stats = bus.stats()
    except Exception as e:
        return [DiagnosticRow("runtime", "event bus", "FAIL",
                              f"stats failed: {type(e).__name__}")]
    if not stats:
        return [DiagnosticRow("runtime", "event bus", "UNKNOWN", "no subscribers")]
    parts = []
    status = "OK"
    for name, row in sorted(stats.items()):
        dropped = int(row.get("dropped") or 0)
        errors = int(row.get("errors") or 0)
        queued = int(row.get("queued") or 0)
        if dropped or errors:
            status = "FAIL"
        parts.append(f"{name} q{queued} d{dropped} e{errors}")
    return [DiagnosticRow("runtime", "event bus", status, " | ".join(parts))]


_COUNT_TTL_S = 60.0
_count_cache: dict[str, tuple[float, int]] = {}   # path -> (t, rows)


def _cached_event_count(path: str, ttl_s: float = _COUNT_TTL_S) -> int:
    """count(*) walks a ~140MB index on the live DB — fine once a minute,
    ruinous once a frame (the top viewer read 1.27TB in 2.5h doing it)."""
    now = time.time()
    hit = _count_cache.get(path)
    if hit and now - hit[0] < ttl_s:
        return hit[1]
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                         timeout=1.0) as con:
        rows = int(con.execute("select count(*) from events").fetchone()[0])
    _count_cache[path] = (now, rows)
    return rows


def _logdb_row(cfg) -> DiagnosticRow:
    acfg = _section(cfg, "audit")
    if acfg is not None and not getattr(acfg, "db_enabled", True):
        return DiagnosticRow("data", "sqlite", "UNKNOWN", "disabled")
    name = (getattr(acfg, "db_file", "memehound.db")
            if acfg is not None else "memehound.db")
    path = os.path.join(cfg.data_dir, name)
    if not os.path.exists(path):
        return DiagnosticRow("data", "sqlite", "UNKNOWN", "missing")
    try:
        rows = _cached_event_count(path)
        size = db_file_size(path)
    except (OSError, sqlite3.Error) as e:
        return DiagnosticRow("data", "sqlite", "FAIL",
                             f"read failed: {type(e).__name__}")
    return DiagnosticRow("data", "sqlite", "OK",
                         f"{rows:,} events, {_fmt_bytes(size)}")


_GAP_LEDGER_CACHE: dict[str, tuple] = {}   # path -> ((mtime, size), payload)


def _feed_gap_payload(path: str):
    import json

    try:
        stt = os.stat(path)
    except OSError:
        return None
    key = (stt.st_mtime, stt.st_size)
    hit = _GAP_LEDGER_CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    _GAP_LEDGER_CACHE[path] = (key, payload)
    return payload


def _feed_gap_rows(cfg, app, now: float) -> list[DiagnosticRow]:
    """Gap truth for the dashboard (category 1D task 7). The durable ledger
    file is the source — no file, no claims — and ``connected=True`` can
    never hide ``recovery-pending``: anything open or pending WARNs. The
    live process adds per-shard coverage and cursor-store age."""
    rows: list[DiagnosticRow] = []
    payload = _feed_gap_payload(os.path.join(cfg.data_dir, "feed-gaps.json"))
    if payload is not None:
        counts = {"open": 0, "recovery-pending": 0, "recovered": 0,
                  "partial": 0, "irrecoverable": 0}
        oldest = None
        for row in payload.get("gaps") or []:
            if not isinstance(row, dict):
                continue
            state = str(row.get("state") or "")
            if state in counts:
                counts[state] += 1
            if state in ("open", "recovery-pending"):
                try:
                    age = max(0.0, now - float(row.get("started_at")))
                except (TypeError, ValueError):
                    continue
                oldest = age if oldest is None else max(oldest, age)
        try:
            total_irrecoverable = int(payload.get("irrecoverable_total") or 0)
        except (TypeError, ValueError):
            total_irrecoverable = 0
        pending = counts["recovery-pending"]
        status = "WARN" if (counts["open"] or pending) else "OK"
        oldest_text = f", oldest {oldest:.0f}s" if oldest is not None else ""
        rows.append(DiagnosticRow(
            "providers", "feed gaps", status,
            f"open {counts['open']} · pending {pending}{oldest_text} · "
            f"recovered {counts['recovered']} · partial {counts['partial']}"
            f" · irrecoverable {counts['irrecoverable']}"
            f" (total {total_irrecoverable})"))

    parts: list[str] = []
    status = "OK"
    shard_health = getattr(getattr(app, "tapefeed", None), "health", None)
    if callable(shard_health):
        try:
            shard_rows = shard_health()
        except Exception:
            shard_rows = []
        for row in shard_rows:
            mark = "✓" if row.get("connected") else "✗"
            fragment = f"{row.get('shard')} {mark}"
            if row.get("uncovered"):
                fragment += f" ({row['uncovered']} uncovered)"
            if not row.get("connected"):
                status = "WARN"
            parts.append(fragment)
    store = getattr(getattr(app, "tracker", None), "cursor_store", None)
    if store is not None:
        try:
            stats = store.stats(now)
        except TypeError:
            stats = store.stats()
        oldest_age = stats.get("oldest_age_s")
        age_text = "—" if oldest_age is None else f"{oldest_age:.0f}s"
        parts.append(f"cursors {stats.get('rows', 0)} (oldest {age_text}, "
                     f"failed {stats.get('failed_flushes', 0)})")
    if parts:
        rows.append(DiagnosticRow("providers", "feed shards", status,
                                  " · ".join(parts)))
    return rows


def _fairness_row(cfg, now: float) -> DiagnosticRow | None:
    """Discovery-fairness truth (category 1E) from the scanner's snapshot
    file. WARN whenever a nonempty lane's oldest wait exceeds its
    calculated service bound; shadow projections are labelled as such. No
    file, no claims — this row never invents health."""
    payload = _feed_gap_payload(
        os.path.join(cfg.data_dir, "discovery-fairness.json"))
    if not isinstance(payload, dict):
        return None
    lanes = payload.get("lanes")
    if not isinstance(lanes, dict):
        return None
    mode = "enforced" if payload.get("enforced") else "shadow"
    queued = deferred = refused = shed = 0
    starving: list[str] = []
    slowest = None
    for name, row in lanes.items():
        if not isinstance(row, dict):
            continue
        try:
            queued += int(row.get("queued") or 0)
            deferred += int(row.get("deferred") or 0)
            refused += int(row.get("refused") or 0)
            shed += int(row.get("shed") or 0)
            wait = row.get("oldest_wait_s")
            bound = row.get("service_bound_s")
            if row.get("queued") and wait is not None:
                if slowest is None or float(wait) > slowest[1]:
                    slowest = (str(name), float(wait),
                               float(bound) if bound else None)
                if bound and float(wait) > float(bound):
                    starving.append(str(name))
        except (TypeError, ValueError):
            continue
    detail = (f"{mode} · queued {queued} · deferred {deferred} · "
              f"refused {refused} · shed {shed}")
    if slowest is not None:
        bound_text = (f"/{slowest[2]:.0f}s bound"
                      if slowest[2] is not None else "")
        detail += (f" · slowest {slowest[0]} {slowest[1]:.0f}s"
                   f"{bound_text}")
    status = "WARN" if starving else "OK"
    return DiagnosticRow("runtime", "discovery fairness", status, detail)


def passive_snapshot(cfg, app, radar_meta: dict | None, *,
                     now: float | None = None,
                     active_rows: list[DiagnosticRow] | None = None,
                     active_at: float = 0.0) -> DiagnosticSnapshot:
    now = time.time() if now is None else now
    rows: list[DiagnosticRow] = []
    meta = radar_meta or {}
    scan_t = float(meta.get("t") or 0.0)
    if scan_t <= 0:
        rows.append(DiagnosticRow("runtime", "radar", "FAIL", "no radar"))
    else:
        age = max(0.0, now - scan_t)
        stale_after = 3 * float(getattr(cfg, "scan_interval_s", 45)) + 60
        status = "WARN" if age > stale_after else "OK"
        rows.append(DiagnosticRow(
            "runtime", "radar", status,
            f"scan #{meta.get('scans', 0)}, age {age:.0f}s, "
            f"{float(meta.get('scan_s') or 0):.1f}s scan",
        ))

    tracker = getattr(getattr(app, "tracker", None), "wallets", {}) or {}
    rows.append(DiagnosticRow(
        "runtime", "tracker", "OK" if tracker else "WARN",
        f"subscribed {len(tracker)}",
    ))

    # maintenance truth + hang-hunt breadcrumb (2026-08-30): the CURRENT
    # phase is visible live between lifecycle rows — a worker dying at
    # the hard timeout names what it was doing. No worker, no row.
    worker = getattr(app, "_maintenance_worker", None)
    if worker is not None:
        phase = getattr(app, "_maintenance_phase", None)
        try:
            snap = phase.snapshot() if phase is not None else {}
        except Exception:
            snap = {}
        completed = int(getattr(worker, "completed", 0) or 0)
        timeouts = int(getattr(worker, "timeouts", 0) or 0)
        detail = (f"done {completed} · timeouts {timeouts} · phase "
                  f"{snap.get('phase') or '?'} "
                  f"{snap.get('phase_age_s') or 0:.0f}s")
        if snap.get("last_label"):
            detail += f" · at {snap['last_label']}"
        rows.append(DiagnosticRow(
            "runtime", "maintenance",
            "WARN" if (timeouts and not completed) else "OK", detail))

    data_dir = cfg.data_dir
    tracked_s, tracked = _read_json_count(os.path.join(data_dir, "tracked.json"))
    sensors_s, sensors = _read_json_count(os.path.join(data_dir, "sensors.json"))
    graded_s, graded = _read_json_count(os.path.join(data_dir, "graded.json"))
    file_status = max((tracked_s, sensors_s, graded_s),
                      key=lambda s: STATUS_ORDER.get(s, 1))
    rows.append(DiagnosticRow(
        "data", "wallet files", file_status,
        f"copy {tracked}, sensors {sensors}, graded {graded}",
    ))
    if os.path.isdir(data_dir):
        rows.append(DiagnosticRow("data", "data dir", "OK",
                                  _fmt_bytes(_dir_size(data_dir))))
    else:
        rows.append(DiagnosticRow("data", "data dir", "WARN", "missing"))
    rows.append(_logdb_row(cfg))
    rows.extend(discovery_health_rows(cfg, now=now))
    rows.extend(_event_bus_rows(app))
    rows.append(_disk_row(data_dir))
    rows.append(_memory_row())

    gcfg = _section(cfg, "grade")
    rows.append(DiagnosticRow(
        "config", "grade rpc",
        "OK" if getattr(gcfg, "rpc_url", "") else "UNKNOWN",
        redact_url(getattr(gcfg, "rpc_url", "")) if getattr(gcfg, "rpc_url", "")
        else "not configured",
    ))

    # sensor overflow ladder: per-rung day spend, benched rungs called out
    ladder = getattr(getattr(app, "tracker", None), "ladder", None)
    if ladder is not None and getattr(ladder, "enabled", False):
        import json as _j
        parts, spent_all, cap_all = [], 0, 0
        for rung in ladder.rungs:
            spent = rung.count
            try:
                with open(rung.spent_path, encoding="utf-8") as fh:
                    row = _j.load(fh)
                if int(row.get("day", -1)) == time.gmtime().tm_yday:
                    spent = max(spent, int(row.get("calls", 0) or 0))
            except (OSError, ValueError, KeyError):
                pass
            benched = time.time() < rung._down_until
            spent_all += spent
            cap_all += rung.per_day
            parts.append(f"{rung.name} {spent:,}/{rung.per_day:,}"
                         + (" BENCHED" if benched else ""))
        rows.append(DiagnosticRow(
            "providers", "sensor ladder",
            "WARN" if (cap_all and spent_all >= cap_all) else "OK",
            " · ".join(parts)))

    # discovery feed truth (category 1C): the in-process source ledger's
    # attempt/success/invalid split, one fragment per feed. Absent until the
    # first attempt — this snapshot never invents health.
    ledger_rows = S.SOURCE_LEDGER.rows(now)
    if ledger_rows:
        parts = []
        status = "OK"
        for row in ledger_rows:
            outcome = row["last_outcome"] or "?"
            fragment = f"{row['source']} {outcome}"
            failures = row["consecutive_failures"]
            if failures > 1:
                fragment += f" x{failures}"
            parts.append(fragment)
            if outcome in ("invalid", "transient") and failures >= 2:
                status = "WARN"
        rows.append(DiagnosticRow("providers", "discovery feeds", status,
                                  " · ".join(parts)))

    # live-feed gap truth (category 1D): the durable ledger + shard health
    rows.extend(_feed_gap_rows(cfg, app, now))

    # discovery-fairness truth (category 1E): lane backlog/service from
    # the scanner's snapshot file, shadow projections included
    fairness_row = _fairness_row(cfg, now)
    if fairness_row is not None:
        rows.append(fairness_row)

    if active_rows:
        rows.extend(active_rows)
    else:
        rows.append(DiagnosticRow("providers", "active probes", "UNKNOWN",
                                  "not refreshed yet"))
    return DiagnosticSnapshot(generated_at=now, rows=rows, active_at=active_at)


async def _timed_row(group: str, name: str, timeout_s: float, coro,
                     ok_detail) -> DiagnosticRow:
    start = perf_counter()
    try:
        value = await asyncio.wait_for(coro, timeout=timeout_s)
    except asyncio.TimeoutError:
        return DiagnosticRow(group, name, "FAIL", "timeout",
                             (perf_counter() - start) * 1000)
    except Exception as e:
        return DiagnosticRow(group, name, "FAIL", type(e).__name__,
                             (perf_counter() - start) * 1000)
    latency = (perf_counter() - start) * 1000
    return ok_detail(value, latency)


class DiagnosticProbeCache:
    def __init__(self, ttl_s: float = 90.0, timeout_s: float = 3.0):
        self.ttl_s = max(1.0, float(ttl_s))
        self.timeout_s = max(0.05, float(timeout_s))
        self.at = 0.0
        self.rows: list[DiagnosticRow] = []

    def needs_refresh(self, now: float | None = None, force: bool = False) -> bool:
        now = time.time() if now is None else now
        return force or not self.rows or now - self.at >= self.ttl_s

    async def refresh(self, cfg, app, *, force: bool = False,
                      now: float | None = None) -> list[DiagnosticRow]:
        now = time.time() if now is None else now
        if not self.needs_refresh(now, force=force):
            return self.rows
        rows: list[DiagnosticRow] = []
        rpc = getattr(app, "rpc", None)
        if rpc is not None:
            rows.append(await _probe_rpc("main rpc", rpc, self.timeout_s))
        else:
            rows.append(DiagnosticRow("providers", "main rpc", "UNKNOWN",
                                      "not attached"))
        gcfg = _section(cfg, "grade")
        grade_url = getattr(gcfg, "rpc_url", "") if gcfg is not None else ""
        if grade_url:
            rows.append(await _probe_rpc("grade rpc", Rpc(grade_url, None),
                                         self.timeout_s))
        else:
            rows.append(DiagnosticRow("providers", "grade rpc", "UNKNOWN",
                                      "not configured"))
        rows.append(await _probe_sol_price(self.timeout_s))
        rows.append(await _probe_gmgn(cfg, self.timeout_s, now))
        self.rows = rows
        self.at = now
        return self.rows


async def _probe_rpc(name: str, rpc, timeout_s: float) -> DiagnosticRow:
    def done(slot, latency):
        if slot is None:
            return DiagnosticRow("providers", name, "FAIL", "no slot", latency)
        return DiagnosticRow("providers", name, "OK", f"slot {slot}", latency)

    return await _timed_row("providers", name, timeout_s,
                            rpc.call("getSlot", []), done)


async def _probe_sol_price(timeout_s: float) -> DiagnosticRow:
    def done(price, latency):
        if price:
            return DiagnosticRow("providers", "jupiter sol", "OK",
                                 f"${float(price):,.2f}", latency)
        return DiagnosticRow("providers", "jupiter sol", "WARN",
                             "no price", latency)

    return await _timed_row("providers", "jupiter sol", timeout_s,
                            S.sol_price(), done)


async def _probe_gmgn(cfg, timeout_s: float, now: float) -> DiagnosticRow:
    gcfg = _section(cfg, "gmgn")
    if not getattr(gcfg, "enabled", False):
        return DiagnosticRow("providers", "gmgn", "UNKNOWN", "disabled")
    backoff_until = float(getattr(S, "_gmgn_backoff_until", 0.0) or 0.0)
    if backoff_until > now:
        return DiagnosticRow("providers", "gmgn", "WARN",
                             f"backoff {backoff_until - now:.0f}s")

    # An active probe runs in the operator's process and can see a different
    # PATH from the daemon. The daemon's own last successful direct call is the
    # authoritative liveness signal.
    from .feedhealth import age_fmt, gmgn_direct_row
    live = gmgn_direct_row(str(getattr(cfg, "data_dir", "data")),
                           enabled=True, now=now)
    age = age_fmt(live["age_s"])
    if live["state"] == "ok":
        return DiagnosticRow("providers", "gmgn", "OK",
                             f"daemon success {age} ago")
    # not ok: say what IS happening, not just how old the last success is —
    # a fresh attempt ending invalid is a different disease from silence
    detail = f"daemon feed {live['state']}; last success {age} ago"
    attempt_age = live.get("last_attempt_age_s")
    if attempt_age is not None:
        detail += f", last attempt {age_fmt(attempt_age)} ago"
        outcome = live.get("last_outcome") or ""
        failures = int(live.get("consecutive_failures") or 0)
        if outcome and outcome != "ok":
            detail += f" ({outcome}"
            if failures > 1:
                detail += f" x{failures}"
            detail += ")"
    return DiagnosticRow("providers", "gmgn", "WARN", detail)
