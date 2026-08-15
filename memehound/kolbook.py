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
import statistics
import time

from .shadow_outcomes import DEAD, PRICED, valid_dead_provenance, valid_price

BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
CALL_DEDUP_S = 6 * 3600      # one scored call per handle x mint per 6h
FRESH_CALL_S = 600           # only mark tweets newer than this (t0 honesty)
POLL_LIMIT = 500             # rows per poll — bounded reads, always
WAVE_WINDOW_S = 30 * 60      # x-wave: distinct handles inside this window
WAVE_MIN_HANDLES = 2         # nominate when this many name an unknown mint
WAVE_EMIT_DEDUP_S = 6 * 3600  # one nomination per mint per 6h
EXPORT_EVERY_S = 600.0
XFIRST_LOG = "x-first-log.jsonl"     # durable nominations: the once-ever set
XFIRST_SPENT = "x-first-spent.json"  # restart-proof day-cap counter
XFIRST_WINDOW_S = 24 * 3600          # a nomination stamps entries this long
XFIRST_VERDICT_DAYS = 3              # rebuild clock (v2): 3-day readout
XFIRST_REBUILD = 2                   # clock generation; bump = restart clock
TOP_K = 20                   # the "free pass" budget
MIN_CALLS = 5                # below this a handle has no record, just luck
FREE_PASS_LIFT = 1.5         # free pass: hit60 >= lift x the measured base
                             # AND a positive median 60m return. The old
                             # fixed bar (0.15) sat BELOW the honest base
                             # rate, so below-average handles earned passes
                             # while every pass lost money at 60m (audit
                             # D0b: tiers came out inverted).
CLEAN_T0 = 1786233600.0      # 2026-08-09 00:00 UTC. The zero-writing fill
                             # path died 08-09 (audit D0a); before the cut
                             # 61% of rows are unverified zeros, so a rate
                             # read across them is survivorship-shaped no
                             # matter how the zeros are labeled. Tiers are
                             # graded on the clean window only.


def honest_x60(mark: dict) -> float | None:
    """The 60-minute multiple under the zero≠death label rules.

    PRICED -> p60/p0; DEAD with verified router provenance -> 0.0 (a real
    death is a real miss); an unverified zero, a pending or unknown
    checkpoint, or a missing/invalid p0 -> None (no observation — the old
    truthiness test silently conflated all of these with death).

    Read-only on purpose: RAM marks belong to the live checkpoint
    machinery, so this never normalizes/mutates the row it grades.
    """
    p0 = valid_price(mark.get("p0"))
    if p0 is None:
        return None
    outcomes = mark.get("outcomes")
    meta = outcomes.get("p60") if isinstance(outcomes, dict) else None
    if isinstance(meta, dict) and meta.get("status"):
        status = meta.get("status")
        if status == DEAD:
            if valid_dead_provenance(meta.get("source"), meta.get("reason")):
                return 0.0
            return None                 # zero != death without provenance
        if status != PRICED:
            return None                 # pending/unknown: not an outcome
    p60 = valid_price(mark.get("p60"))
    if p60 is None:
        return None                     # legacy zero/missing: no observation
    return p60 / p0


class KolBook:
    def __init__(self, db_path: str, data_dir: str):
        self.db_path = db_path
        self.out_path = os.path.join(data_dir, "kol-book-x.json")
        self.scored_path = os.path.join(data_dir, "shadow-scored.jsonl")
        self._con: sqlite3.Connection | None = None
        self._cursor_t = time.time()      # only NEW tweets; stale calls
                                          # would lie about t0
        # honest grading state: byte cursor + first-call-per-(handle,mint)
        # book over the WHOLE scored file (audit D0c: the old export
        # seeked back a guessed 1.6MB and graded tiers on 1.9% of it)
        self._scored_pos = 0
        self._scored_book: dict[tuple[str, str], dict] = {}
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
        self.on_mention = None    # app wires XHeat.note — the x_heat
                                  # evidence field rides this book's parse
                                  # (one reader of the gmgn_x rows)
        # x-first (experiment 5 REBUILD 2026-08-14, verdict = start + 3d):
        # ONE fresh call on a mint no tracked wallet has printed and the
        # radar doesn't hold yet forces ONE full look — CATE's X layer led
        # every other signal by 2h18m and nothing looked. Gates judge
        # normally; the stamp is the experiment. v1 kept ALL of this in
        # RAM (accounting audit B2b): every restart refunded the day cap
        # (observed 40-180 looks/day against 20) and the stamps lived on
        # evictable entry cards (228/228 entries read x_first null). v2:
        # the once-ever set and every nomination live in
        # data/x-first-log.jsonl (fsync'd appends), the day counter in
        # data/x-first-spent.json (governor, not meter — house rule), and
        # the entry stamp rides LEDGER rows via trader open/close.
        self.x_first_per_day = 0  # app wires cfg.mooner.x_first_per_day
        self.wallet_seen = None   # app wires a trader hold-flow lookup
        self.x_first_started = os.path.join(data_dir, "x-first-started.json")
        self.x_first_log = os.path.join(data_dir, XFIRST_LOG)
        self.x_first_spent = os.path.join(data_dir, XFIRST_SPENT)
        self._xfirst_meta: dict[str, dict] = {}      # once-ever, replayed
        self._xfirst_ready: list[str] = []
        self._xfirst_pending: dict[str, float] = {}  # awaiting a priced look
        self._xfirst_day = ""
        self._xfirst_today = 0
        self._load_x_first()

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

    # ------------------------------------------------- x-first (exp 5)

    @staticmethod
    def _xfirst_day_key(now: float) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(now))

    def _load_x_first(self) -> None:
        """Replay the durable book at construction: the once-ever dedupe
        set, the examined flags and the day spend all survive a kill -9.
        Un-examined nominations still inside the stamp window re-enter the
        ready queue — a crash between nomination and the forced look never
        loses the look."""
        try:
            with open(self.x_first_log, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue        # a torn tail line never poisons boot
                    if not isinstance(row, dict):
                        continue
                    mint = str(row.get("mint") or "")
                    if not mint:
                        continue
                    ev = row.get("event")
                    if ev == "nominate":
                        self._xfirst_meta[mint] = {
                            "handle": str(row.get("handle") or ""),
                            "t": float(row.get("t") or 0.0),
                            "noted_at": float(row.get("noted_at") or 0.0),
                            "done": False}
                    elif ev in ("examined", "expired") \
                            and mint in self._xfirst_meta:
                        self._xfirst_meta[mint]["done"] = True
        except OSError:
            pass                        # no log yet: fresh book
        now = time.time()
        self._xfirst_pending = {
            m: meta["noted_at"] for m, meta in self._xfirst_meta.items()
            if not meta.get("done")
            and now - meta.get("noted_at", 0.0) <= XFIRST_WINDOW_S}
        self._xfirst_ready = sorted(self._xfirst_pending,
                                    key=self._xfirst_pending.get)
        book = self._read_x_first_spent(now)
        self._xfirst_day, self._xfirst_today = book["day"], book["spent"]

    def _read_x_first_spent(self, now: float) -> dict:
        """Today's spend, straight from disk — a restart never refunds the
        day (governor doctrine, gradegovernor shape). Any other day on
        disk reads as a fresh zero book."""
        try:
            with open(self.x_first_spent, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict) and d.get("day") == \
                    self._xfirst_day_key(now):
                return {"day": d["day"],
                        "spent": max(0, int(d.get("spent") or 0))}
        except (OSError, ValueError, TypeError):
            pass
        return {"day": self._xfirst_day_key(now), "spent": 0}

    def _write_x_first_spent(self) -> None:
        try:
            tmp = self.x_first_spent + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"day": self._xfirst_day,
                           "spent": self._xfirst_today}, fh)
            os.replace(tmp, self.x_first_spent)
        except OSError:
            pass                        # never break the scan loop

    def _append_x_first(self, row: dict) -> None:
        """Fsync'd append (the ear-writer shape): the row is on disk before
        anything acts on it, so no crash can un-happen a nomination."""
        try:
            with open(self.x_first_log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            pass                        # never break the scan loop

    def arm_x_first(self) -> None:
        """Deploy clock. The v2 rebuild restarts the clock exactly ONCE: a
        v1-shape file (no rebuild stamp) is rewritten because v1's stamps
        were RAM-only and all null — its clock measured nothing. The
        verdict is PINNED: started_at + 3 days, on the file and in the
        brief's experiment line."""
        try:
            try:
                with open(self.x_first_started, encoding="utf-8") as fh:
                    cur = json.load(fh)
            except (OSError, ValueError):
                cur = None
            if isinstance(cur, dict) and \
                    int(cur.get("rebuild") or 0) >= XFIRST_REBUILD:
                return                  # v2 clock already running: keep t0
            now = time.time()
            tmp = self.x_first_started + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"experiment": "x-first",
                           "rebuild": XFIRST_REBUILD,
                           "started_at": now,
                           "verdict_days": XFIRST_VERDICT_DAYS,
                           "verdict_date": time.strftime(
                               "%Y-%m-%d", time.localtime(
                                   now + XFIRST_VERDICT_DAYS * 86400))}, fh)
            os.replace(tmp, self.x_first_started)
        except OSError:
            pass

    def x_first_status(self) -> str:
        """One boot line proving the wiring is armed (deploy verification:
        grep the boot log for 'x-first armed')."""
        verdict = ""
        try:
            with open(self.x_first_started, encoding="utf-8") as fh:
                verdict = str(json.load(fh).get("verdict_date") or "")
        except (OSError, ValueError):
            pass
        return (f"x-first armed: cap {self.x_first_per_day}/day "
                f"(spent {self._xfirst_today} today), "
                f"{len(self._xfirst_meta)} mints in the once-ever book, "
                f"{len(self._xfirst_pending)} awaiting a look, "
                f"verdict {verdict or '?'}")

    def _note_x_first(self, mint: str, handle: str, tweet_t: float,
                      now: float, audit=None) -> None:
        if self.x_first_per_day <= 0:
            return                      # knob 0 = experiment dark (legacy)
        day = self._xfirst_day_key(now)
        if day != self._xfirst_day:
            self._xfirst_day, self._xfirst_today = day, 0
        if mint in self._xfirst_meta:   # one forced look per mint, EVER —
            return                      # the durable set, not a RAM cache
        if self._xfirst_today >= self.x_first_per_day:
            return                      # spam-wave guard: capped looks/day
        if self.wallet_seen is not None:
            try:
                if self.wallet_seen(mint):
                    return              # a tracked wallet printed first —
            except Exception:           # that's the ordinary discovery path
                return                  # unknown wallet state: don't force
        block = self.blocked(mint) if self.blocked is not None else None
        if block:
            return                      # rug lineage never earns a look
        self._xfirst_meta[mint] = {"handle": handle, "t": tweet_t,
                                   "noted_at": now, "done": False}
        self._xfirst_pending[mint] = now
        self._xfirst_ready.append(mint)
        self._xfirst_today += 1
        self._write_x_first_spent()     # spend on disk BEFORE the look
        self._append_x_first({"event": "nominate", "mint": mint,
                              "handle": handle, "t": tweet_t,
                              "noted_at": now, "day": day,
                              "spent": self._xfirst_today})
        if audit is not None:
            audit.write("market", "x-first", mint=mint,
                        decision="nominate", reason=handle,
                        evidence={"tweet_t": tweet_t,
                                  "min_ago": round((now - tweet_t) / 60, 1),
                                  "today": self._xfirst_today})

    def _sweep_x_first(self, tokens: dict, shadow, now: float,
                       audit=None) -> None:
        """Forced-look outcomes for coins that never became entries: the
        FIRST time a nominated mint shows up priced, one shadow mark (kind
        "x-first") records the examination — the existing checkpoint
        machinery scores p60/p240, so the 3-day readout judges examined-
        but-not-bought coins too. Durable: examined/expired rows replay at
        boot, so a restart never double-marks and never forgets."""
        if not self._xfirst_pending:
            return
        for mint in list(self._xfirst_pending):
            noted = self._xfirst_pending[mint]
            meta = self._xfirst_meta.get(mint) or {}
            if now - noted > XFIRST_WINDOW_S:
                del self._xfirst_pending[mint]
                meta["done"] = True     # never priced inside the window —
                self._append_x_first({  # a durable outcome, not silence
                    "event": "expired", "mint": mint, "noted_at": noted,
                    "at": now})
                continue
            tok = tokens.get(mint)
            if tok is None or not getattr(tok, "price_usd", 0.0):
                continue                # not priced yet: keep waiting
            m = shadow.mark(
                "x-first", tok,
                extra={"kol": meta.get("handle") or "", "x_first": True,
                       "x_first_min": round(
                           (now - float(meta.get("t") or noted)) / 60, 1)})
            del self._xfirst_pending[mint]
            meta["done"] = True
            self._append_x_first({"event": "examined", "mint": mint,
                                  "at": now, "marked": bool(m)})
            if audit is not None:
                audit.write("market", "x-first", mint=mint,
                            decision="examined",
                            reason=meta.get("handle") or "",
                            evidence={"marked": bool(m),
                                      "p0": tok.price_usd})

    def x_first_mints(self, limit: int = 10) -> list[str]:
        """Drain forced-look nominations for scanner (source x-first)."""
        out, self._xfirst_ready = (self._xfirst_ready[:max(1, limit)],
                                   self._xfirst_ready[max(1, limit):])
        return out

    def x_first_state(self, mint: str) -> dict | None:
        """Stamp payload for evidence/marks/LEDGER rows; None = not an
        x-first coin (or a nomination gone stale — a stamp landing days
        after the tweet would be a lie about causality)."""
        meta = self._xfirst_meta.get(mint)
        if not meta:
            return None
        now = time.time()
        if now - float(meta.get("noted_at") or 0.0) > XFIRST_WINDOW_S:
            return None
        return {"x_first": True, "handle": meta["handle"],
                "min_ago": round((now - meta["t"]) / 60, 1)}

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
        # exp 5: score pending forced looks FIRST — the sweep depends on
        # the radar's tokens, never on this poll's db handle
        self._sweep_x_first(tokens, shadow, now, audit=audit)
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
            if self.on_mention is not None:
                try:                    # x_heat window: every CA row counts
                    self.on_mention(mint, handle.lower(), float(t))
                except Exception:
                    pass                # a stamp never breaks the book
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
                if tok is None:
                    # exp 5: X spoke and NO tracked wallet has printed —
                    # force one look now instead of waiting for a 2nd
                    # handle (CATE regression: X led by 2h18m, radar slept)
                    self._note_x_first(mint, handle.lower(), float(t), now,
                                       audit=audit)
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
                xf = self._xfirst_meta.get(mint)
                if xf:                  # exp 5 join key on the scored mark
                    m["f"]["x_first"] = True
                    m["f"]["x_first_min"] = round((now - xf["t"]) / 60, 1)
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

    @staticmethod
    def _note_scored(book: dict, mark: dict) -> None:
        """Fold one kol-call mark into a first-call-per-(handle,mint) book.

        One observation per handle x mint (audit D0a: re-calls of the same
        coin are the same campaign, not fresh evidence); the earliest call
        owns the pair, and a re-export of the same mark (same t0, fuller
        checkpoints) refreshes its outcome.
        """
        f = mark.get("f")
        handle = (f or {}).get("kol")
        mint, t0 = mark.get("mint"), mark.get("t0")
        if not handle or not mint or not t0:
            return
        key = (str(handle).lower(), mint)
        cur = book.get(key)
        if cur is not None and float(t0) > cur["t0"]:
            return
        book[key] = {"t0": float(t0), "x60": honest_x60(mark)}

    def _read_scored_file(self) -> None:
        """Fold every NEW line of the scored file into the grading book.

        The whole file counts: the old code seeked back SCORED_TAIL_LINES
        * 200 assumed-bytes-per-line where real lines run ~740 bytes, so
        tiers were graded on ~1.9% of the evidence and flipped on window
        drift alone (audit D0c). The byte cursor makes the full read
        incremental — one streaming pass at boot, pennies afterwards. A
        shrunken file (rotation/truncation) resets the book and re-reads.
        """
        try:
            size = os.path.getsize(self.scored_path)
        except OSError:
            return                      # no file yet: RAM marks still grade
        if size < self._scored_pos:
            self._scored_pos, self._scored_book = 0, {}
        if size == self._scored_pos:
            return
        try:
            with open(self.scored_path, "rb") as fh:
                fh.seek(self._scored_pos)
                for line in fh:
                    if not line.endswith(b"\n"):
                        break           # torn tail: next pass finishes it
                    self._scored_pos += len(line)
                    if b'"kol-call"' not in line:
                        continue
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(m, dict) and m.get("kind") == "kol-call":
                        self._note_scored(self._scored_book, m)
        except OSError:
            return

    def rank(self, shadow, now: float | None = None) -> dict:
        """Tiers from the honest scores, clean window only (record/evidence
        only — nothing reads these back into trading). free_pass must beat
        the measured base rate by FREE_PASS_LIFT *and* carry a positive
        median 60m return; fade is any qualified handle below the base —
        following it does worse than following a random call."""
        self._read_scored_file()
        calls = dict(self._scored_book)
        for m in shadow.marks:          # RAM window: newest, maybe unexported
            if isinstance(m, dict) and m.get("kind") == "kol-call":
                self._note_scored(calls, m)
        by_handle: dict[str, list[float]] = {}
        dropped = 0
        for (handle, _mint), rec in calls.items():
            if rec["t0"] < CLEAN_T0:
                continue                # pre-clean rows: survivorship-shaped
            if rec["x60"] is None:
                dropped += 1            # no honest 60m observation (yet)
                continue
            by_handle.setdefault(handle, []).append(rec["x60"])
        scored = sum(len(xs) for xs in by_handle.values())
        hits = sum(1 for xs in by_handle.values() for x in xs if x > 1)
        base = (hits / scored) if scored else 0.0
        handles = []
        for h, xs in by_handle.items():
            rets = [(x - 1) * 100 for x in xs]
            handles.append({"handle": h, "n": len(xs),
                            "hit60": round(sum(1 for x in xs if x > 1)
                                           / len(xs), 3),
                            "med60_pct": round(statistics.median(rets), 1)})
        handles.sort(key=lambda r: (r["n"] < MIN_CALLS, -r["hit60"],
                                    -r["n"]))
        qualified = [h for h in handles if h["n"] >= MIN_CALLS]
        free_pass = [h["handle"] for h in qualified
                     if scored and h["hit60"] >= FREE_PASS_LIFT * base
                     and h["med60_pct"] > 0.0][:TOP_K]
        return {
            "generated_at": now or time.time(),
            "window_start": CLEAN_T0,
            "labels": "priced->p60/p0; verified dead->0x; "
                      "unverified zero/pending->no observation; "
                      "first call per handle x mint; whole scored file",
            "base_hit60": round(base, 3),
            "scored_calls": scored,
            "unscored_calls": dropped,
            "handles": handles,
            "free_pass": free_pass,
            "fade": [h["handle"] for h in qualified
                     if scored and h["hit60"] < base],
            "calls_seen": self.calls_seen,
            "calls_marked": self.calls_marked,
        }

    def export(self, shadow, now: float | None = None) -> None:
        book = self.rank(shadow, now)
        tmp = self.out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(book, fh, indent=1)
        os.replace(tmp, self.out_path)
