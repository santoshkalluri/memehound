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
import math
import os
import re
import sqlite3
import statistics
import time
from collections import deque

from .shadow_outcomes import DEAD, PRICED, valid_dead_provenance, valid_price

BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
CALL_DEDUP_S = 6 * 3600      # one scored call per handle x mint per 6h
FRESH_CALL_S = 600           # only mark tweets newer than this (t0 honesty)
POLL_LIMIT = 500             # rows per poll — bounded reads, always
WAVE_WINDOW_S = 30 * 60      # x-wave: distinct handles inside this window
WAVE_MIN_HANDLES = 2         # nominate when this many name an unknown mint
WAVE_EMIT_DEDUP_S = 6 * 3600  # one nomination per mint per 6h
WAVE_QUEUE = "x-wave-queue.json"     # undrained waves survive a restart
EXPORT_EVERY_S = 600.0
XFIRST_LOG = "x-first-log.jsonl"     # durable nominations: the once-ever set
XFIRST_SPENT = "x-first-spent.json"  # restart-proof day-cap counter
XFIRST_WINDOW_S = 24 * 3600          # a nomination stamps entries this long
XFIRST_VERDICT_DAYS = 3              # rebuild clock (v2): 3-day readout
XFIRST_REBUILD = 2                   # clock generation; bump = restart clock
# cross-chain attention (2026-09-05, the PONS lesson): record-only alert
# for loud non-Solana names the hands cannot act on. State = cooldown map.
ATTENTION_STATE = "crosschain-attention.json"
ATTENTION_CHAINS = ("robinhood", "eth", "bsc", "base")
ATTENTION_MAX_KEYS = 5000            # RAM map bound: (chain, ca) keys
ATTENTION_PER_KEY = 500              # per-key deque bound (a spam storm)
ATTENTION_TEXT = 140                 # first-post excerpt length
ATTENTION_MCAP_SANE = 1e12           # GMGN emits 1e60 "mcaps" for some
                                     # EVM junk; above this = unknown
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


class CrossChainAttention:
    """Record-only "the eyes saw it, the hands can't act" alert.

    PONS (Robinhood Chain) hit the GMGN X feed 2026-08-04 22:10 UTC at
    $26.5M with 9 distinct handles in the first 80 minutes, then went
    ~20x. 757 rows were recorded and ignored: kolbook.poll drops every
    non-base58 address on its "not our chain" line. This detector sits
    on exactly that line — Solana rows never reach it — and keeps a
    bounded RAM window per (chain, CA-or-symbol). When >= min_handles
    DISTINCT screen_names name the same key inside window_min and the key
    is not on cooldown, it appends a discord row (kind
    "crosschain-attention", per-hour capped), writes an audit row (stage
    "market") and persists the cooldown map atomically so a restart never
    re-pings. It never trades, never marks, never raises.

    Time is the caller's: note(row, t, now) — the live poll passes the
    wall clock, a replay passes the row's own t, so the same code backtests
    the archive byte-for-byte (tests/test_crosschain_attention.py).
    """

    def __init__(self, data_dir: str, *, enabled: bool = False,
                 min_handles: int = 3, window_min: float = 180,
                 per_hour: int = 4, cooldown_h: float = 24,
                 chains=None, min_mcap: float = 0, log=None, audit=None):
        self.data_dir = data_dir
        self.enabled = bool(enabled)
        self.min_handles = max(1, int(min_handles))
        self.min_mcap = float(min_mcap or 0)   # 0 = every row counts
        self.window_s = float(window_min) * 60.0
        self.per_hour = int(per_hour)
        self.cooldown_s = float(cooldown_h) * 3600.0
        self.chains = {str(c).strip().lower()
                       for c in (chains if chains is not None
                                 else ATTENTION_CHAINS) if str(c).strip()}
        self.log = log
        self.audit = audit
        self.max_keys = ATTENTION_MAX_KEYS
        self.per_key_cap = ATTENTION_PER_KEY
        # key -> deque of (t, handle, mcap|None, tweet_id, text[:140])
        self.keys: dict[str, deque] = {}
        self.fired: dict[str, float] = {}      # key -> t (cooldown map)
        self.recent: list[dict] = []
        self._discord_hour = 0
        self._discord_sent = 0
        if self.enabled:
            self._load()

    @classmethod
    def from_cfg(cls, cfg, data_dir: str | None = None, log=None,
                 audit=None) -> "CrossChainAttention":
        a = getattr(cfg, "attention", None)

        def g(k, d):
            return getattr(a, k, d) if a is not None else d
        return cls(data_dir or getattr(cfg, "data_dir", "data"),
                   enabled=g("crosschain_enabled", False),
                   min_handles=g("min_handles", 3),
                   window_min=g("window_min", 180),
                   per_hour=g("per_hour", 4),
                   cooldown_h=g("cooldown_h", 24),
                   chains=g("chains", None), min_mcap=g("min_mcap", 0),
                   log=log, audit=audit)

    # ------------------------------------------------------------ state

    def _path(self) -> str:
        return os.path.join(self.data_dir, ATTENTION_STATE)

    def _load(self, now: float | None = None) -> None:
        try:
            with open(self._path(), encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            return
        now = time.time() if now is None else now
        cut = now - self.cooldown_s
        try:
            self.fired = {str(k): float(t)
                          for k, t in (st.get("fired") or {}).items()
                          if float(t) > cut}
            self.recent = list(st.get("recent") or [])[-40:]
            self._discord_hour = int(st.get("hour") or 0)
            self._discord_sent = int(st.get("sent") or 0)
        except (TypeError, ValueError):
            self.fired, self.recent = {}, []

    def _save(self) -> None:
        path = self._path()
        tmp = path + ".tmp"
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"fired": self.fired, "recent": self.recent[-40:],
                           "hour": self._discord_hour,
                           "sent": self._discord_sent}, f)
            os.replace(tmp, path)
        except OSError:
            pass

    # ------------------------------------------------------------ intake

    @staticmethod
    def _key(chain: str, mint: str, sym: str) -> str | None:
        if mint:
            return f"{chain}:{mint.lower()}"
        if sym:
            return f"{chain}:${sym.upper()}"
        return None

    @staticmethod
    def _mcap(v) -> float | None:
        try:
            x = float(v)
        except (TypeError, ValueError, OverflowError):
            return None
        return x if 0 < x < ATTENTION_MCAP_SANE else None

    def note(self, row, t: float, now: float | None = None,
             audit=None) -> dict | None:
        """One non-Solana X row. Returns the alert row when it fires,
        else None. Never raises (an alert must never break the book)."""
        if not self.enabled:
            return None
        try:
            return self._note(row, float(t),
                              float(t) if now is None else float(now),
                              audit if audit is not None else self.audit)
        except Exception:
            return None

    def _note(self, row, t: float, now: float, audit) -> dict | None:
        if not isinstance(row, dict):
            return None
        chain = str(row.get("token_chain") or "").strip().lower()
        if chain not in self.chains:
            return None                     # the chain filter: sol etc.
        handle = str(row.get("screen_name") or "").strip().lstrip("@")
        if not handle:
            return None
        handle = handle.lower()
        mint = str(row.get("token_address") or row.get("mint") or "").strip()
        sym = str(row.get("symbol") or "").strip()
        key = self._key(chain, mint, sym)
        if key is None:
            return None
        mcap = self._mcap(row.get("token_market_cap"))
        if self.min_mcap > 0 and (mcap is None or mcap < self.min_mcap):
            return None                     # the dust floor (sweep 09-05)
        q = self.keys.get(key)
        if q is None:
            if len(self.keys) >= self.max_keys:
                self._evict(now)
            q = self.keys[key] = deque(maxlen=self.per_key_cap)
        text = str(row.get("content_text") or "")[:ATTENTION_TEXT]
        q.append((t, handle, mcap, str(row.get("tweet_id") or ""), text))
        cutoff = now - self.window_s
        while q and q[0][0] < cutoff:
            q.popleft()
        live = list(q)
        handles = sorted({h for _, h, _, _, _ in live})
        if len(handles) < self.min_handles:
            return None                     # the distinct-handle law
        if now - self.fired.get(key, 0.0) < self.cooldown_s:
            return None                     # the cooldown law
        return self._fire(key, chain, mint, sym, live, handles, now, audit)

    def _evict(self, now: float) -> None:
        """Drop keys whose newest row is outside the window, then the
        oldest fifth if still over the bound — never balloons."""
        cutoff = now - self.window_s
        for k in [k for k, q in self.keys.items()
                  if not q or q[-1][0] < cutoff]:
            del self.keys[k]
        if len(self.keys) >= self.max_keys:
            for k in sorted(self.keys,
                            key=lambda k: self.keys[k][-1][0]
                            )[:max(1, self.max_keys // 5)]:
                del self.keys[k]

    # ------------------------------------------------------------ output

    def _fire(self, key, chain, mint, sym, live, handles, now, audit):
        self.fired[key] = now
        mcaps = [m for _, _, m, _, _ in live if m is not None]
        cur = next((m for _, _, m, _, _ in reversed(live) if m is not None),
                   None)
        first = live[0]
        row = {"t": round(now, 1), "kind": "crosschain-attention",
               "chain": chain, "symbol": sym or key.split(":", 1)[1][:12],
               "mint": mint, "mcap": cur,
               "mcap_min": min(mcaps) if mcaps else None,
               "mcap_max": max(mcaps) if mcaps else None,
               "mentions": len(live), "handles": len(handles),
               "handle_list": handles[:8],
               "first_seen": round(first[0], 1), "first_handle": first[1],
               "first_tweet_id": first[3], "first_text": first[4],
               "window_min": round(self.window_s / 60.0, 1),
               "record_only": True}
        row["discord"] = self._discord(row, now)
        self.recent.append(row)
        self.recent = self.recent[-40:]
        if self.log is not None:
            try:
                mc = f"${cur:,.0f}" if cur else "?"
                self.log(f"👀 ATTENTION on {chain} {row['symbol']}  "
                         f"{len(handles)} handles/{len(live)} posts in "
                         f"{row['window_min']:.0f}m  mcap {mc}  "
                         f"{mint or '(no CA)'}  record-only")
            except Exception:
                pass
        if audit is not None:
            try:
                audit.write("market", "crosschain-attention",
                            mint=mint or None, decision="alert",
                            reason=chain, evidence=row)
            except Exception:
                pass
        self._save()
        return row

    def _discord(self, row: dict, now: float) -> bool:
        """Append to the discord alert tail, capped per hour so a loud
        chain can't bury the phone (overflow stays in audit + state)."""
        hour = int(now // 3600)
        if hour != self._discord_hour:
            self._discord_hour, self._discord_sent = hour, 0
        if self.per_hour > 0 and self._discord_sent >= self.per_hour:
            return False
        self._discord_sent += 1
        path = os.path.join(self.data_dir, "discord-alerts.jsonl")
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            return False
        return True


class KolBook:
    def __init__(self, db_path: str, data_dir: str):
        self.db_path = db_path
        self.out_path = os.path.join(data_dir, "kol-book-x.json")
        # cold attack F3.1 (round 4): a passive App sets this; exports,
        # the wave queue and the x-first clocks are the daemon's files
        self.read_only = False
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
        # 1B (2026-09-09): a qualified wave is producer work the durable
        # inbox has not seen yet; a restart between qualifying and the
        # scanner's drain used to lose it (and the now-cursor never re-saw
        # the tweets). The queue is snapshotted (mint -> queued_at) and
        # replayed at boot inside WAVE_WINDOW_S only.
        self._wave_queued_at: dict[str, float] = {}
        # 1B (2026-09-10): drained by the scanner, inbox not yet durable —
        # kept in the on-disk queue snapshot until wave_ack()
        self._wave_unacked: dict[str, float] = {}
        self.wave_queue_path = os.path.join(data_dir, WAVE_QUEUE)
        self.blocked = None       # app wires v2gate.reason (rug lineage)
        self.waves_blocked = 0
        self.on_call = None       # app wires MoonerFlag.note_handle
        self.on_mention = None    # app wires XHeat.note — the x_heat
                                  # evidence field rides this book's parse
                                  # (one reader of the gmgn_x rows)
        # cross-chain attention (2026-09-05): None = dark = today's path
        # byte for byte. app arms it via arm_attention(cfg, log, audit).
        self.attention: CrossChainAttention | None = None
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
        self._load_wave_queue()

    def _load_wave_queue(self) -> None:
        """Replay undrained x-wave nominations from the last run, bounded
        by WAVE_WINDOW_S: an older wave is history, not a nomination. The
        6h emit dedupe is restored with it so a re-qualification after
        the restart cannot queue the same mint twice."""
        try:
            with open(self.wave_queue_path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            return
        rows = doc.get("queued") if isinstance(doc, dict) else None
        if not isinstance(rows, list):
            # Valid JSON, wrong shape. App.__init__ builds KolBook
            # unguarded, so a raise here would stop the daemon booting:
            # the snapshot is an empty queue, said once.
            print(f"kolbook: x-wave-queue snapshot ignored, wrong shape "
                  f"({type(rows if isinstance(doc, dict) else doc).__name__})",
                  flush=True)
            return
        now = time.time()
        for item in rows:
            try:
                mint, t = item[0], float(item[1])
            except (TypeError, ValueError, IndexError):
                continue
            # inf is younger than any window (now - inf < 0) and would pin
            # the 6h dedupe forever; nan compares False everywhere.
            if (not isinstance(mint, str) or not mint
                    or not math.isfinite(t) or mint in self._wave_queued_at
                    or now - t > WAVE_WINDOW_S):
                continue
            self._wave_ready.append(mint)
            self._wave_queued_at[mint] = t
            self._wave_emitted[mint] = max(self._wave_emitted.get(mint, 0.0),
                                           t)

    def _save_wave_queue(self) -> None:
        if self.read_only:
            return
        try:
            tmp = self.wave_queue_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"queued": list(map(list,
                                              self._wave_unacked.items()))
                           + [[m, self._wave_queued_at.get(m, 0.0)]
                              for m in self._wave_ready]}, fh)
            os.replace(tmp, self.wave_queue_path)
        except OSError:
            pass                        # never break the scan loop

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
            self._wave_queued_at[mint] = now
            self._save_wave_queue()
            if audit is not None:
                audit.write("market", "x-wave", mint=mint,
                            decision="nominate",
                            reason=f"{len(d)} handles",
                            evidence={"handles": sorted(d),
                                      "mentions":
                                      self._x_mentions.get(mint, 0),
                                      "known_to_radar": known})

    def wave_mints(self, limit: int = 10) -> list[str]:
        """Drain x-wave nominations for scanner._discover (source x-wave).
        The drained rows leave RAM but stay in the disk snapshot until
        wave_ack() says the durable inbox holds them (1B, 2026-09-10)."""
        out, self._wave_ready = (self._wave_ready[:max(1, limit)],
                                 self._wave_ready[max(1, limit):])
        for m in out:
            self._wave_unacked[m] = self._wave_queued_at.pop(m, 0.0)
        return out

    def wave_ack(self) -> None:
        """Scanner callback after DiscoveryWorkStore persisted the drain:
        the obligation is the inbox's now, drop it from the snapshot."""
        if not self._wave_unacked:
            return
        self._wave_unacked.clear()
        self._save_wave_queue()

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
        if self.read_only:
            return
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
        if self.read_only:
            return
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
        if self.x_first_per_day <= 0 or not self._xfirst_pending:
            return                      # knob 0 = experiment dark: no marks,
                                        # no examined/expired rows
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
        if self.x_first_per_day <= 0:
            return []                   # knob 0 = dark: a replayed
                                        # nomination never reaches the radar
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

    def arm_attention(self, cfg, log=None, audit=None) -> bool:
        """Build the cross-chain attention detector from cfg.attention.
        Returns True when armed; flag off leaves self.attention None."""
        det = CrossChainAttention.from_cfg(
            cfg, data_dir=os.path.dirname(self.out_path), log=log,
            audit=audit)
        self.attention = det if det.enabled else None
        return self.attention is not None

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
                if handle and self.attention is not None:
                    try:                # the eyes saw a chain the hands
                        self.attention.note(row, float(t), now, audit=audit)
                    except Exception:   # can't act on: tell the human
                        pass            # (record-only; never breaks the book)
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
            extra = {"kol": handle}
            xf = self._xfirst_meta.get(mint)
            if xf:                      # exp 5 join key on the scored mark
                extra["x_first"] = True
                extra["x_first_min"] = round((now - xf["t"]) / 60, 1)
            m = shadow.mark("kol-call", tok, extra=extra)
            if m is not None:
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
        if self.read_only:
            return
        book = self.rank(shadow, now)
        tmp = self.out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(book, fh, indent=1)
        os.replace(tmp, self.out_path)
