"""Local-only, price-only opportunity awareness. Never writes token state."""
from __future__ import annotations

import json
import math
import os
from collections import OrderedDict
from pathlib import Path

from .discovery_contract import ConflictLedger

MAX_MINTS = 200
WINDOW_S = 120
CURSOR_BYTES = 128_000
SOURCE = "fomo-prices-fast"
EXACT = "receipt-second-bars"
SAMPLED = "sampled-latest"
META_FIELDS = ("connected_sockets", "socket_count", "acks_pending",
               "subscribe_acks", "reconnects", "resubscriptions",
               "active_topics", "silent_topics", "rate_limited",
               "last_retry_delay_s", "next_retry_at")
FEED_STATUSES = {"connected", "connecting", "disconnected", "reconnecting",
                 "stopped", "error", "starting", "running", "stale", "missing"}


def _number(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("number")
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError("range")
    return result


def _integer(value):
    result = _number(value)
    if result < 0 or result != int(result) or result > 2**53:
        raise ValueError("integer")
    return int(result)


def _mint(value):
    return isinstance(value, str) and 0 < len(value) <= 64 and value.isascii() and value.isalnum()


class OpportunityHistory:
    """Keep 120 receipt-seconds per watched mint, with bounded durable bars.

    ``max_bytes`` is the TOTAL archive allowance across two segments.
    Restart restores dedup cursors, not a fabricated in-memory price window.
    Disk errors degrade durability, never the monitor's in-memory awareness.
    """

    def __init__(self, data_dir, *, max_bytes=128_000_000, fresh_s=10.0, move_pct=5.0):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "opportunity-observations.jsonl"
        self.cursor_path = self.data_dir / "opportunity-history-cursor.json"
        self.max_bytes = max(2, int(max_bytes))
        self.segment_bytes = self.max_bytes // 2
        self.fresh_s = _number(fresh_s, positive=True)
        self.move_pct = _number(move_pct, positive=True)
        self._ledger = ConflictLedger(self.path, max_bytes=self.segment_bytes)
        self._watched = set()
        self._latest = {}
        self._bars = {}
        self._pending = {}
        self._coverage = {}
        self._cursor = OrderedDict()
        self._restart_mints = set()
        self._counts = dict(accepted=0, invalid=0, duplicate=0,
                            archive_write_errors=0, archive_rejected=0,
                            cursor_write_errors=0, cursor_read_errors=0)
        self._feed = {key: None for key in META_FIELDS}
        self._feedstatus = "unknown"
        self._last_ingest_at = None
        self._dirty = False
        self._load_cursor()

    def _load_cursor(self):
        try:
            with self.cursor_path.open("rb") as handle:
                raw = handle.read(CURSOR_BYTES + 1)
            if len(raw) > CURSOR_BYTES:
                raise ValueError("cursor-size")
            data = json.loads(raw)
            if not isinstance(data, dict) or data.get("version") != 1:
                raise ValueError("cursor-version")
            entries = data.get("mints")
            if not isinstance(entries, dict) or len(entries) > 400:
                raise ValueError("cursor-count")
            cleaned = OrderedDict()
            for mint, entry in entries.items():
                if not _mint(mint) or not isinstance(entry, dict):
                    raise ValueError("cursor-entry")
                clean = {"second": _integer(entry.get("second", 0)),
                         "generation": _integer(entry.get("generation", 0))}
                latest = entry.get("latest")
                if latest is not None:
                    clean["latest"] = self._tick(latest, now=None)
                cleaned[mint] = clean
            self._cursor = cleaned
            self._restart_mints = set(cleaned)
        except FileNotFoundError:
            if self.path.exists() or Path(str(self.path) + ".1").exists():
                self._counts["cursor_read_errors"] += 1
        except (OSError, ValueError, TypeError, OverflowError):
            self._counts["cursor_read_errors"] += 1

    def _save_cursor(self):
        if not self._dirty:
            return
        temp = self.cursor_path.with_suffix(".tmp")
        try:
            encoded = json.dumps({"version": 1, "mints": self._cursor},
                                 separators=(",", ":"), allow_nan=False).encode("ascii")
            if len(encoded) > CURSOR_BYTES:
                raise ValueError("cursor-size")
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with temp.open("wb") as handle:
                handle.write(encoded)
            os.replace(temp, self.cursor_path)
            self._dirty = False
        except (OSError, ValueError):
            self._counts["cursor_write_errors"] += 1

    def _entry(self, mint):
        if mint not in self._cursor:
            while len(self._cursor) >= 400:
                self._cursor.popitem(last=False)
            self._cursor[mint] = {"second": 0, "generation": 0}
        self._cursor.move_to_end(mint)
        return self._cursor[mint]

    def _stamp(self, value, now):
        stamp = _number(value, positive=True)
        if now is not None and (stamp > now or stamp < now - WINDOW_S):
            raise ValueError("timestamp")
        return stamp

    def _tick(self, row, now):
        if not isinstance(row, dict):
            raise ValueError("tick")
        receipt = self._stamp(row.get("received_at"), now)
        event = row.get("event_at")
        if event is not None:
            event = self._stamp(event, None)
            if event > receipt or receipt - event > self.fresh_s:
                raise ValueError("event-time")
        block = row.get("block_number")
        if block is not None:
            block = _integer(block)
        return {"price_usd": _number(row.get("price_usd"), positive=True),
                "received_at": receipt, "event_at": event,
                "block_number": block, "source": SOURCE}

    def _bar(self, row, now):
        if not isinstance(row, dict):
            raise ValueError("bar")
        second = _integer(row.get("second"))
        if second >= int(now) or second < int(now) - WINDOW_S:
            raise ValueError("incomplete-or-old-bar")
        prices = {key: _number(row.get(key), positive=True)
                  for key in ("open", "high", "low", "close")}
        if not (prices["low"] <= min(prices["open"], prices["close"])
                <= max(prices["open"], prices["close"]) <= prices["high"]):
            raise ValueError("ohlc")
        count = _integer(row.get("observations"))
        if not 1 <= count <= 10_000_000:
            raise ValueError("observation-count")
        if len(set(prices.values())) > 1:
            required = (2 + int(prices["high"] > max(prices["open"], prices["close"]))
                        + int(prices["low"] < min(prices["open"], prices["close"])))
            if count < required:
                raise ValueError("unobserved-extremes")
        first = self._tick({"price_usd": prices["open"],
                            "received_at": row.get("first_received_at"),
                            "event_at": row.get("first_event_at"),
                            "block_number": row.get("first_block")}, now)
        last = self._tick({"price_usd": prices["close"],
                           "received_at": row.get("last_received_at"),
                           "event_at": row.get("last_event_at"),
                           "block_number": row.get("last_block")}, now)
        if not (second <= first["received_at"] <= last["received_at"] < second + 1):
            raise ValueError("receipt-order")
        for key in ("event_at", "block_number"):
            if first[key] is not None and last[key] is not None and first[key] > last[key]:
                raise ValueError("event-order")
        if count == 1 and (len(set(prices.values())) != 1 or first != last):
            raise ValueError("single-observation")
        return {"mint": row["mint"], "second": second, **prices,
                "observations": count, "first_received_at": first["received_at"],
                "last_received_at": last["received_at"],
                "first_event_at": first["event_at"], "last_event_at": last["event_at"],
                "first_block": first["block_number"], "last_block": last["block_number"],
                "volume_usd": None, "source": SOURCE, "coverage": EXACT}

    def _archive(self, record):
        # ConflictLedger suppresses rotation errors. Preflight rotation here so
        # a failed rename cannot turn bounded evidence into an unbounded file.
        try:
            size = len((json.dumps(record, separators=(",", ":")) + "\n").encode())
            if size > min(4096, self.segment_bytes):
                self._counts["archive_rejected"] += 1
                return
            try:
                current = self.path.stat().st_size
            except FileNotFoundError:
                current = 0
            if current > self.segment_bytes:
                self._counts["archive_rejected"] += 1
                return
            if current + size > self.segment_bytes:
                os.replace(self.path, str(self.path) + ".1")
                self._ledger = ConflictLedger(self.path, max_bytes=self.segment_bytes)
            if not self._ledger.append(record):
                self._counts["archive_rejected"] += 1
        except (OSError, ValueError):
            self._counts["archive_write_errors"] += 1

    def _fresh(self, latest, now):
        stamp = min(latest["received_at"], latest["event_at"] or latest["received_at"])
        return 0 <= now - stamp <= self.fresh_s

    def _reasons(self, mint, latest, now, *, high=None, low=None):
        previous = self._latest.get(mint)
        if previous is None or not self._fresh(latest, now):
            return []
        reasons = []
        price = latest["price_usd"]
        newer = latest["received_at"] > previous["received_at"]
        if newer and latest["received_at"] - previous["received_at"] > self.fresh_s:
            reasons.append("activity-resumed")
        if newer and abs(price / previous["price_usd"] - 1) * 100 >= self.move_pct:
            reasons.append("price-move")
        bars = self._bars.get(mint, {})
        old_high = max([previous["price_usd"]] + [b["high"] for b in bars.values()])
        old_low = min([previous["price_usd"]] + [b["low"] for b in bars.values()])
        if (((high or price) / old_high - 1) * 100 >= self.move_pct
                or (1 - (low or price) / old_low) * 100 >= self.move_pct):
            reasons.append("range-expansion")
        return reasons

    def _accept_tick(self, mint, latest, now, reasons):
        entry = self._entry(mint)
        previous = self._latest.get(mint) or entry.get("latest")
        if previous is not None and latest == previous:
            self._latest.setdefault(mint, latest)
            self._counts["duplicate"] += 1
            return False
        if previous is not None:
            if latest["received_at"] <= previous["received_at"]:
                self._counts["invalid"] += 1
                return False
            for key in ("event_at", "block_number"):
                if latest[key] is not None and previous[key] is not None and latest[key] < previous[key]:
                    self._counts["invalid"] += 1
                    return False
        reasons.extend(self._reasons(mint, latest, now))
        self._latest[mint] = latest
        entry["latest"] = latest
        entry["generation"] += 1
        self._counts["accepted"] += 1
        self._dirty = True
        return True

    def _accept_bar(self, mint, bar, now, reasons, *, sampled=False):
        entry = self._entry(mint)
        if bar["second"] <= entry["second"]:
            if not sampled:
                self._counts["duplicate"] += 1
            return
        latest = {"price_usd": bar["close"], "received_at": bar["last_received_at"],
                  "event_at": bar["last_event_at"], "block_number": bar["last_block"],
                  "source": SOURCE}
        if not sampled:
            reasons.extend(self._reasons(mint, latest, now, high=bar["high"], low=bar["low"]))
            previous = self._latest.get(mint) or entry.get("latest")
            if previous is None or latest["received_at"] > previous["received_at"]:
                self._accept_tick(mint, latest, now, reasons)
            else:
                entry["generation"] += 1
                self._counts["accepted"] += 1
        self._bars.setdefault(mint, {})[bar["second"]] = bar
        entry["second"] = bar["second"]
        self._dirty = True
        self._archive({"kind": "second-bar", **bar, "ingested_at": now,
                       "generation": entry["generation"]})

    def _sample(self, mint, latest, now, reasons):
        second = int(latest["received_at"])
        old = self._pending.get(mint)
        if old is not None and old["second"] != second:
            self._accept_bar(mint, old, now, reasons, sampled=True)
            old = None
        if old is None:
            self._pending[mint] = {"mint": mint, "second": second,
                "open": latest["price_usd"], "high": latest["price_usd"],
                "low": latest["price_usd"], "close": latest["price_usd"],
                "observations": 1, "first_received_at": latest["received_at"],
                "last_received_at": latest["received_at"],
                "first_event_at": latest["event_at"], "last_event_at": latest["event_at"],
                "first_block": latest["block_number"], "last_block": latest["block_number"],
                "volume_usd": None, "source": SOURCE, "coverage": SAMPLED}
        else:
            old.update(high=max(old["high"], latest["price_usd"]),
                       low=min(old["low"], latest["price_usd"]), close=latest["price_usd"],
                       observations=old["observations"] + 1,
                       last_received_at=latest["received_at"], last_event_at=latest["event_at"],
                       last_block=latest["block_number"])

    def forget(self, active: set[str]) -> None:
        """Prune in-memory views; archived evidence and bounded cursors survive."""
        self._watched.intersection_update(active)
        for mapping in (self._latest, self._bars, self._pending, self._coverage):
            for mint in list(mapping):
                if mint not in active:
                    del mapping[mint]

    def ingest(self, payload: dict, watched: set[str], *, now: float) -> dict:
        """Consume one local snapshot and return independent fast views."""
        now = _number(now, positive=True)
        active = set(sorted(m for m in watched if _mint(m))[:MAX_MINTS])
        self.forget(active)
        self._watched = active
        self._last_ingest_at = now
        for mint, bars in self._bars.items():
            self._bars[mint] = {s: b for s, b in bars.items() if s >= int(now) - WINDOW_S + 1}
        if not isinstance(payload, dict):
            self._counts["invalid"] += 1
            payload = {}
        status = payload.get("status")
        self._feedstatus = status if isinstance(status, str) and status in FEED_STATUSES else "unknown"
        stats = payload.get("stats")
        stats = stats if isinstance(stats, dict) else {}
        for key in META_FIELDS:
            value = stats.get(key)
            self._feed[key] = (value if isinstance(value, (int, float))
                               and not isinstance(value, bool) and math.isfinite(value)
                               and value >= 0 else None)
            if key == "rate_limited" and isinstance(value, bool):
                self._feed[key] = value
        rich = "second_bars" in payload
        changes = {mint: [] for mint in active}
        for mint in active:
            self._coverage[mint] = EXACT if rich else SAMPLED
        bars = payload.get("second_bars", [])
        if not isinstance(bars, list) or len(bars) > MAX_MINTS * WINDOW_S:
            self._counts["invalid"] += 1
            bars = []
        valid_bars = []
        for row in bars:
            if not isinstance(row, dict):
                self._counts["invalid"] += 1
                continue
            mint = row.get("mint")
            if not isinstance(mint, str) or mint not in active:
                continue
            try:
                valid_bars.append(self._bar(row, now))
            except (ValueError, TypeError, OverflowError):
                self._counts["invalid"] += 1
        for row in sorted(valid_bars, key=lambda b: b["second"]):
            self._accept_bar(row["mint"], row, now, changes[row["mint"]])
        observations = payload.get("observations", {})
        if not isinstance(observations, dict):
            self._counts["invalid"] += 1
            observations = {}
        for mint in active:
            if mint in observations:
                try:
                    latest = self._tick(observations[mint], now)
                    if self._accept_tick(mint, latest, now, changes[mint]) and not rich:
                        self._sample(mint, latest, now, changes[mint])
                except (ValueError, TypeError, OverflowError):
                    self._counts["invalid"] += 1
            pending = self._pending.get(mint)
            if pending is not None and pending["second"] < int(now):
                if not rich:
                    self._accept_bar(mint, pending, now, changes[mint], sampled=True)
                del self._pending[mint]
        self._save_cursor()
        return {mint: self._view(mint, now, list(dict.fromkeys(changes[mint]))) for mint in sorted(active)}

    def _view(self, mint, now, reasons):
        latest = self._latest.get(mint)
        bars = {s: b for s, b in self._bars.get(mint, {}).items() if s >= int(now) - WINDOW_S + 1}
        pending = self._pending.get(mint)
        if pending is not None and pending["second"] >= int(now) - WINDOW_S + 1:
            bars[pending["second"]] = pending
        seconds = sorted(bars)
        gaps = [[a + 1, b - 1] for a, b in zip(seconds, seconds[1:]) if b > a + 1]
        change = None
        if seconds:
            end = seconds[-1]
            window = [bars.get(s) for s in range(end - 30, end + 1)]
            if all(b is not None and b["coverage"] == EXACT for b in window):
                change = (window[-1]["close"] / window[0]["close"] - 1) * 100
        prices = [latest["price_usd"]] if latest and latest["received_at"] >= now - WINDOW_S else []
        highs = prices + [b["high"] for b in bars.values()]
        lows = prices + [b["low"] for b in bars.values()]
        high = max(highs) if highs else None
        low = min(lows) if lows else None
        age = max(0, now - min(latest["received_at"], latest["event_at"] or latest["received_at"])) if latest else None
        return {"price_usd": latest["price_usd"] if latest else None,
                "received_at": latest["received_at"] if latest else None,
                "event_at": latest["event_at"] if latest else None,
                "age_s": age, "status": ("fresh" if self._fresh(latest, now) else "stale") if latest else "unavailable",
                "coverage": self._coverage.get(mint, SAMPLED),
                "high_120s": high, "low_120s": low, "change_30s_pct": change,
                "drawdown_pct": (1 - latest["price_usd"] / high) * 100 if high and latest else None,
                "gaps_120s": gaps, "observed_seconds_120s": len(bars),
                "restart_gap": mint in self._restart_mints,
                "reasons": reasons, "generation": self._cursor.get(mint, {}).get("generation", 0)}

    def health(self, now: float) -> dict:
        """Report source metadata as unknown when absent, never invented zero."""
        statuses = [self._view(mint, now, [])["status"] for mint in self._watched]
        return {"feedstatus": self._feedstatus, **self._feed,
                "last_ingest_at": self._last_ingest_at, "watched": len(self._watched),
                "fresh": statuses.count("fresh"), "stale": statuses.count("stale"),
                "missing": statuses.count("unavailable"), **self._counts,
                "archive_cap_bytes": self.segment_bytes * 2,
                "archive_segment_bytes": self.segment_bytes,
                "cursor_cap_bytes": CURSOR_BYTES, "cursor_mints": len(self._cursor)}
