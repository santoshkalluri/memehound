"""Bounded local completed-bar transport, independent of the display snapshot."""
from __future__ import annotations

import json
import os
from contextlib import ExitStack
from pathlib import Path

HANDOFF_FILE = 'fomo-second-bars.jsonl'
MAX_BYTES = 16_000_000
MAX_LINE = 4096
READ_BYTES = 4_000_000


class BarWriter:
    def __init__(self, directory, *, max_bytes=MAX_BYTES):
        self.path = Path(directory) / HANDOFF_FILE
        self.segment_bytes = max_bytes // 2
        self.errors = 0
        self.records = 0

    def append(self, rows):
        written = set()
        handle = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            size = self.path.stat().st_size if self.path.exists() else 0
            for row in rows:
                raw = (json.dumps(row, separators=(',', ':'), allow_nan=False)+'\n').encode()
                if len(raw) > min(MAX_LINE, self.segment_bytes):
                    self.errors += 1
                    continue
                if size + len(raw) > self.segment_bytes:
                    if handle is not None:
                        handle.close()
                        handle = None
                    os.replace(self.path, str(self.path)+'.1')
                    size = 0
                if handle is None:
                    handle = self.path.open('ab', buffering=0)
                if handle.write(raw) != len(raw):
                    raise OSError('incomplete bar append')
                size += len(raw)
                written.add((row['second'], row['mint']))
                self.records += 1
        except (OSError, ValueError, TypeError):
            self.errors += 1
        finally:
            if handle is not None:
                handle.close()
        return written


class BarReader:
    def __init__(self, directory):
        self.path = Path(directory) / HANDOFF_FILE
        self.offsets = {}
        self.last_inode = None
        self.errors = 0
        self.invalid = 0
        self.expired = 0
        self.overruns = 0
        self.backlog_bytes = 0
        self.seen = False
        self.rotation_retries = 0

    def read(self, now):
        """None means legacy producer; [] still means journal owns bar order."""
        for _ in range(3):
            try:
                with ExitStack() as stack:
                    segments = []
                    for path in (Path(str(self.path)+'.1'), self.path):
                        try:
                            handle = stack.enter_context(path.open('rb'))
                        except FileNotFoundError:
                            handle = None
                        segments.append((path, handle))
                    # Pin the ordered pair before advancing any cursor. A
                    # rename between opens must not put new bars ahead of old.
                    stable = True
                    for path, handle in segments:
                        try:
                            current = path.stat()
                        except FileNotFoundError:
                            stable &= handle is None
                            continue
                        if handle is None:
                            stable = False
                        else:
                            pinned = os.fstat(handle.fileno())
                            stable &= (current.st_dev, current.st_ino) == (pinned.st_dev, pinned.st_ino)
                    if stable:
                        return self._read_segments(segments, now)
                    self.rotation_retries += 1
            except OSError:
                self.errors += 1
                return []
        self.errors += 1
        return []

    def _read_segments(self, segments, now):
        rows, present = [], set()
        budget = READ_BYTES
        self.backlog_bytes = 0
        available = False
        current_inode = None
        for path, handle in segments:
            if handle is None:
                continue
            try:
                if handle is not None:
                    available = True
                    stat = os.fstat(handle.fileno())
                    inode = (stat.st_dev, stat.st_ino)
                    present.add(inode)
                    offset = self.offsets.get(inode, 0)
                    # Rotation can reuse the deleted segment's inode for the
                    # new current file. Its old offset belongs to that segment.
                    if path == self.path and inode != self.last_inode:
                        offset = 0
                    if offset > stat.st_size:
                        self.overruns += 1
                        offset = 0
                    handle.seek(offset)
                    while budget > 0:
                        raw = handle.readline(MAX_LINE+1)
                        if not raw:
                            break
                        if not raw.endswith(b'\n'):
                            if len(raw) <= MAX_LINE:
                                break  # a concurrent append is not a whole row yet
                            self.invalid += 1
                        else:
                            try:
                                row = json.loads(raw)
                                second = row.get('second') if isinstance(row, dict) else None
                                if type(second) is not int:
                                    raise ValueError('bar second')
                                if second >= int(now):
                                    # The producer can finish a bar after this
                                    # read's cutoff. Retry it without advancing
                                    # this cursor or consuming a newer segment.
                                    budget = 0
                                    break
                                if second < int(now)-120:
                                    self.expired += 1
                                else:
                                    rows.append(row)
                            except (ValueError, TypeError):
                                self.invalid += 1
                        offset = handle.tell()
                        budget -= len(raw)
                    self.offsets[inode] = offset
                    self.backlog_bytes += max(0, os.fstat(handle.fileno()).st_size-offset)
                    if path == self.path:
                        current_inode = inode
            except FileNotFoundError:
                continue
            except OSError:
                available = True
                self.errors += 1
                break  # do not deliver a newer segment past an unread one
        if available:
            self.seen = True
            if self.last_inode is not None and self.last_inode not in present:
                self.overruns += 1
            self.last_inode = current_inode or self.last_inode
            self.offsets = {k:v for k,v in self.offsets.items() if k in present}
            return rows
        if self.seen:
            self.errors += 1
            return []
        return None

    def health(self):
        return dict(read_errors=self.errors, invalid=self.invalid, expired=self.expired,
                    overruns=self.overruns, backlog_bytes=self.backlog_bytes,
                    rotation_retries=self.rotation_retries, max_bytes=MAX_BYTES)
