"""KOL call-book: the X firehose's first real consumer.

Spec §4 (2026-07-08). Every gmgn_x tweet row that carries a Solana token
address is a CALL: (handle, mint, time). Each fresh call shadow-marks the
token (kind "kol-call", handle riding in the features), so the existing
15m/60m/240m checkpoint machinery scores what the token did AFTER the
call — measuring the KOL's price impact, not their wallet.

Aggregation ranks handles by hit rate into data/kol-book-x.json:
  free_pass — top-K handles whose calls reliably precede pumps
  fade      — handles whose calls reliably mark tops
Phase 1 is recording only; phase 2 (evidence-gated) turns these tiers
into per-handle scoring weights. You can't follow every KOL — the book
is rank-and-budget, same doctrine as the wave ranker.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time

BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
CALL_DEDUP_S = 6 * 3600      # one scored call per handle x mint per 6h
FRESH_CALL_S = 600           # only mark tweets newer than this (t0 honesty)
POLL_LIMIT = 500             # rows per poll — bounded reads, always
WAVE_WINDOW_S = 30 * 60      # x-wave: distinct handles inside this window
WAVE_MIN_HANDLES = 2         # nominate when this many name an unknown mint
WAVE_EMIT_DEDUP_S = 6 * 3600  # one nomination per mint per 6h
EXPORT_EVERY_S = 600.0
TOP_K = 20                   # the "free pass" budget
MIN_CALLS = 5                # below this a handle has no record, just luck
FADE_HIT60 = 0.15            # calls that mark tops
SCORED_TAIL_LINES = 8000     # persisted shadow evidence read per export


class KolBook:
    def __init__(self, db_path: str, data_dir: str):
        self.db_path = db_path
        self.out_path = os.path.join(data_dir, "kol-book-x.json")
        self.scored_path = os.path.join(data_dir, "shadow-scored.jsonl")
        self._con: sqlite3.Connection | None = None
        self._cursor_t = time.time()      # only NEW tweets; stale calls
                                          # would lie about t0
        self._seen: dict[tuple[str, str], float] = {}
        self._last_export = 0.0
        self.calls_marked = 0
        self.calls_seen = 0
        # x-wave discovery: mints the radar does NOT know yet, named by 2+
        # distinct handles inside WAVE_WINDOW_S, feed scanner._discover
        self._x_sightings: dict[str, dict[str, float]] = {}
        self._x_mentions: dict[str, int] = {}     # raw count (evidence only)
        self._wave_emitted: dict[str, float] = {}
        self._wave_ready: list[str] = []
        self.blocked = None       # app wires v2gate.reason (rug lineage)
        self.waves_blocked = 0
        self.on_call = None       # app wires MoonerFlag.note_handle

    def _note_wave(self, mint: str, handle: str, now: float,
                   known: bool = False, audit=None) -> None:
        d = self._x_sightings.setdefault(mint, {})
        d[handle] = now
        self._x_mentions[mint] = self._x_mentions.get(mint, 0) + 1
        cutoff = now - WAVE_WINDOW_S
        for h in [h for h, t in d.items() if t < cutoff]:
            del d[h]
        if len(self._x_sightings) > 3000:          # bound on spam storms
            stale = sorted(self._x_sightings,
                           key=lambda m: max(self._x_sightings[m].values(),
                                             default=0))[:1000]
            for m in stale:
                self._x_sightings.pop(m, None)
                self._x_mentions.pop(m, None)
        if (len(d) >= WAVE_MIN_HANDLES
                and now - self._wave_emitted.get(mint, 0.0)
                >= WAVE_EMIT_DEDUP_S):
            # correlate with our own records BEFORE nominating: a coin from
            # a known rugger's lineage being shilled on X is the trap, not
            # a signal — never spend a look on it (recorded for the ledger)
            block = self.blocked(mint) if self.blocked is not None else None
            if block:
                self.waves_blocked += 1
                if audit is not None:
                    audit.write("market", "x-wave", mint=mint,
                                decision="reject", reason="rug-lineage",
                                evidence={"lineage": block,
                                          "handles": sorted(d),
                                          "mentions":
                                          self._x_mentions.get(mint, 0)})
                return
            self._wave_emitted[mint] = now
            self._wave_ready.append(mint)
            if audit is not None:
                audit.write("market", "x-wave", mint=mint,
                            decision="nominate",
                            reason=f"{len(d)} handles",
                            evidence={"handles": sorted(d),
                                      "mentions":
                                      self._x_mentions.get(mint, 0),
                                      "known_to_radar": known})

    def wave_mints(self, limit: int = 10) -> list[str]:
        """Drain x-wave nominations for scanner._discover (source x-wave)."""
        out, self._wave_ready = (self._wave_ready[:max(1, limit)],
                                 self._wave_ready[max(1, limit):])
        return out

    def _db(self) -> sqlite3.Connection | None:
        if self._con is None:
            try:
                self._con = sqlite3.connect(
                    f"file:{self.db_path}?mode=ro", uri=True, timeout=2.0,
                    check_same_thread=False)
            except sqlite3.Error:
                return None
        return self._con

    # ------------------------------------------------------------ intake

    def poll(self, tokens: dict, shadow, audit=None,
             now: float | None = None) -> int:
        """One bounded pass over fresh gmgn_x rows -> kol-call marks."""
        now = now or time.time()
        con = self._db()
        if con is None:
            return 0
        try:
            rows = con.execute(
                "select t, payload_json from events "
                "where stage='gmgn_x' and t > ? and mint is not null "
                "order by t limit ?",
                (self._cursor_t, POLL_LIMIT)).fetchall()
        except sqlite3.Error:
            self._con = None            # reconnect next poll (rotation etc.)
            return 0
        marked = 0
        for t, payload in rows:
            self._cursor_t = max(self._cursor_t, float(t))
            try:
                row = json.loads(payload)
            except (TypeError, ValueError):
                continue
            mint = row.get("token_address") or ""
            handle = (row.get("screen_name") or "").strip().lstrip("@")
            if not handle or not BASE58_RE.match(mint):
                continue                # EVM addresses etc: not our chain
            self.calls_seen += 1
            if now - float(t) > FRESH_CALL_S:
                continue                # stale tweet: t0 would be a lie
            if self.on_call is not None:
                try:                    # mooner flag sees every fresh call,
                    self.on_call(mint, handle, now, tokens.get(mint))
                except Exception:
                    pass                # alerts never break the book
            key = (handle.lower(), mint)
            if now - self._seen.get(key, 0.0) < CALL_DEDUP_S:
                continue
            tok = tokens.get(mint)
            if tok is None or not tok.price_usd:
                # unknown or unpriced by the radar — that is exactly the
                # discovery gap: 90k X rows/day fed nothing. 2+ distinct
                # handles naming the same mint in 30min nominate it for a
                # look (rug-lineage-checked against our own records first).
                self._note_wave(mint, handle.lower(), now,
                                known=tok is not None, audit=audit)
                continue                # unpriced: never invent a price
            self._seen[key] = now
            # mark() returns the appended mark (None on dedupe/no-price).
            # Never infer success from len(shadow.marks): a full window
            # evicts one row per append, so the length stays flat — that
            # inference silently dropped every attribution for weeks.
            m = shadow.mark("kol-call", tok)
            if m is not None:
                m["f"]["kol"] = handle
                marked += 1
                self.calls_marked += 1
                if audit is not None:
                    audit.write("market", "kol-call", mint=mint,
                                decision="measure", reason=handle,
                                evidence={"tweet_t": float(t),
                                          "symbol": tok.symbol})
        if len(self._seen) > 5000:
            cutoff = now - CALL_DEDUP_S
            self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
        if now - self._last_export >= EXPORT_EVERY_S:
            self._last_export = now
            try:
                self.export(shadow, now)
            except OSError:
                pass                    # the book must never break the scan
        return marked

    # ------------------------------------------------------------ ranking

    def _scored_calls(self, shadow) -> list[dict]:
        """kol-call marks with a scored p60: RAM window + persisted tail."""
        out = [m for m in shadow.marks
               if m.get("kind") == "kol-call" and m.get("p60")]
        seen = {(m["f"].get("kol"), m["mint"], m["t0"]) for m in out}
        try:
            with open(self.scored_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - SCORED_TAIL_LINES * 200))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            lines = []
        for line in lines[-SCORED_TAIL_LINES:]:
            if '"kol-call"' not in line:
                continue
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if not m.get("p60"):
                continue
            key = (m.get("f", {}).get("kol"), m.get("mint"), m.get("t0"))
            if key not in seen:
                seen.add(key)
                out.append(m)
        return out

    def rank(self, shadow, now: float | None = None) -> dict:
        by_handle: dict[str, list[float]] = {}
        for m in self._scored_calls(shadow):
            handle = m.get("f", {}).get("kol")
            if handle and m.get("p0"):
                by_handle.setdefault(handle, []).append(m["p60"] / m["p0"])
        handles = []
        for h, xs in by_handle.items():
            rets = sorted((x - 1) * 100 for x in xs)
            handles.append({"handle": h, "n": len(xs),
                            "hit60": round(sum(1 for x in xs if x > 1)
                                           / len(xs), 3),
                            "med60_pct": round(rets[len(rets) // 2], 1)})
        handles.sort(key=lambda r: (-r["hit60"], -r["n"]))
        qualified = [h for h in handles if h["n"] >= MIN_CALLS]
        return {
            "generated_at": now or time.time(),
            "handles": handles,
            "free_pass": [h["handle"] for h in qualified[:TOP_K]
                          if h["hit60"] > FADE_HIT60],
            "fade": [h["handle"] for h in qualified
                     if h["hit60"] < FADE_HIT60],
            "calls_seen": self.calls_seen,
            "calls_marked": self.calls_marked,
        }

    def export(self, shadow, now: float | None = None) -> None:
        book = self.rank(shadow, now)
        tmp = self.out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(book, fh, indent=1)
        os.replace(tmp, self.out_path)
