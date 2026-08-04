"""Shadow refined signal layer.

This module turns noisy source events into one clean, replayable signal per
mint. It is intentionally not wired into the live bot; callers must invoke it
explicitly and write shadow artifacts such as data/v2/refined-signals.jsonl.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from itertools import chain
from pathlib import Path
from typing import Iterable, Sequence

from .bridge import tg_to_event
from .contract import Event, Field, make_fields, merge_field


PRIMARY = "primary"
WEAK = "weak"
WALLET = "wallet"
DEAD = "dead"
ARCHIVE = "archive"

SOURCE_RANK = {
    "gmgn_tg": 100,
    "ag:curated": 70,
    "radar:green": 65,
    "ag:gradable": 60,
    "launch:smart": 58,
    "gmgn_direct": 55,
    "bot_wallet": 55,
    "cielo": 50,
    "csolbix": 35,
    "gmgnsignalsol": 5,
    "radar:screened": 2,
    "ag:new-mints": 1,
    "launch:new": 1,
}

SOURCE_QUALITY = {
    "gmgn_tg": PRIMARY,
    "ag:curated": WEAK,
    "radar:green": PRIMARY,
    "ag:gradable": WEAK,
    "launch:smart": WALLET,
    "gmgn_direct": WALLET,
    "bot_wallet": WALLET,
    "cielo": WALLET,
    "csolbix": WEAK,
    "gmgnsignalsol": DEAD,
    "radar:screened": ARCHIVE,
    "ag:new-mints": ARCHIVE,
    "launch:new": ARCHIVE,
}

AG_ARCHIVE_ROLES = {"new-mints"}
AG_NOMINATE_TYPES = {
    "god_mode_sm_fomo", "fomo", "moon_finder", "bullish_bonding",
    "convinced_swap", "smart_money_buying_swap", "kyc_freshy_buy",
    "two_unq_freshies", "three_unq_freshies", "four_unq_freshies",
    "five_unq_freshies", "first_swap", "low_cap", "launchpads",
    "smart_tracker",
}
AG_GRADABLE_TYPES = AG_NOMINATE_TYPES | {
    "freshy_buy", "sm_buy", "bonded",
}
WALLET_FAMILIES = {"gmgn_direct", "bot_wallet", "cielo"}

# Families whose presence lets a mint be nominated for scanning. Previously this
# was hardcoded to Telegram-primary or ag:curated inside `nomination_allowed`,
# which made every mint discovered through the bot's OWN radar/launch path
# invisible to the reducer: measured 2026-08-03, 5 of the 86 mints the bot
# actually entered in 24h were absent from the output entirely, and it could
# only see the Telegram and AG inboxes.
NOMINATING_FAMILIES = {"gmgn_tg", "ag:curated", "radar:green", "launch:smart"}

# `stage='radar'` rows carry a comma-joined REJECTION list in `reason`;
# "score-green" is the one value that means the radar passed the mint.
RADAR_PASS_REASON = "score-green"
LAUNCH_SMART_ACTIONS = {"smart-buyer", "smart-probe"}


def _epoch(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            pass
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            return datetime.fromisoformat(s).timestamp()
        except ValueError:
            return None
    return None


def source_family(ev: Event) -> str:
    """Bucket transport-specific sources into policy families."""
    source = ev.source or ""
    feed = " ".join(
        str(ev.payload.get(k) or "")
        for k in ("feed_key", "feed_title", "channel", "channel_role")
    ).lower()
    if source == "gmgn_tg":
        if "gmgnsignalsol" in feed:
            return "gmgnsignalsol"
        if "csolbix" in feed:
            return "csolbix"
        return "gmgn_tg"
    if source in WALLET_FAMILIES:
        return source
    if source == "radar":
        reasons = str(ev.payload.get("reason") or "")
        return ("radar:green" if RADAR_PASS_REASON in reasons.split(",")
                else "radar:screened")
    if source == "wallet":
        return "bot_wallet"
    if source == "launch":
        action = str(ev.payload.get("db_action") or "")
        return "launch:smart" if action in LAUNCH_SMART_ACTIONS else "launch:new"
    if source == "ag" or source.startswith("ag:"):
        role = str(ev.payload.get("channel_role") or ev.payload.get("role") or "")
        alert_type = str(ev.payload.get("alert_type") or ev.kind).removeprefix("ag:")
        if role in AG_ARCHIVE_ROLES or alert_type == "new_mints":
            return "ag:new-mints"
        if alert_type in AG_NOMINATE_TYPES:
            return "ag:curated"
        if alert_type in AG_GRADABLE_TYPES:
            return "ag:gradable"
        return f"ag:{role or alert_type or 'unknown'}"
    return source or "unknown"


def classify_ag(row: dict) -> str | None:
    """Match memehound.agbook.classify without importing the sidecar."""
    at = row.get("alert_type") or ""
    raw = row.get("raw") or ""
    if "#SM_FOMO_BUY" in raw:
        return "god_mode_sm_fomo"
    if at == "god_mode_sm":
        return "sm_buy"
    if at in AG_GRADABLE_TYPES:
        return at
    return None


def _quality(family: str) -> str:
    if family.startswith("ag:") and family not in SOURCE_QUALITY:
        return WEAK
    return SOURCE_QUALITY.get(family, WEAK)


@dataclass
class Evidence:
    family: str
    source: str
    kind: str
    observed_at: float
    source_time: float | None = None
    wallet: str | None = None
    raw_ref: str | None = None
    feed_key: str | None = None
    feed_title: str | None = None

    @classmethod
    def from_event(cls, ev: Event) -> "Evidence":
        payload = ev.payload or {}
        return cls(
            family=source_family(ev),
            source=ev.source,
            kind=ev.kind,
            observed_at=ev.observed_at,
            source_time=ev.source_time,
            wallet=ev.wallet,
            raw_ref=payload.get("source_key") or payload.get("telegram_message_id"),
            feed_key=payload.get("feed_key"),
            feed_title=payload.get("feed_title"),
        )

    def to_dict(self) -> dict:
        d = {
            "family": self.family,
            "source": self.source,
            "kind": self.kind,
            "observed_at": self.observed_at,
        }
        for key in ("source_time", "wallet", "raw_ref", "feed_key", "feed_title"):
            val = getattr(self, key)
            if val is not None:
                d[key] = val
        return d


@dataclass
class RefinedSignal:
    mint: str
    first_seen_at: float
    last_seen_at: float
    evidence: list[Evidence] = field(default_factory=list)
    source_counts: dict[str, int] = field(default_factory=dict)
    event_counts: dict[str, int] = field(default_factory=dict)
    fields: dict[str, Field] = field(default_factory=dict)
    seen_refs: set[str] = field(default_factory=set)
    evidence_limit: int = 16
    evidence_truncated_count: int = 0
    wallet_seen: bool = False

    def add(self, ev: Event) -> bool:
        e = Evidence.from_event(ev)
        if e.raw_ref is not None:
            ref = self._dedupe_ref(e, ev)
            if ref in self.seen_refs:
                return False
            self.seen_refs.add(ref)
        if len(self.evidence) < self.evidence_limit:
            self.evidence.append(e)
        else:
            self.evidence_truncated_count += 1
        self.first_seen_at = min(self.first_seen_at, ev.observed_at)
        self.last_seen_at = max(self.last_seen_at, ev.observed_at)
        self.source_counts[e.family] = self.source_counts.get(e.family, 0) + 1
        self.event_counts[ev.kind] = self.event_counts.get(ev.kind, 0) + 1
        if e.wallet and e.family in WALLET_FAMILIES:
            self.wallet_seen = True
        for name, fld in (ev.fields or {}).items():
            self.fields[name] = merge_field(self.fields.get(name), fld)
        return True

    def _dedupe_ref(self, e: Evidence, ev: Event) -> str:
        ref = str(e.raw_ref)
        if e.family.startswith("ag:"):
            fields = tuple(
                (name, fld.value) for name, fld in sorted((ev.fields or {}).items())
            )
            return repr((ref, ev.kind, ev.observed_at, fields))
        return ref

    @property
    def source_families(self) -> list[str]:
        return list(self.source_counts)

    @property
    def raw_refs(self) -> list[str]:
        return [str(e.raw_ref) for e in self.evidence if e.raw_ref is not None]

    @property
    def wallet_confirmation(self) -> bool:
        return self.wallet_seen or any(f in self.source_counts for f in WALLET_FAMILIES)

    @property
    def telegram_primary(self) -> bool:
        return "gmgn_tg" in self.source_counts

    @property
    def best_source(self) -> str:
        return max(self.source_counts, key=lambda f: SOURCE_RANK.get(f, 10))

    @property
    def source_quality(self) -> str:
        return _quality(self.best_source)

    @property
    def nomination_allowed(self) -> bool:
        return any(f in self.source_counts for f in NOMINATING_FAMILIES)

    @property
    def bot_action(self) -> str:
        if self.nomination_allowed:
            return "scan_candidate"
        if self.wallet_confirmation:
            return "watch_only"
        return "archive_only"

    def to_dict(self) -> dict:
        return {
            "mint": self.mint,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "sighting_count": sum(self.source_counts.values()),
            "source_families": self.source_families,
            "source_counts": dict(self.source_counts),
            "event_counts": dict(self.event_counts),
            "best_source": self.best_source,
            "source_quality": self.source_quality,
            "telegram_primary": self.telegram_primary,
            "wallet_confirmation": self.wallet_confirmation,
            "nomination_allowed": self.nomination_allowed,
            "bot_action": self.bot_action,
            "raw_refs": self.raw_refs,
            "evidence_truncated_count": self.evidence_truncated_count,
            "fields": {k: v.to_dict() for k, v in self.fields.items()},
            "evidence": [e.to_dict() for e in self.evidence],
        }


class RefinedBook:
    """In-memory reducer for shadow refined signals."""

    def __init__(self, evidence_limit: int = 16,
                 since_at: float | None = None):
        self.rows: dict[str, RefinedSignal] = {}
        self.evidence_limit = max(1, int(evidence_limit))
        self.since_at = since_at

    def ingest(self, ev: Event | None) -> bool:
        if ev is None or not ev.mint:
            return False
        if self.since_at is not None and ev.observed_at < self.since_at:
            return False
        row = self.rows.get(ev.mint)
        if row is None:
            row = self.rows[ev.mint] = RefinedSignal(
                mint=ev.mint,
                first_seen_at=ev.observed_at,
                last_seen_at=ev.observed_at,
                evidence_limit=self.evidence_limit,
            )
        return row.add(ev)

    def signals(self) -> list[RefinedSignal]:
        return sorted(self.rows.values(), key=lambda r: (-r.last_seen_at, r.mint))


def event_from_ag_row(row: dict) -> Event | None:
    mint = row.get("mint")
    if not mint:
        return None
    observed_at = (_epoch(row.get("observed_at"))
                   or _epoch(row.get("captured_at"))
                   or _epoch(row.get("t"))
                   or _epoch(row.get("message_at"))
                   or time.time())
    source_time = _epoch(row.get("message_at"))
    alert_type = classify_ag(row) or row.get("alert_type") or row.get("kind") or "ag_alert"
    role = row.get("channel_role") or row.get("role") or row.get("channel")
    mcap = row.get("market_cap_usd")
    if mcap is None:
        mcap = row.get("mcap")
    fields = make_fields("ag", seen_at=observed_at,
                         market_cap_usd=mcap)
    return Event(
        kind=f"ag:{alert_type}",
        source="ag",
        observed_at=observed_at,
        source_time=source_time,
        mint=mint,
        fields=fields,
        payload={
            "source_key": row.get("source_key"),
            "telegram_message_id": row.get("telegram_message_id"),
            "alert_type": alert_type,
            "channel_role": role,
        },
    )


def event_from_db_row(row: dict) -> Event | None:
    """Build an Event from a `memehound.db` radar/launch row.

    These are the bot's OWN discovery paths. Without them the reducer sees only
    the Telegram and AG inboxes and silently omits mints that reached the bot
    another way -- so an `archive_only` verdict on such a mint was never a
    judgement, just blindness.
    """
    mint = row.get("mint")
    if not mint:
        return None
    observed_at = _epoch(row.get("t")) or time.time()
    stage = str(row.get("stage") or "")
    action = str(row.get("action") or "")
    return Event(
        kind=f"{stage}:{action}" if action else stage,
        source=stage,
        observed_at=observed_at,
        source_time=None,
        mint=mint,
        fields=make_fields(stage, seen_at=observed_at),
        payload={
            # rowid is unique per event, so dedupe is exact rather than heuristic
            "source_key": f"{stage}:{row.get('id')}",
            "db_action": action,
            "reason": row.get("reason"),
            "decision": row.get("decision"),
        },
        wallet=row.get("wallet"),
    )


# `since_at=None` means "no floor" for the JSONL readers, which is harmless --
# those files are the day's inbox. Applied to `memehound.db` it means a scan of
# every radar/launch/wallet row ever retained: MEASURED 2026-08-03, 3,383,019
# rows, which is how a default run produced a 581 MB table instead of a day's.
# The DB read therefore carries its OWN floor and never runs unbounded by
# accident. Pass `since_at` explicitly, or `unbounded=True` to really mean it.
DB_DEFAULT_WINDOW_H = 24.0


def read_db(db_path: str | Path, *, since_at: float | None = None,
            unbounded: bool = False,
            stages: Sequence[str] = ("radar", "launch", "wallet")):
    """Stream radar/launch rows out of the live audit DB, READ-ONLY.

    ~12 GB with a live writer: `mode=ro` + `query_only` are not optional. Rows
    are streamed rather than fetched so a wide window cannot blow up memory.
    """
    path = Path(db_path)
    if not path.exists():
        return
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        conn.execute("PRAGMA query_only=1")
        conn.row_factory = sqlite3.Row
        if since_at is None and not unbounded:
            since_at = time.time() - DB_DEFAULT_WINDOW_H * 3600
        floor = since_at if since_at is not None else 0.0
        marks = ",".join("?" for _ in stages)
        cur = conn.execute(
            f"SELECT id, t, stage, action, decision, reason, mint, wallet "
            f"FROM events WHERE stage IN ({marks}) AND t > ? AND mint IS NOT NULL",
            (*stages, floor),
        )
        for row in cur:
            yield event_from_db_row(dict(row))
    finally:
        conn.close()


def event_from_tg_line(line: str) -> Event | None:
    """Parse a mixed TG/Cielo/GMGN-direct JSONL row and keep raw identity refs."""
    try:
        row = json.loads(line)
    except ValueError:
        return None
    ev = tg_to_event(line)
    if ev is None:
        return None
    payload = dict(ev.payload or {})
    for key in ("source_key", "coalesce_key", "message_id"):
        if row.get(key) is not None and payload.get(key) is None:
            payload[key] = row[key]
    ev.payload = payload
    return ev


def refine_events(events: Iterable[Event | None], *,
                  evidence_limit: int = 16,
                  since_at: float | None = None) -> RefinedBook:
    book = RefinedBook(evidence_limit=evidence_limit, since_at=since_at)
    for ev in events:
        book.ingest(ev)
    return book


# These two columns are a policy judgement, not evidence: "should the bot act on
# this mint". The owner
# asked for a CONSOLIDATION table -- one row per mint gathering what every source
# said -- and explicitly did not ask for a filter that discards mints. They are
# stripped from the written table so a reader cannot mistake an opinion for a
# fact. The properties remain on RefinedSignal (and under test) so the policy can
# be restored deliberately rather than rebuilt from scratch.
VERDICT_KEYS = ("bot_action", "nomination_allowed")


def write_refined_signals(signals: Iterable[RefinedSignal], path: str | Path,
                          *, verdicts: bool = False) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        for signal in signals:
            row = signal.to_dict()
            if not verdicts:
                for key in VERDICT_KEYS:
                    row.pop(key, None)
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    os.replace(tmp, path)


def append_refined_run_log(path: str | Path, *, out: str | Path,
                           signals: int, started_at: float | None = None) -> None:
    """Append a small proof row for scheduled shadow rebuilds."""
    path = Path(path)
    out = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    stat = out.stat()
    row = {
        "bytes": stat.st_size,
        "generated_at": time.time(),
        "mtime": stat.st_mtime,
        "out": str(out),
        "shadow_only": True,
        "signals": signals,
        "started_at": started_at,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, separators=(",", ":"), sort_keys=True))
        fh.write("\n")


def _read_tg(path: Path):
    yield from read_tg(path)


def _read_ag(path: Path):
    yield from read_ag(path)


def _iter_lines_reverse(path: Path, block_size: int = 1024 * 1024):
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        pos = fh.tell()
        buf = b""
        while pos > 0:
            size = min(block_size, pos)
            pos -= size
            fh.seek(pos)
            data = fh.read(size) + buf
            parts = data.split(b"\n")
            buf = parts[0]
            for part in reversed(parts[1:]):
                if part:
                    yield part.decode("utf-8", "replace") + "\n"
        if buf:
            yield buf.decode("utf-8", "replace") + "\n"


def read_tg(path: Path, since_at: float | None = None):
    try:
        if since_at is not None:
            for line in _iter_lines_reverse(path):
                ev = event_from_tg_line(line)
                if ev is None:
                    continue
                if ev.observed_at < since_at:
                    break
                yield ev
            return
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.endswith("\n"):
                    yield event_from_tg_line(line)
    except FileNotFoundError:
        return


def read_ag(path: Path, since_at: float | None = None):
    try:
        if since_at is not None:
            for line in _iter_lines_reverse(path):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                ev = event_from_ag_row(row)
                if ev is None:
                    continue
                if ev.observed_at < since_at:
                    break
                yield ev
            return
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.endswith("\n"):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                yield event_from_ag_row(row)
    except FileNotFoundError:
        return



# A nightly rebuild that OVERWRITES its output can only ever answer "what did
# the bot hear in the last 24h". The question this table exists for -- which
# source finds a coin first, and which are only ever echoes -- needs weeks of
# them side by side. MEASURED 2026-08-03: a day is ~89 MB, so a month of
# history costs ~2.7 GB against 67 GB free. Overwriting was the expensive
# choice, not the cheap one.
DEFAULT_KEEP_DAYS = 45


def keep_daily_snapshot(out_path: str | Path, *, day: str,
                        keep_days: int = DEFAULT_KEEP_DAYS) -> Path | None:
    """Hard-link today's table to a dated name and prune old ones.

    A hard link, not a copy: same bytes on disk until the next run replaces
    `out_path`, so the dated history costs nothing extra on the day it is made.
    Returns the dated path, or None if the snapshot could not be taken.
    """
    out_path = Path(out_path)
    if not out_path.exists():
        return None
    dated = out_path.with_name(f"{out_path.stem}-{day}{out_path.suffix}")
    try:
        if dated.exists():
            dated.unlink()
        os.link(out_path, dated)
    except OSError:
        try:
            dated.write_bytes(out_path.read_bytes())
        except OSError:
            return None
    if keep_days > 0:
        pattern = f"{out_path.stem}-*{out_path.suffix}"
        old = sorted(p for p in out_path.parent.glob(pattern)
                     if p.name != dated.name)
        for stale in old[:max(0, len(old) + 1 - keep_days)]:
            try:
                stale.unlink()
            except OSError:
                pass
    return dated


def main() -> None:
    ap = argparse.ArgumentParser(description="Build shadow refined signals")
    ap.add_argument("--data", default="data")
    ap.add_argument("--state", default="data/v2")
    ap.add_argument("--tg-jsonl", default="gmgn_telegram_adapter.jsonl")
    ap.add_argument("--ag-jsonl", default="ag-alerts.jsonl")
    ap.add_argument("--out", default="refined-signals.jsonl")
    ap.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS,
                    help="dated snapshots to retain (0 = overwrite only, "
                         "which makes any across-time question unanswerable)")
    ap.add_argument("--db", default="memehound.db",
                    help="audit DB under --data, read-only, for radar/launch "
                         "rows; empty string disables")
    ap.add_argument("--evidence-limit", type=int, default=16)
    ap.add_argument("--verdicts", action="store_true",
                    help="also emit the bot_action/nomination_allowed policy "
                         "columns; off by default -- the table is evidence")
    ap.add_argument("--since-hours", type=float, default=DB_DEFAULT_WINDOW_H,
                    help="Only include events observed within this many hours. "
                         "0 = no floor, which reads BOTH source files end to end "
                         "(1.2 GB + 340 MB) and every retained radar/launch/wallet "
                         "row -- ask for that deliberately, it is not a default.")
    ap.add_argument("--run-log", default="",
                    help="append one tiny JSONL proof row under --state after "
                         "a successful shadow rebuild")
    args = ap.parse_args()

    started_at = time.time()
    data = Path(args.data)
    state = Path(args.state)
    since_at = None
    if args.since_hours and args.since_hours > 0:
        since_at = time.time() - args.since_hours * 3600
    book = RefinedBook(evidence_limit=args.evidence_limit, since_at=since_at)
    streams = [read_tg(data / args.tg_jsonl, since_at=since_at),
               read_ag(data / args.ag_jsonl, since_at=since_at)]
    if args.db:
        streams.append(read_db(data / args.db, since_at=since_at))
    for ev in chain(*streams):
        book.ingest(ev)
    out = state / args.out
    signals = book.signals()
    write_refined_signals(signals, out, verdicts=args.verdicts)
    snapshot = keep_daily_snapshot(
        out, day=time.strftime("%Y-%m-%d", time.gmtime()),
        keep_days=int(args.keep_days))
    if args.run_log:
        append_refined_run_log(state / args.run_log, out=out,
                               signals=len(signals), started_at=started_at)
    print(json.dumps({"signals": len(signals), "out": str(out),
                      "snapshot": str(snapshot) if snapshot else None},
                     separators=(",", ":")))


if __name__ == "__main__":
    main()
