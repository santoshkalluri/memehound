"""Wave ranking + wave book: which narrative deserves the next scarce look.

Deterministic half of the agent lane's narrative loop (specs 2026-07-07).
The launch lane feeds every create's name-words in; rank() scores each
living wave by flood x traction x TG-confirmation x freshness and exports:

  data/waves.json              — current ranked waves (dashboard / debug)
  data/agents/wave-queue.jsonl — call requests for the (future) LLM runner:
                                 the top wave when it first crosses the bar,
                                 deduped per word for 12h

The WAVE BOOK (data/wave-book.json) maps word -> verdict written by the
LLM runner; lookup() is how marks/ghost/exits read it. Until the runner
ships the book is empty and lookup returns None — recorded-absent, never
invented. No RPC, no LLM, no hot-path work beyond dict upkeep.

ANSEM calibration (2026-07-07 corpus): 100-173 wave-words ignite daily at
low thresholds — ranking with a fixed call budget, not thresholds alone,
is what keeps the LLM affordable. ANSEM (918 launches/day, curve runners
in the first 6h, TG lanes firing) ranks #1 within ~2h of ignition.
"""
from __future__ import annotations

import json
import os
import time

MAX_WORDS = 500          # living waves tracked (stalest dropped past this)
MEMBERS_KEPT = 30        # member mints remembered per wave
CALL_BAR = 2.0           # queue a wave-call at/above this score
CALL_DEDUP_S = 12 * 3600
FRESH_S = 2 * 3600       # a wave's high-leverage window


class WaveBook:
    """word -> {verdict, confidence, until} written by the LLM runner."""

    def __init__(self, path: str):
        self.path = path
        self._map: dict = {}
        self._mtime = 0.0

    def lookup(self, word: str, now: float | None = None) -> dict | None:
        now = now or time.time()
        try:
            mtime = os.stat(self.path).st_mtime
            if mtime != self._mtime:
                with open(self.path, encoding="utf-8") as fh:
                    self._map = json.load(fh) or {}
                self._mtime = mtime
        except OSError:
            return None
        v = self._map.get(word)
        if v and float(v.get("until") or 0) > now:
            return v
        return None


class WaveRanker:
    def __init__(self, data_dir: str, say=None):
        self.say = say or (lambda *_: None)
        self.dir = data_dir
        self.queue_path = os.path.join(data_dir, "agents", "wave-queue.jsonl")
        self.out_path = os.path.join(data_dir, "waves.json")
        self.book = WaveBook(os.path.join(data_dir, "wave-book.json"))
        # word -> {n, first_t, last_t, mints: [..]}
        self.words: dict[str, dict] = {}
        self.queued_at: dict[str, float] = {}

    def note(self, words: list[str], mint: str, now: float | None = None):
        """One create's name-words. Called from the launch lane's intake."""
        now = now or time.time()
        for w in words:
            row = self.words.get(w)
            if row is None:
                row = self.words[w] = {"n": 0, "first_t": now, "last_t": now,
                                       "mints": []}
            row["n"] += 1
            row["last_t"] = now
            if len(row["mints"]) < MEMBERS_KEPT:
                row["mints"].append(mint)
        if len(self.words) > MAX_WORDS:
            for w in sorted(self.words, key=lambda k: self.words[k]["last_t"]
                            )[:MAX_WORDS // 5]:
                del self.words[w]

    def rank(self, launches: dict, hot: dict,
             now: float | None = None) -> list[dict]:
        """Score living waves. `launches` is the lane's mint->Launch map
        (traction evidence); `hot` is the Token Book hot export (TG
        confirmation). Writes waves.json + queues the top new crosser."""
        now = now or time.time()
        rows = []
        for w, d in self.words.items():
            if now - d["last_t"] > FRESH_S * 2 or d["n"] < 10:
                continue
            flood = min(d["n"] / 50.0, 2.0)
            traction = tg = 0.0
            for m in d["mints"]:
                l = launches.get(m)
                if l is not None and (getattr(l, "peak_sol", 0) >= 40
                                      or getattr(l, "marked", False)):
                    traction = 1.0
                if m in hot:
                    tg = 1.0
                if traction and tg:
                    break
            fresh = 1.0 if now - d["first_t"] < FRESH_S else 0.3
            score = round(flood * (1 + traction + tg) * fresh, 3)
            verdict = self.book.lookup(w, now)
            rows.append({"word": w, "score": score, "n": d["n"],
                         "traction": bool(traction), "tg": bool(tg),
                         "age_h": round((now - d["first_t"]) / 3600, 2),
                         "verdict": (verdict or {}).get("verdict"),
                         "members": d["mints"][:8]})
        rows.sort(key=lambda r: -r["score"])
        self._export(rows[:40], now)
        self._maybe_queue(rows, now)
        return rows

    # ------------------------------------------------------------ internals
    def _maybe_queue(self, rows: list[dict], now: float):
        for r in rows:
            if r["score"] < CALL_BAR:
                return                        # sorted: nothing further passes
            if now - self.queued_at.get(r["word"], 0) < CALL_DEDUP_S:
                continue
            if r["verdict"]:                  # book already has a live verdict
                continue
            self.queued_at[r["word"]] = now
            if len(self.queued_at) > MAX_WORDS:      # matches the word table
                for w in sorted(self.queued_at, key=self.queued_at.get
                                )[:MAX_WORDS // 5]:
                    del self.queued_at[w]
            os.makedirs(os.path.dirname(self.queue_path), exist_ok=True)
            self._rotate_queue(now)
            with open(self.queue_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t": now, **r}) + "\n")
            self.say(f"🌊 wave-call queued: '{r['word']}' score {r['score']} "
                     f"(n={r['n']}, traction={r['traction']}, tg={r['tg']})")
            return                            # one call request per rank pass

    def _rotate_queue(self, now: float):
        """Keep only fresh requests in the queue file — the runner reads it
        whole per invocation, and stale ignitions aren't worth judging."""
        try:
            if os.path.getsize(self.queue_path) < 64 * 1024:
                return
            keep = []
            with open(self.queue_path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        if now - float(json.loads(line).get("t") or 0) < 86400:
                            keep.append(line)
                    except ValueError:
                        continue
            tmp = self.queue_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(keep[-200:])
            os.replace(tmp, self.queue_path)
        except OSError:
            pass

    def _export(self, rows: list[dict], now: float):
        tmp = self.out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"t": now, "waves": rows}, fh)
        os.replace(tmp, self.out_path)
