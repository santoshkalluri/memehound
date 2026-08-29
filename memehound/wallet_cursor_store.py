"""Durable wallet signature cursors (Category 1D, task 3).

The tracker's poll sweep commits a per-wallet cursor — the newest signature
whose whole visible window has been processed. That cursor lived only in
memory, so every restart baselined at "latest" and the downtime span was
silently never replayed. This store checkpoints exactly those poll-committed
boundaries: wallet, newest committed signature, block time, roster
generation and update time. Nothing else — no payloads, no events.

Durability rules:
- Batched checkpoints: a write happens after ``flush_every_n`` changes or
  ``flush_every_s`` seconds, and a clean shutdown forces one.
- A FAILED checkpoint freezes durable advancement rather than pretending:
  the rows stay dirty in memory, the file keeps its last good content, and
  the failure is counted. On restart the replay simply starts further back
  — events can be seen again, never lost.
- ``forget`` removes a wallet's row the moment it is untracked: a
  later re-track is a NEW ownership generation and must baseline fresh,
  never consume the prior owner's cursor obligation.
- Rows are bounded; the oldest rows fall off past ``max_rows``.
"""
from __future__ import annotations

import json
import os
import time


class WalletCursorStore:
    def __init__(self, path: str, flush_every_s: float = 5.0,
                 flush_every_n: int = 25, max_rows: int = 4000):
        self.path = str(path)
        self.flush_every_s = max(0.0, float(flush_every_s))
        self.flush_every_n = max(1, int(flush_every_n))
        self.max_rows = max(1, int(max_rows))
        self.failed_flushes = 0
        self._rows: dict[str, dict] = {}
        self._dirty = 0
        self._last_flush = 0.0
        self._load()

    # ------------------------------------------------------------- loading

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        for wallet, row in (payload.get("wallets") or {}).items():
            if not isinstance(row, dict):
                continue
            sig = row.get("sig")
            if not isinstance(wallet, str) or not wallet \
                    or not isinstance(sig, str) or not sig:
                continue
            try:
                self._rows[wallet] = {
                    "sig": sig,
                    "block_time": (None if row.get("block_time") is None
                                   else float(row["block_time"])),
                    "generation": (None if row.get("generation") is None
                                   else int(row["generation"])),
                    "updated_at": float(row.get("updated_at") or 0.0),
                }
            except (TypeError, ValueError):
                continue

    # ------------------------------------------------------------- writing

    def note(self, wallet: str, sig: str, *, generation: int | None = None,
             block_time: float | None = None,
             at: float | None = None) -> None:
        """Record one poll-committed cursor boundary. Batched to disk."""
        if not wallet or not sig:
            return
        at = time.time() if at is None else float(at)
        self._rows[str(wallet)] = {
            "sig": str(sig),
            "block_time": (None if block_time is None
                           else float(block_time)),
            "generation": generation,
            "updated_at": at,
        }
        self._dirty += 1
        self.flush(at=at)

    def forget(self, wallet: str) -> None:
        """Membership ended: the cursor obligation dies with it. A future
        re-track baselines fresh instead of inheriting this owner's span."""
        if self._rows.pop(str(wallet), None) is not None:
            self._dirty += 1
            self.flush()

    def flush(self, force: bool = False, at: float | None = None) -> bool:
        """Checkpoint if due (or forced). False = nothing written — either
        not due, or the write failed and the rows stay dirty for retry."""
        if not self._dirty and not force:
            return False
        at = time.time() if at is None else float(at)
        if (not force and self._dirty < self.flush_every_n
                and at - self._last_flush < self.flush_every_s):
            return False
        if len(self._rows) > self.max_rows:
            for wallet in sorted(
                    self._rows,
                    key=lambda w: self._rows[w]["updated_at"],
            )[:len(self._rows) - self.max_rows]:
                del self._rows[wallet]
        tmp = self.path + ".tmp"
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"v": 1, "wallets": self._rows}, fh,
                          separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except OSError:
            # frozen durable advancement: rows stay dirty, file keeps its
            # last good truth, the failure is visible
            self.failed_flushes += 1
            return False
        self._dirty = 0
        self._last_flush = at
        return True

    # ------------------------------------------------------------- reading

    def restore(self, wallet: str) -> dict | None:
        """The stored boundary for one wallet (dict copy), or None."""
        row = self._rows.get(str(wallet))
        return dict(row) if row else None

    def stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        oldest = min((row["updated_at"] for row in self._rows.values()),
                     default=None)
        return {"rows": len(self._rows), "dirty": self._dirty,
                "failed_flushes": self.failed_flushes,
                "oldest_age_s": (None if oldest is None
                                 else max(0.0, now - oldest))}
