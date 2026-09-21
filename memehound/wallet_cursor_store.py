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
- K5 (2026-09-10): each row also keeps the last ``recent_max`` processed
  signatures (``recent``). The tracker's seen-set was RAM only, so a
  restart replayed every WS-processed signature the poll cursor had not
  yet committed — duplicates. The window is restored into the tracker's
  seen-set at track() time and dropped once the cursor moves past it.
- P4 (2026-09-10): the window must cover the WS burst a wallet can push
  between two poll commits (burst guard 12/60 s x the poll interval —
  36 at the 180 s WS-live pace), so its default is 64 (was 32; 40 WS
  signatures left 8 duplicates) and the config refuses anything under
  the 25-row poll page. The tracker checkpoints the window at every WS
  batch boundary (queue drained), not only every 25 changes / 5 s.
- Cold attack A5 (2026-09-21): each row also keeps the signatures the
  wallet is still OWED (``owed``: a fetch that missed and waits for the
  poll's retry). They lived in RAM only, so a restart between the miss
  and the retry lost the swap for good. Bounded per wallet
  (``owed_max``); absent in older files = no obligation.
- Cold attack A4(c) (2026-09-21): a SECOND store on the same file (a
  passive command's tracker) used to rewrite the whole file from its own
  stale snapshot — the daemon's newer cursors and seen windows rolled
  back on disk. A flush that finds the file changed underneath it now
  merges from disk: the rows this instance touched since its last
  checkpoint win, every other row is taken from disk. The daemon (sole
  writer) never sees a foreign change and never merges.
"""
from __future__ import annotations

import json
import os
import time


class WalletCursorStore:
    def __init__(self, path: str, flush_every_s: float = 5.0,
                 flush_every_n: int = 25, max_rows: int = 4000,
                 recent_max: int = 64, owed_max: int = 64,
                 recent_hard_max: int = 5000):
        self.path = str(path)
        self.flush_every_s = max(0.0, float(flush_every_s))
        self.flush_every_n = max(1, int(flush_every_n))
        self.max_rows = max(1, int(max_rows))
        self.recent_max = max(0, int(recent_max))   # 0 = no seen window
        self.owed_max = max(0, int(owed_max))       # 0 = owed not kept
        # A-1: the between-commit growth bound (POLL_GAP_MAX)
        self.recent_hard_max = max(self.recent_max, int(recent_hard_max))
        self.failed_flushes = 0
        # A-3: one dict per file this store had to quarantine
        self.unreadable: list[dict] = []
        self.merges = 0                 # A4(c): flushes that found a
                                        # foreign write and merged
        self._rows: dict[str, dict] = {}
        self._dirty = 0
        self._last_flush = 0.0
        self._touched: set[str] = set()     # wallets changed since the
                                            # last checkpoint (ours win)
        self._disk_sig: tuple | None = None
        self._rows = self._read_rows()
        self._disk_sig = self._file_sig()

    # ------------------------------------------------------------- loading

    def _file_sig(self) -> tuple | None:
        """(inode, mtime_ns, size) of the file, or None when absent."""
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _read_rows(self) -> dict[str, dict]:
        rows: dict[str, dict] = {}
        if not os.path.exists(self.path):
            return rows                 # absent = fresh / operator reset
        try:
            with open(self.path, encoding="utf-8") as fh:
                payload = json.load(fh)
            if not isinstance(payload, dict):
                raise ValueError(
                    f"top-level {type(payload).__name__}, not an object")
        except (OSError, ValueError) as exc:
            self._quarantine(exc)
            return rows
        for wallet, row in (payload.get("wallets") or {}).items():
            if not isinstance(row, dict):
                continue
            sig = row.get("sig")
            recent = [s for s in (row.get("recent") or [])
                      if isinstance(s, str) and s][-self.recent_hard_max:] \
                if isinstance(row.get("recent"), list) else []
            owed = [s for s in (row.get("owed") or [])
                    if isinstance(s, str) and s][-self.owed_max:] \
                if isinstance(row.get("owed"), list) else []
            if not isinstance(wallet, str) or not wallet:
                continue
            if not isinstance(sig, str) or not sig:
                if not recent and not owed:
                    continue
                sig = None          # a seen window / owed list, no cursor
            try:
                rows[wallet] = {
                    "sig": sig,
                    "block_time": (None if row.get("block_time") is None
                                   else float(row["block_time"])),
                    "generation": (None if row.get("generation") is None
                                   else int(row["generation"])),
                    "updated_at": float(row.get("updated_at") or 0.0),
                    "recent": recent,
                    "owed": owed,
                }
            except (TypeError, ValueError):
                continue
        return rows

    def _quarantine(self, exc: Exception) -> None:
        """A-3: the file exists but cannot be read as this store's JSON.
        Move it aside (never overwrite the only copy of a damaged truth)
        and record what happened for the tracker's audit row. A file
        that cannot even be renamed is left where it is and recorded
        too; the next flush's atomic replace then takes its place."""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = None
        target = f"{self.path}.corrupt-{int(time.time())}"
        moved = None
        try:
            os.replace(self.path, target)
            moved = target
        except OSError:
            pass
        self.unreadable.append({
            "path": self.path, "quarantined": moved, "bytes": size,
            "error": repr(exc)[:160], "reason": "unreadable-file",
            "at": time.time()})

    def _merge_from_disk(self) -> None:
        """A4(c): the file changed since this instance last read or wrote
        it — another process owns rows in it. Take the file as the base
        and lay only OUR touched rows (and forgets) over it."""
        merged = self._read_rows()
        for wallet in self._touched:
            row = self._rows.get(wallet)
            if row is None:
                merged.pop(wallet, None)
            else:
                merged[wallet] = row
        self._rows = merged
        self.merges += 1

    # ------------------------------------------------------------- writing

    def note(self, wallet: str, sig: str, *, generation: int | None = None,
             block_time: float | None = None,
             at: float | None = None) -> None:
        """Record one poll-committed cursor boundary. Batched to disk."""
        if not wallet or not sig:
            return
        at = time.time() if at is None else float(at)
        previous = self._rows.get(str(wallet)) or {}
        # A-1: a committed cursor puts everything processed so far behind
        # it; the window shrinks back to its bounded tail (late WS
        # duplicates of just-committed rows are still caught)
        recent = list(previous.get("recent") or [])
        if self.recent_max:
            del recent[:-self.recent_max]
        self._rows[str(wallet)] = {
            "sig": str(sig),
            "block_time": (None if block_time is None
                           else float(block_time)),
            "generation": generation,
            "updated_at": at,
            "recent": recent,
            "owed": list(previous.get("owed") or []),
        }
        self._touched.add(str(wallet))
        self._dirty += 1
        self.flush(at=at)

    def note_seen(self, wallet: str, sig: str,
                  at: float | None = None) -> None:
        """K5: one processed signature joins the wallet's bounded seen
        window (newest last). Batched to disk like the cursor; a wallet
        without a cursor yet keeps a window-only row."""
        if not wallet or not sig or self.recent_max <= 0:
            return
        at = time.time() if at is None else float(at)
        row = self._rows.get(str(wallet))
        if row is None:
            row = self._rows[str(wallet)] = {
                "sig": None, "block_time": None, "generation": None,
                "updated_at": at, "recent": [], "owed": []}
        recent = row.setdefault("recent", [])
        if sig in recent:
            return
        recent.append(str(sig))
        # A-1: grows until the cursor commits (note); only the walker's
        # own span bound caps it here
        del recent[:-self.recent_hard_max]
        row["updated_at"] = at
        self._touched.add(str(wallet))
        self._dirty += 1
        self.flush(at=at)

    def note_owed(self, wallet: str, sig: str, owed: bool,
                  at: float | None = None) -> None:
        """A5: a fetch this wallet is owed joins (owed=True) or leaves
        (owed=False) the row's durable owed list, beside the cursor. A
        wallet without a cursor yet keeps an owed-only row. Batched to
        disk like the cursor; bounded by ``owed_max`` (oldest dropped)."""
        if not wallet or not sig or self.owed_max <= 0:
            return
        at = time.time() if at is None else float(at)
        row = self._rows.get(str(wallet))
        if row is None:
            if not owed:
                return
            row = self._rows[str(wallet)] = {
                "sig": None, "block_time": None, "generation": None,
                "updated_at": at, "recent": [], "owed": []}
        lst = row.setdefault("owed", [])
        if owed:
            if sig in lst:
                return
            lst.append(str(sig))
            del lst[:-self.owed_max]
        else:
            if sig not in lst:
                return
            lst.remove(sig)
        row["updated_at"] = at
        self._touched.add(str(wallet))
        self._dirty += 1
        self.flush(at=at)

    def forget(self, wallet: str) -> None:
        """Membership ended: the cursor obligation dies with it. A future
        re-track baselines fresh instead of inheriting this owner's span."""
        if self._rows.pop(str(wallet), None) is not None:
            self._touched.add(str(wallet))
            self._dirty += 1
            self.flush()

    def flush(self, force: bool = False, at: float | None = None,
              only_dirty: bool = False) -> bool:
        """Checkpoint if due (or forced). False = nothing written — either
        not due, or the write failed and the rows stay dirty for retry.
        ``only_dirty`` (P4): a forced checkpoint that skips the write when
        nothing changed — the WS batch-boundary flush."""
        if not self._dirty and (not force or only_dirty):
            return False
        at = time.time() if at is None else float(at)
        if (not force and self._dirty < self.flush_every_n
                and at - self._last_flush < self.flush_every_s):
            return False
        disk_sig = self._file_sig()
        if disk_sig is not None and disk_sig != self._disk_sig:
            # another writer changed the file (A4(c)); an ABSENT file is
            # not a foreign write — an operator reset — and is rewritten
            # from memory in full, as before
            self._merge_from_disk()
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
        self._disk_sig = self._file_sig()
        self._touched.clear()
        self._dirty = 0
        self._last_flush = at
        return True

    # ------------------------------------------------------------- reading

    def restore(self, wallet: str) -> dict | None:
        """The stored boundary for one wallet (dict copy), or None."""
        row = self._rows.get(str(wallet))
        if not row:
            return None
        out = dict(row)
        out["recent"] = list(row.get("recent") or [])
        out["owed"] = list(row.get("owed") or [])
        return out

    def stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else float(now)
        oldest = min((row["updated_at"] for row in self._rows.values()),
                     default=None)
        return {"rows": len(self._rows), "dirty": self._dirty,
                "failed_flushes": self.failed_flushes,
                "merges": self.merges,
                "oldest_age_s": (None if oldest is None
                                 else max(0.0, now - oldest))}
