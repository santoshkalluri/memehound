"""V1 shadow bridge: the first ear (§10 soak stage).

Tails v1's decisions.jsonl and launches.jsonl into the v2 spine and Token
Book. Read-only on every v1 file; state lives in data/v2/ only. Survives
daily rotation (inode change / truncation => reread from zero; the dedup
spine makes rereads harmless) and resumes from a cursor after restart.

Usage:
    .venv/bin/python -m v2.bridge --data data --state data/v2 --once
    .venv/bin/python -m v2.bridge --data data --state data/v2   # loop mode
"""
from __future__ import annotations

import argparse
import json
import os
import time

from .contract import Event, make_fields
from .spine import Spine
from .tokenbook import TokenBook

SNAPSHOT_EVERY_S = 60.0
TICK_EVERY_S = 300.0


class Tail:
    """Cursor-tracked line tailer. Rotation-aware: a new inode or a file
    shorter than our offset means the file was rotated/truncated — reread
    from zero and let spine dedup absorb the overlap."""

    def __init__(self, path: str, state: dict):
        self.path = path
        self.state = state  # {"inode": int, "offset": int}

    def read_new(self):
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return
        if st.st_ino != self.state.get("inode") or st.st_size < self.state.get("offset", 0):
            self.state["inode"] = st.st_ino
            self.state["offset"] = 0
        if st.st_size == self.state.get("offset", 0):
            return
        with open(self.path, encoding="utf-8", errors="replace") as fh:
            fh.seek(self.state.get("offset", 0))
            while True:
                line = fh.readline()
                if not line:
                    break
                if not line.endswith("\n"):
                    break  # torn tail mid-append; retry next pass
                self.state["offset"] = fh.tell()
                line = line.strip()
                if line:
                    yield line


# -- v1 row -> spine event mapping -----------------------------------------------

def decision_to_event(line: str) -> Event | None:
    try:
        d = json.loads(line)
    except Exception:
        return None
    mint = d.get("mint") or (d.get("evidence") or {}).get("mint")
    if not mint:
        return None
    ts = d.get("ts") or d.get("t") or time.time()
    ev_fields = {}
    evidence = d.get("evidence") or {}
    for k in ("score", "safety", "momentum", "liq", "liquidity_usd",
              "price_usd", "tape_organic"):
        v = d.get(k, evidence.get(k))
        if v is not None:
            ev_fields[k] = v
    kind = d.get("kind") or d.get("stage") or "decision"
    return Event(kind=f"v1:{kind}", source="v1_decisions",
                 observed_at=float(ts), source_time=float(ts), mint=mint,
                 fields=make_fields("v1_decisions", seen_at=float(ts), **ev_fields),
                 payload={"decision": d.get("decision") or d.get("verdict"),
                          "reason": d.get("reason")})


def launch_to_event(line: str) -> Event | None:
    try:
        d = json.loads(line)
    except Exception:
        return None
    mint = d.get("mint")
    if not mint:
        return None
    ts = d.get("t") or d.get("t0") or d.get("ts") or time.time()
    ev_fields = {}
    for k in ("dev_buy", "peak_sol", "raised", "smart", "insiders",
              "snipers", "sniper_held_pct", "wave", "sym"):
        if d.get(k) is not None:
            ev_fields[k] = d[k]
    return Event(kind="v1:launch", source="v1_launch",
                 observed_at=float(ts), source_time=float(ts), mint=mint,
                 fields=make_fields("v1_launch", seen_at=float(ts), **ev_fields),
                 payload={"outcome": d.get("outcome"),
                          "creator": d.get("creator")})


class Bridge:
    def __init__(self, data_dir: str, state_dir: str):
        self.data_dir = data_dir
        self.state_dir = state_dir
        os.makedirs(state_dir, exist_ok=True)
        self.cursor_path = os.path.join(state_dir, "bridge-cursor.json")
        self.book_path = os.path.join(state_dir, "tokenbook.jsonl")
        self.cursors = self._load_cursors()
        self.tails = {
            "decisions": (Tail(os.path.join(data_dir, "decisions.jsonl"),
                               self.cursors.setdefault("decisions", {})),
                          decision_to_event),
            "launches": (Tail(os.path.join(data_dir, "launches.jsonl"),
                              self.cursors.setdefault("launches", {})),
                         launch_to_event),
        }
        self.spine = Spine()          # v1 files ARE the journal; no second copy
        self.book = TokenBook.load(self.book_path)
        self.spine.subscribe(self.book.on_event)
        self._last_snapshot = 0.0
        self._last_tick = 0.0

    def _load_cursors(self) -> dict:
        try:
            with open(self.cursor_path, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return {}

    def _save_cursors(self) -> None:
        tmp = self.cursor_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.cursors, fh)
        os.replace(tmp, self.cursor_path)

    def drain_once(self) -> int:
        n = 0
        for tail, to_event in self.tails.values():
            for line in tail.read_new():
                ev = to_event(line)
                if ev is not None:
                    self.spine.ingest(ev)
                    n += 1
        now = time.time()
        if now - self._last_tick > TICK_EVERY_S:
            self.book.tick(now)
            self._last_tick = now
        if now - self._last_snapshot > SNAPSHOT_EVERY_S:
            self.book.save(self.book_path)
            self._save_cursors()
            self._last_snapshot = now
        return n

    def run(self, interval_s: float = 5.0, once: bool = False) -> None:
        while True:
            n = self.drain_once()
            if once:
                self.book.tick(time.time())
                self.book.save(self.book_path)
                self._save_cursors()
                print(json.dumps({"ingested_rows": n,
                                  "book": self.book.stats(),
                                  "spine": self.spine.stats()}, indent=1))
                return
            time.sleep(interval_s)


def main() -> None:
    ap = argparse.ArgumentParser(description="memehound v2 shadow bridge")
    ap.add_argument("--data", default="data")
    ap.add_argument("--state", default="data/v2")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    Bridge(args.data, args.state).run(interval_s=args.interval, once=args.once)


if __name__ == "__main__":
    main()
