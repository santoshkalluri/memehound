"""The spine: dedup with sightings, journal/replay, fan-out, latency league.

Overlap is a feature (§2): every sighting is recorded, only the first fans
out. The journal is the replay substrate — Books must be reconstructible
from it byte-identically (battle-test protocol, §10).
"""
from __future__ import annotations

import os
from collections import OrderedDict

from .contract import Event


class Spine:
    def __init__(self, journal_path: str | None = None,
                 bucket_s: float = 2.0, max_keys: int = 200_000):
        self.bucket_s = bucket_s
        self.max_keys = max_keys
        self.journal_path = journal_path
        self._journal = None
        # dedup_key -> [(source, observed_at), ...] — insertion ordered
        self.sightings: OrderedDict[tuple, list] = OrderedDict()
        self.subscribers: list = []          # callables(event)
        # (source, kind) -> {"n", "lag_total", "firsts", "echo_lag_total", "echoes"}
        self.latency: dict[tuple, dict] = {}
        self.ingested = 0
        self.evicted = 0
        self.subscriber_errors = 0

    # -- wiring -------------------------------------------------------------
    def subscribe(self, fn) -> None:
        self.subscribers.append(fn)

    # -- ingest -------------------------------------------------------------
    def ingest(self, ev: Event) -> bool:
        """Record the sighting; journal it; fan out only first sightings.
        Returns True when this event was the first sighting of its key."""
        self.ingested += 1
        key = ev.dedup_key(self.bucket_s)
        seen = self.sightings.get(key)
        first = seen is None
        if first:
            self.sightings[key] = [(ev.source, ev.observed_at)]
            self.sightings.move_to_end(key)
            if len(self.sightings) > self.max_keys:
                self.sightings.popitem(last=False)
                self.evicted += 1
        else:
            seen.append((ev.source, ev.observed_at))

        self._note_latency(ev, key, first)
        self._journal_write(ev)

        if first:
            for fn in list(self.subscribers):
                try:
                    fn(ev)
                except Exception:
                    # one bad subscriber never blocks the pipe (§7)
                    self.subscriber_errors += 1
        return first

    # -- latency league (§2) --------------------------------------------------
    def _note_latency(self, ev: Event, key: tuple, first: bool) -> None:
        row = self.latency.setdefault((ev.source, ev.kind), {
            "n": 0, "firsts": 0, "lag_total": 0.0,
            "echoes": 0, "echo_lag_total": 0.0})
        row["n"] += 1
        if first:
            row["firsts"] += 1
            if ev.lag_s is not None:
                row["lag_total"] += ev.lag_s
        else:
            first_ts = self.sightings[key][0][1]
            row["echoes"] += 1
            row["echo_lag_total"] += max(0.0, ev.observed_at - first_ts)

    def league_table(self) -> list[dict]:
        """Per (source, kind): who sees things first, and how far behind the
        winner the echoes arrive. The ear-pruning evidence (§2)."""
        out = []
        for (source, kind), r in sorted(self.latency.items()):
            out.append({
                "source": source, "kind": kind, "events": r["n"],
                "firsts": r["firsts"],
                "avg_source_lag_s": round(r["lag_total"] / r["firsts"], 2)
                if r["firsts"] and r["lag_total"] else None,
                "avg_echo_lag_s": round(r["echo_lag_total"] / r["echoes"], 2)
                if r["echoes"] else None,
            })
        return out

    def sighting_sources(self, ev: Event) -> list[str]:
        """Distinct sources that saw this event's key (source-overlap input)."""
        key = ev.dedup_key(self.bucket_s)
        return sorted({s for s, _ in self.sightings.get(key, [])})

    # -- journal / replay ------------------------------------------------------
    def _journal_write(self, ev: Event) -> None:
        if not self.journal_path:
            return
        if self._journal is None:
            os.makedirs(os.path.dirname(self.journal_path) or ".", exist_ok=True)
            self._journal = open(self.journal_path, "a", encoding="utf-8")
        self._journal.write(ev.to_json() + "\n")
        self._journal.flush()

    def close(self) -> None:
        if self._journal is not None:
            self._journal.close()
            self._journal = None

    @staticmethod
    def replay(journal_path: str):
        """Yield events from a journal. Tolerates a torn final line (crash)."""
        with open(journal_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield Event.from_json(line)
                except Exception:
                    continue  # torn tail write from a crash — skip, keep going

    def stats(self) -> dict:
        return {"ingested": self.ingested, "keys": len(self.sightings),
                "evicted": self.evicted,
                "subscriber_errors": self.subscriber_errors}
