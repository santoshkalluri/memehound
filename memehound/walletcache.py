"""Wallet event cache: chain history is immutable, so never fetch it twice.

Append-only store of PARSED swap events keyed by (wallet, sig, mint, side),
plus a per-wallet cursor (newest signature examined) and coverage floor (how
far back the history has actually been walked). Re-grading a known wallet
becomes one cheap getSignaturesForAddress call — heavy transaction fetches
happen only for signatures newer than the cursor, or when a caller asks for
a deeper window than the recorded coverage.

Events are cached raw; verdicts are NOT — grades are always recomputed from
events because the grading windows slide even when history doesn't.
"""
from __future__ import annotations

import os
import sqlite3
import time

from .models import WalletEvent

PRUNE_AFTER_DAYS = 45          # 30-day position ruler + slack
FRESH_SIG_PAGE = 50            # >this many new txs since cursor = cold rewalk
MIN_SOL_RETURNED = 0.02        # same dust bar the cold walk applies

_instances: dict[str, "WalletCache"] = {}
# cold attack F3.1 (round 4): a passive App flips this — the cache is
# opened read-only (a `mode=ro` URI: no schema, no journal pragma, no
# prune DELETE), cursors and events fetched by a viewer are not written
# back, and an absent file is simply an empty cache
READ_ONLY = False


def for_cfg(cfg) -> "WalletCache | None":
    """Shared per-path instance, or None when disabled in config."""
    gcfg = getattr(cfg, "grade", None)
    if gcfg is not None and not getattr(gcfg, "cache_enabled", True):
        return None
    name = (getattr(gcfg, "cache_file", "wallet-events.db")
            if gcfg is not None else "wallet-events.db")
    path = os.path.join(getattr(cfg, "data_dir", "data"), name)
    if path not in _instances:
        _instances[path] = WalletCache(path)
    return _instances[path]


class WalletCache:
    def __init__(self, path: str):
        self.path = path
        self._con: sqlite3.Connection | None = None
        self.hits = 0              # served-from-cache reads
        self.misses = 0            # cold walks

    @property
    def con(self) -> sqlite3.Connection:
        if self._con is None:
            if READ_ONLY:
                # raises sqlite3.OperationalError when the file is absent;
                # _reader() turns that into "empty cache" for the reads
                self._con = sqlite3.connect(
                    f"file:{self.path}?mode=ro", uri=True, timeout=5.0,
                    check_same_thread=False)
                return self._con
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self._con = sqlite3.connect(self.path, timeout=5.0,
                                        check_same_thread=False)
            self._con.execute("pragma journal_mode=wal")
            self._con.execute("pragma synchronous=normal")
            self._con.execute("pragma busy_timeout=5000")
            self._ensure_schema()
            self._prune()
        return self._con

    def _reader(self) -> sqlite3.Connection | None:
        """The connection for a read, or None when read-only and the
        file cannot be opened (never walked yet on this data dir)."""
        try:
            return self.con
        except sqlite3.OperationalError:
            if READ_ONLY:
                return None
            raise

    def _ensure_schema(self) -> None:
        self._con.execute(
            """
            create table if not exists wallet_events (
                wallet text not null,
                sig text not null,
                mint text not null,
                side text not null,
                token_amount real not null,
                sol_amount real not null,
                ts real not null,
                primary key (wallet, sig, mint, side)
            )
            """
        )
        self._con.execute(
            "create index if not exists idx_wallet_events_ts "
            "on wallet_events(wallet, ts)"
        )
        self._con.execute(
            """
            create table if not exists wallet_cursors (
                wallet text primary key,
                newest_sig text not null,
                newest_ts real not null,
                floor_ts real not null,
                updated_at real not null
            )
            """
        )
        self._con.commit()

    def _prune(self) -> None:
        cutoff = time.time() - PRUNE_AFTER_DAYS * 86400
        self._con.execute("delete from wallet_events where ts < ?", (cutoff,))
        self._con.commit()

    # ------------------------------------------------------------- cursor

    def cursor(self, wallet: str) -> tuple[str, float, float] | None:
        """(newest_sig, newest_ts, floor_ts) or None when never walked."""
        con = self._reader()
        if con is None:
            return None
        try:
            row = con.execute(
                "select newest_sig, newest_ts, floor_ts from wallet_cursors "
                "where wallet = ?", (wallet,)).fetchone()
        except sqlite3.OperationalError:
            if READ_ONLY:
                return None             # a file without the tables yet
            raise
        return (str(row[0]), float(row[1]), float(row[2])) if row else None

    def newest_ts_map(self) -> dict[str, float]:
        """wallet -> newest on-chain event ts seen at its last walk.

        Activity truth for the watch-tier selection (bounded by grading
        cadence — the live WSS never writes here). Any failure returns {}
        so startup degrades to the legacy ranking instead of crashing."""
        try:
            return {str(w): float(ts) for w, ts in self.con.execute(
                "select wallet, newest_ts from wallet_cursors")}
        except Exception:
            return {}

    def set_cursor(self, wallet: str, newest_sig: str, newest_ts: float,
                   floor_ts: float, *, incomplete: bool = False) -> None:
        """floor_ts only ever deepens (a shallower later walk must not
        erase the coverage a deeper earlier walk already paid for) —
        EXCEPT after an incomplete walk (cold attack B-1, 2026-09-21): a
        hole between the new head and the old coverage means the two are
        not contiguous, so the floor is the walk's own honest edge just
        above the hole; the next call re-walks the top and, once
        complete, deepens the floor again."""
        if READ_ONLY:
            return
        cur = self.cursor(wallet)
        if cur is not None and not incomplete:
            floor_ts = min(floor_ts, cur[2])
        self.con.execute(
            """
            insert into wallet_cursors
                (wallet, newest_sig, newest_ts, floor_ts, updated_at)
            values (?, ?, ?, ?, ?)
            on conflict(wallet) do update set
                newest_sig = excluded.newest_sig,
                newest_ts = excluded.newest_ts,
                floor_ts = excluded.floor_ts,
                updated_at = excluded.updated_at
            """,
            (wallet, newest_sig, float(newest_ts), float(floor_ts),
             time.time()),
        )
        self.con.commit()

    # ------------------------------------------------------------- events

    def add_events(self, wallet: str, sig: str, events: list[dict]) -> None:
        """Store RAW parsed events (no dust filter — filters belong to
        reads, so a future looser caller isn't blinded by an old filter)."""
        if not events or READ_ONLY:
            return
        self.con.executemany(
            """
            insert or ignore into wallet_events
                (wallet, sig, mint, side, token_amount, sol_amount, ts)
            values (?, ?, ?, ?, ?, ?, ?)
            """,
            [(wallet, sig, e["mint"], e["side"], float(e["token_amount"]),
              float(e["sol_amount"]), float(e["ts"])) for e in events],
        )
        self.con.commit()

    def read_events(self, wallet: str, since_ts: float, max_swaps: int,
                    min_sol: float = MIN_SOL_RETURNED) -> list[WalletEvent]:
        con = self._reader()
        if con is None:
            return []
        rows = con.execute(
            """
            select sig, mint, side, token_amount, sol_amount, ts
            from wallet_events
            where wallet = ? and ts >= ? and sol_amount >= ?
            order by ts desc limit ?
            """,
            (wallet, float(since_ts), float(min_sol),
             max(1, int(max_swaps)))).fetchall()
        return [WalletEvent(wallet=wallet, sig=r[0], mint=r[1], side=r[2],
                            token_amount=float(r[3]), sol_amount=float(r[4]),
                            ts=float(r[5])) for r in rows]

    def stats(self) -> dict:
        con = self._reader()
        if con is None:
            return {"events": 0, "wallets": 0,
                    "hits": self.hits, "misses": self.misses}
        events = int(con.execute(
            "select count(*) from wallet_events").fetchone()[0])
        wallets = int(con.execute(
            "select count(*) from wallet_cursors").fetchone()[0])
        return {"events": events, "wallets": wallets,
                "hits": self.hits, "misses": self.misses}

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None


class Recorder:
    """Cold-walk sidecar: collects events + coverage while the normal
    wallet_history walk runs, commits once at the end. A cache=None walk
    uses the Null instance and costs nothing."""

    def __init__(self, cache: WalletCache | None, wallet: str):
        self.cache = cache
        self.wallet = wallet
        self.newest_sig = ""
        self.newest_ts = 0.0
        self.oldest_ts: float | None = None
        self.hit_bottom = False      # pagination exhausted = full history
        # a transaction the walk could not fetch: coverage stops at the
        # newest such row, whatever the walk saw below it (a horizon or
        # history bottom reached past a hole proves nothing about the hole)
        self.incomplete = False
        # cold attack B3.3 (round 4): the coverage this walk may be merged
        # with. A walk that stops (cap, horizon) ABOVE the old head has a
        # hole between its own floor and the old coverage; merging the
        # two floors then claims the hole as covered. The old head is
        # remembered here; note_sig says whether this walk reached it.
        prev = cache.cursor(wallet) if cache is not None else None
        self.prev_sig = prev[0] if prev else ""
        self.prev_ts = float(prev[1]) if prev else 0.0
        self.prev_seen = not self.prev_sig

    def note_sig(self, sig: str, ts: float) -> None:
        """Newest-first walks: the first signature seen IS the cursor."""
        if not self.newest_sig:
            self.newest_sig = sig
            self.newest_ts = ts
        if sig == self.prev_sig:
            self.prev_seen = True

    def note_covered(self, ts: float) -> None:
        """A row whose events are actually in hand (fetched or provably
        event-less). Rows merely *seen* don't extend coverage."""
        if ts:
            self.oldest_ts = ts if self.oldest_ts is None else min(
                self.oldest_ts, ts)

    def add(self, sig: str, events: list[dict]) -> None:
        if self.cache is not None:
            self.cache.add_events(self.wallet, sig, events)

    def commit(self, horizon: float, reached_horizon: bool) -> None:
        if self.cache is None:
            return
        if not self.newest_sig and not self.hit_bottom:
            return          # aborted walk: nothing seen, emptiness unproven
        incomplete = self.incomplete
        if self.incomplete:
            if self.oldest_ts is None:
                return      # nothing above the hole: no coverage to record
            floor = self.oldest_ts
        elif self.hit_bottom:
            floor = 0.0
        elif reached_horizon:
            floor = horizon
        else:
            floor = self.oldest_ts if self.oldest_ts is not None else horizon
        if (not incomplete and not self.hit_bottom and not self.prev_seen
                and floor > self.prev_ts):
            # B3.3: this walk never reached the old head and its own floor
            # sits above it — the span between is unfetched. Not
            # contiguous with the old coverage: keep this walk's honest
            # floor instead of inheriting the deeper one
            incomplete = True
        self.cache.set_cursor(self.wallet, self.newest_sig, self.newest_ts,
                              floor, incomplete=incomplete)
        self.cache.misses += 1
