"""AG (Alpha Gardeners) alert grader — standalone sidecar, zero app touches.

Tails data/ag-alerts.jsonl (the external collector's append-only capture of
AG's Telegram channels), treats the FIRST capture of each source_key as the
call, and grades every call at +15m/+60m/+240m the same way Shadow grades
lanes — so AG feeds end up on the same scoreboard as the gmgn channels.

Design rules (architecture audit 2026-07-31):
- first capture wins: edit re-captures NEVER create a new call, but a
  re-capture whose mcap CHANGED is kept as a free later price point
  (AG live-updates its cards — the feed grades itself where it can);
- all AG stats used for bucketing (win%, score) come from the first
  capture only — an edit can add win% after the price already moved;
- join by mint only, never symbol (clone farms: 191 births share "choo");
- our-bot context is stamped at finalize time via ONE indexed read-only
  query per mint (idx_events_mint_t, 0.2 ms) — the mark outlives the
  ~20-day events retention, so the join is frozen while it's still hot;
- no-pair / feed-down is None, never 0 — unknown-never-dead;
- own price budget (DexScreener batch, ~2 rps) — the app's price-fill
  cap (40 mints/scan) is the bot's, not ours, and must not be starved.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
ALERTS = DATA / "ag-alerts.jsonl"
MARKS = DATA / "ag-marks.jsonl"
BOOK = DATA / "ag-book.json"
STATE = DATA / "agbook-state.json"
EVENTS_DB = DATA / "memehound.db"
LEDGER = DATA / "ledger.jsonl"

CHECKPOINTS = {"p15": 900, "p60": 3600, "p240": 14400}
FINAL_GRACE_S = 1800          # keep retrying p240 this long past due
FREEBIE_WINDOW = (0.75, 1.5)  # edit re-capture usable for a checkpoint if
                              # its age/offset ratio falls in this band
SEEN_TTL_S = 48 * 3600        # dedupe memory for collector restarts
DEX_BATCH = 30
DEX_RPS = 2.0
DB_TIMEOUT_S = 5.0            # house floor for reading live sqlite (WAL)
STALE_CALL_S = 900            # capture lagging its message stamp by more
                              # than this is history, not a live call
SANITY_X_CAP = 50.0           # >50x inside our 4h window is near-always a
                              # dust/frozen-pair print, not a market — the
                              # mark keeps its numbers but carries
                              # px_suspect so no aggregate counts it

B58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

# alert types that are CALLS worth grading. Sells, birth firehose cards and
# pool listings are context, not calls.
GRADE_TYPES = {
    "god_mode_sm_fomo", "sm_buy", "fomo", "moon_finder", "bullish_bonding",
    "convinced_swap", "smart_money_buying_swap", "kyc_freshy_buy",
    "two_unq_freshies", "three_unq_freshies", "four_unq_freshies",
    "five_unq_freshies", "first_swap", "low_cap", "launchpads",
    "smart_tracker", "freshy_buy", "bonded",
}


def classify(row: dict) -> str | None:
    """Normalize the collector's alert_type into a gradable kind.

    The god-mode tier group mirrors every single-SM buy under the same
    trailing #god_mode_sm tag as the real 3-wallet ping; only #SM_FOMO_BUY
    in the card body marks the ping (collector fix pending — split here
    so the 52%-win flagship never grades as single-buy soup).
    """
    at = row.get("alert_type") or ""
    raw = row.get("raw") or ""
    if "#SM_FOMO_BUY" in raw:
        return "god_mode_sm_fomo"
    if at == "god_mode_sm":
        return "sm_buy"
    if at in GRADE_TYPES:
        return at
    return None


# alert kinds strong enough to put a coin in front of radar (Tier 1 "eyes",
# user-approved 2026-07-31): every existing gate still judges the coin — this
# only guarantees AG's curated picks get EXAMINED. The single-SM-buy /
# generic-freshy noise tiers and the birth firehose stay out.
NOMINATE_KINDS = {
    "god_mode_sm_fomo", "fomo", "moon_finder", "bullish_bonding",
    "convinced_swap", "smart_money_buying_swap", "kyc_freshy_buy",
    "two_unq_freshies", "three_unq_freshies", "four_unq_freshies",
    "five_unq_freshies", "first_swap", "low_cap", "launchpads",
    "smart_tracker",
}
NOMINATE_COOLDOWN_S = 1800
NOMINATE_MAX_PER_SCAN = 30
# only nominate alerts whose call is still fresh. The AG combo study found the
# value is in alerts <=60 min old; this also fences out reconciler backfill —
# after downtime, reconcile_ag_channel re-appends HISTORICAL Telegram messages
# with a fresh capture `t` but their ORIGINAL (old) `message_at`, and without
# this guard AgNominator fed them to radar as live picks (up to 7.4 days old,
# incident 2026-08-08). Age is measured from message_at (the true call time),
# falling back to capture t.
NOMINATE_MAX_AGE_S = 3600


def _alert_age_s(row: dict, now: float) -> float | None:
    """Seconds since the alert's call fired. Prefer message_at (true Telegram
    post time); fall back to capture t. Unusable -> None (treated as stale)."""
    ma = row.get("message_at")
    if isinstance(ma, str):
        try:
            import datetime as _dt
            return now - _dt.datetime.fromisoformat(ma).timestamp()
        except ValueError:
            pass
    t = row.get("t")
    if isinstance(t, (int, float)) and not isinstance(t, bool):
        return now - float(t)
    return None


class Tail:
    """Restart-proof jsonl tailer: byte offset + inode, truncation-aware.

    Three INDEPENDENT triggers detect that the file we are positioned in is no
    longer the file we last read, so we must not blindly seek to a stale byte
    offset:
      1. inode changed  -> a real rotation to a NEW file.
      2. size < offset  -> an in-place shrink (trim / copytruncate).
      3. the FINGERPRINT of the bytes just before `offset` changed although the
         size did NOT drop below offset -> an in-place truncate-then-regrow.
         This one is essential for the live file: ag-alerts.jsonl grows
         ~10 MB/h, so after an in-place repair it regrows PAST the old offset
         within seconds — inside one poll interval — and triggers (1)/(2) never
         fire. Without the fingerprint the next poll would seek into the MIDDLE
         of freshly appended data, skipping records and possibly parsing a
         partial line (defect 2026-08-08, reviewer-found).

    on_shrink controls the response to (2) and (3). After the position is
    invalidated there is no way to tell an old byte from a new one, so you must
    pick your poison, and the two consumers want OPPOSITE poisons:

    - "reset" (DEFAULT): replay from byte 0. DUPLICATION over LOSS. For the
      grader / harvest / stamps / devintel a re-read is harmless (deduped by
      source_key) but a dropped record is permanent. A min(offset, size) clamp
      would SILENTLY LOSE any record written before the next poll — never do it.
    - "clamp": jump to the new EOF (for a rewrite) or clamp to the smaller size
      (for a shrink). LOSS over DUPLICATION. AgNominator ONLY: replaying history
      would FLOOD radar with hundreds of thousands of historical picks, far
      worse than missing a few nominations across a rare repair. Do NOT make
      this the default.
    """

    # bytes kept as the pre-offset fingerprint. 256 is long enough that a real
    # rewrite essentially never reproduces it byte-for-byte (each JSONL record
    # carries a unique source_key / mint / timestamp, and 256 B spans the tail
    # of the last consumed ~2.6 KB line), and short enough that re-reading it
    # per poll is free.
    _FP_WINDOW = 256

    def __init__(self, path: Path, on_shrink: str = "reset"):
        assert on_shrink in ("reset", "clamp"), on_shrink
        self.path = path
        self.offset = 0
        self.inode = None
        self.on_shrink = on_shrink
        self._fp = None            # fingerprint of the bytes just before offset

    def _window(self, offset: int) -> bytes | None:
        """The up-to-_FP_WINDOW bytes immediately BEFORE `offset`. Empty
        when offset == 0. None when the bytes could not be read (EMFILE,
        EIO, a permission blip): UNKNOWN, which is not the same as
        "different" — audit 2026-09-21 finding 1B: one failed open used
        to look like a rewrite, and the nominator (clamp) then jumped to
        EOF and checkpointed the skip while the grader (reset) replayed
        the whole file. Every caller treats None as "keep the old
        fingerprint, do not move the offset, ask again next poll"."""
        if offset <= 0:
            return b""
        start = max(0, offset - self._FP_WINDOW)
        try:
            with open(self.path, "rb") as f:
                f.seek(start)
                return f.read(offset - start)
        except OSError:
            return None

    def arm_to_eof(self) -> None:
        """Jump to the current EOF and seed the fingerprint (AgNominator's
        first arm: the backlog is history, not nominations)."""
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return
        self.offset = st.st_size
        self.inode = st.st_ino
        # None (unreadable) = no fingerprint yet; the next poll seeds it
        self._fp = self._window(self.offset)

    def read(self):
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return
        if self.inode is not None and st.st_ino != self.inode:
            # (1) inode changed = real rotation to a NEW file: read from 0.
            self.offset = 0
        elif st.st_size < self.offset:
            # (2) same inode, file shrank (in-place trim / copytruncate).
            if self.on_shrink == "clamp":
                self.offset = min(self.offset, st.st_size)
            else:
                self.offset = 0
        elif self._fp is not None and self.offset > 0:
            before = self._window(self.offset)
            if before is None:
                # the bytes before the offset could not be read this poll:
                # unknown is not a rewrite. Keep the offset and the old
                # fingerprint; the next poll judges again (1B, 2026-09-21).
                return
            if before != self._fp:
                # (3) size did NOT drop below offset, but the content just
                # before our offset changed underneath us =
                # truncate-then-regrow-past.
                if self.on_shrink == "clamp":
                    # nominator: jump to EOF, do NOT replay (flood-averse).
                    # A min(offset, size) clamp is meaningless here —
                    # offset <= size, so it would leave the stale offset
                    # unchanged.
                    self.offset = st.st_size
                else:
                    # DEFAULT: replay from 0 (loss-averse); dedupe handles
                    # the re-read. Seeking forward from a stale offset
                    # would skip the records now sitting before it.
                    self.offset = 0
        self.inode = st.st_ino
        # rolling anchor: the last _FP_WINDOW bytes at/behind the live offset.
        # Maintained INSIDE the loop so it stays correct even when a caller
        # breaks early (AgNominator caps at NOMINATE_MAX_PER_SCAN) — otherwise a
        # stale fingerprint would fake a rewrite on the next poll.
        window = self._window(self.offset)
        if window is None:
            # anchor unreadable: nothing was consumed, so the old
            # fingerprint still describes the bytes before the offset.
            # Keep it (an empty anchor here made the NEXT healthy poll
            # read real bytes != b"" and clamp: 1B placement v2).
            return
        self._fp = window
        try:
            f = open(self.path, "r", encoding="utf-8", errors="replace")
        except OSError:
            return              # nothing read, offset untouched: retry
        with f:
            f.seek(self.offset)
            try:
                for line in f:
                    if not line.endswith("\n"):
                        break  # partial write; re-read next pass
                    enc = line.encode("utf-8", "replace")
                    self.offset += len(enc)
                    window = (window + enc)[-self._FP_WINDOW:]
                    self._fp = window
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue
            except OSError:
                # review 2026-09-22 (1B): a read that fails MID-file ends
                # the poll at the last fully delivered line. The offset
                # and fingerprint already describe that line, so the next
                # poll continues right after it; raising here made the
                # nominator throw away the lines it had been handed.
                return


class AgNominator:
    """Feeds AG's curated picks into radar discovery (scanner.ag_nominate).

    Starts at the file's END on first arm — the backlog is history, not a
    nomination; only alerts that arrive while the bot runs count. The byte
    cursor is checkpointed after every poll (1B, 2026-09-09) and resumed on
    the next boot when the file is provably the same one (inode, size,
    fingerprint): an alert appended between the last poll and a restart is
    unread work, not history. Replay is bounded by the age guard and the
    per-scan cap; anything else (no checkpoint, rotation, shrink, rewrite)
    arms at EOF exactly as before. Fail-safe: any problem returns [] and
    the scan proceeds untouched.
    """

    def __init__(self, path: Path | None = None,
                 state_path: Path | None = None):
        # clamp (not reset) on shrink: for the nominator a radar flood from
        # replaying history is far worse than dropping a few picks after a
        # rare in-place repair. Every other Tail consumer keeps the default
        # "reset" (loss-averse) — see Tail docs.
        self.tail = Tail(path or ALERTS, on_shrink="clamp")
        self.state_path = Path(state_path
                               or (str(self.tail.path) + ".cursor.json"))
        self._armed = False
        self._checkpointed: tuple | None = None
        self._last: dict[str, float] = {}   # mint -> last nomination t
        # 1B (2026-09-10): a returned batch is owed until the durable inbox
        # acks it — the on-disk cursor waits, so a crash between the return
        # and the inbox write replays the batch instead of losing it
        self._unacked = False

    def _arm(self) -> bool:
        """First poll: resume the checkpointed cursor when the file is the
        one it was taken on; otherwise arm at EOF (history is never
        replayed). False when the fingerprint could not be READ this
        poll (1B, 2026-09-21): unknown is not "different", so the
        checkpoint is neither resumed nor abandoned — the next poll
        tries again."""
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                saved = json.load(fh)
        except FileNotFoundError:
            saved = None            # no checkpoint: history, arm at EOF
        except OSError:
            # review 2026-09-22 (1B): the checkpoint file could not be
            # READ this poll (EMFILE, EIO, a permission blip). Unknown is
            # not absent: arming at EOF here skipped the alert the
            # checkpoint was kept for. Arm nothing, ask again next scan.
            return False
        except ValueError:
            saved = None            # corrupt checkpoint: abandoned
        if saved is not None:
            try:
                st = os.stat(self.tail.path)
                offset = int(saved["offset"])
                fp = bytes.fromhex(str(saved["fp"]))
                if (int(saved["inode"]) == st.st_ino
                        and 0 <= offset <= st.st_size):
                    window = self.tail._window(offset)
                    if window is None:
                        return False
                    if window == fp:
                        self.tail.offset = offset
                        self.tail.inode = st.st_ino
                        self.tail._fp = fp
                        return True
            except (OSError, ValueError, KeyError, TypeError):
                pass
        self.tail.arm_to_eof()
        return True

    def _checkpoint(self) -> None:
        """Durable read cursor, written only when it moved (atomic)."""
        if self.tail.inode is None:
            return
        if self.tail._fp is None and self.tail.offset > 0:
            return          # fingerprint unknown this poll: not a checkpoint
        cur = (self.tail.inode, self.tail.offset, self.tail._fp or b"")
        if cur == self._checkpointed:
            return
        try:
            tmp = str(self.state_path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"inode": cur[0], "offset": cur[1],
                           "fp": cur[2].hex()}, fh)
            os.replace(tmp, self.state_path)
            self._checkpointed = cur
        except OSError:
            pass                        # next poll retries; never the scan

    def mints(self) -> list[str]:
        try:
            if not self._armed:
                # resume the checkpoint or skip everything already on disk;
                # either way the rewrite fingerprint is seeded. An
                # unreadable fingerprint arms nothing: retry next scan.
                if not self._arm():
                    return []
                self._armed = True
            now = time.time()
            out: list[str] = []
            try:
                for row in self.tail.read():
                    mint = row.get("mint") or ""
                    if not B58.match(mint):
                        continue
                    kind = classify(row)
                    if kind not in NOMINATE_KINDS:
                        continue
                    # age guard: never nominate a stale call. Fences out
                    # reconciler backfill (old message_at, fresh capture t)
                    # and any other history that reaches the tail — see
                    # NOMINATE_MAX_AGE_S.
                    age = _alert_age_s(row, now)
                    if age is None or age > NOMINATE_MAX_AGE_S:
                        continue
                    if now - self._last.get(mint, 0.0) < NOMINATE_COOLDOWN_S:
                        continue
                    self._last[mint] = now
                    out.append(mint)
                    if len(out) >= NOMINATE_MAX_PER_SCAN:
                        break
            except Exception:
                # review 2026-09-22 (1B): a failure after some alerts were
                # handed over ends the poll there. The tail's offset is
                # already past them, so they are owed to the consumer:
                # returned now, checkpointed only by ack() — never thrown
                # away for an empty poll to checkpoint past.
                pass
            if len(self._last) > 5000:
                cutoff = now - NOMINATE_COOLDOWN_S
                self._last = {m: t for m, t in self._last.items()
                              if t > cutoff}
            if out:
                self._unacked = True        # cursor held until ack()
            elif not self._unacked:
                self._checkpoint()          # nothing owed: plain progress
            return out
        except Exception:
            return []

    def ack(self) -> None:
        """The durable inbox owns every batch returned so far (scanner
        calls this after DiscoveryWorkStore persisted): checkpoint now.
        Never called on a failed inbox write, so the disk cursor stays
        before the batch and a fresh instance replays it once."""
        self._unacked = False
        self._checkpoint()


class Prices:
    """DexScreener batch mcap reads on our own polite budget."""

    def __init__(self):
        self._next_at = 0.0
        self.failures = 0

    @staticmethod
    def absorb(pairs: list[dict], out: dict[str, float],
               depth: dict[str, tuple]) -> None:
        """Deepest pool is canonical (main-bot doctrine, 04ac3ae): a $73
        dust pair must never out-vote the real market just because its
        frozen print implies a bigger cap. h24 volume breaks the tie when
        liquidity reads zero (curve/dbc dust all read zero reserve)."""
        for p in pairs:
            m = (p.get("baseToken") or {}).get("address")
            mc = p.get("marketCap") or p.get("fdv")
            if not (m and mc):
                continue
            try:
                key = (float((p.get("liquidity") or {}).get("usd") or 0.0),
                       float((p.get("volume") or {}).get("h24") or 0.0))
            except (TypeError, ValueError):
                key = (0.0, 0.0)
            if m not in out or key > depth.get(m, (-1.0, -1.0)):
                out[m] = float(mc)
                depth[m] = key

    def fetch(self, mints: list[str]) -> dict[str, float]:
        out: dict[str, float] = {}
        depth: dict[str, tuple] = {}
        client = httpx.Client(timeout=12.0,
                              headers={"User-Agent": "memehound-agbook/0.1"})
        try:
            for i in range(0, len(mints), DEX_BATCH):
                batch = mints[i:i + DEX_BATCH]
                wait = self._next_at - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                self._next_at = time.monotonic() + 1.0 / DEX_RPS
                try:
                    r = client.get("https://api.dexscreener.com/tokens/v1/"
                                   "solana/" + ",".join(batch))
                    if r.status_code != 200:
                        # a feed outage must not masquerade as "no pair"
                        self.failures += 1
                        print(f"agbook: dexscreener {r.status_code} "
                              f"({len(batch)} mints)", flush=True)
                        continue
                    self.absorb(r.json() or [], out, depth)
                except httpx.HTTPError as e:
                    self.failures += 1
                    print(f"agbook: dexscreener error {e!r}", flush=True)
                    continue
        finally:
            client.close()
        return out


class AgBook:
    def __init__(self, prices: Prices | None = None,
                 events_db: Path = EVENTS_DB, ledger: Path = LEDGER,
                 harvester=None):
        self.prices = prices or Prices()
        self.events_db = events_db
        self.tail = Tail(ALERTS)
        self.ledger_tail = Tail(ledger)
        self.seen: dict[str, float] = {}    # source_key -> first-capture t
        self.calls: dict[str, dict] = {}    # source_key -> pending call
        self.mintless: dict[str, dict] = {}  # fresh calls awaiting a mint
        self.trades: dict[str, list] = defaultdict(list)  # mint -> (t, kind)
        self.marks_written = 0
        if harvester is None:
            # the field harvest rides the same tail as grading: EVERY
            # arriving row (incl. the non-graded new_mints/freshy_sell
            # majority) gets its curated fields kept — see ag_harvest
            try:
                from . import ag_harvest
                harvester = ag_harvest.Harvester()
            except Exception:
                harvester = None
        self.harvester = harvester

    # ---- state

    def load(self):
        try:
            s = json.loads(STATE.read_text())
        except (OSError, ValueError):
            return
        self.tail.offset = s.get("offset", 0)
        self.tail.inode = s.get("inode")
        self.ledger_tail.offset = s.get("ledger_offset", 0)
        self.ledger_tail.inode = s.get("ledger_inode")
        self.seen = {k: float(v) for k, v in s.get("seen", {}).items()}
        self.calls = s.get("calls", {})
        self.mintless = s.get("mintless", {})

    def save(self):
        now = time.time()
        cutoff = now - SEEN_TTL_S
        self.seen = {k: t for k, t in self.seen.items() if t > cutoff}
        # a mint that hasn't arrived within 2h isn't coming
        self.mintless = {k: c for k, c in self.mintless.items()
                         if now - c["t0"] < 7200}
        tmp = STATE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({
            "offset": self.tail.offset, "inode": self.tail.inode,
            "ledger_offset": self.ledger_tail.offset,
            "ledger_inode": self.ledger_tail.inode,
            "seen": self.seen, "calls": self.calls,
            "mintless": self.mintless,
        }))
        tmp.replace(STATE)

    # ---- ingest

    def ingest(self, row: dict, now: float | None = None):
        key = row.get("source_key")
        mint = row.get("mint") or ""
        t = float(row.get("t") or 0)
        if not key or not t:
            return
        if key in self.seen:
            call = self.calls.get(key)
            mc = row.get("mcap")
            if call and mc and mc != call.get("last_mcap"):
                # a real edit (stats changed) = free later price point
                call["last_mcap"] = mc
                call.setdefault("freebies", []).append(
                    [round(t - call["t0"], 1), float(mc)])
            elif (call is None and key in self.mintless
                  and B58.match(mint)):
                # the collector's enrichment pass finally brought the mint
                # (~20 min after the call) — marry it to the held first
                # capture. t0 and all bucketing stats stay first-capture
                # (audit 07-31: the old stale guard silently dropped 18%
                # of calls this way and biased the exam sample)
                held = self.mintless.pop(key)
                held["mint"] = mint
                self.calls[key] = held
            return
        self.seen[key] = t
        kind = classify(row)
        if kind is None:
            return
        # backfilled history: capture lags the message stamp — a "call" we
        # first heard about long after it fired can't be entered, only
        # counted wrong. Skip it (kolbook FRESH_CALL_S doctrine).
        ma = row.get("message_at")
        if ma:
            try:
                import datetime as _dt
                msg_t = _dt.datetime.fromisoformat(ma).timestamp()
                if t - msg_t > STALE_CALL_S:
                    return
            except ValueError:
                pass
        call = {
            "kind": kind, "mint": mint, "t0": t,
            "symbol": row.get("symbol"),
            "mcap0": float(row["mcap"]) if row.get("mcap") else None,
            "last_mcap": row.get("mcap"),
            "ag_score": row.get("ag_score"),
            "win_pct": row.get("win_prediction_pct"),
            "kyc": row.get("kyc_count"), "uniq": row.get("uniq_count"),
            "channel": row.get("channel"),
            "freebies": [], "cks": {},
        }
        if B58.match(mint):
            self.calls[key] = call
        else:
            # fresh call, no mint yet — hold it for the enrichment pass
            self.mintless[key] = call

    # ---- grading sweep

    def _freebie_for(self, call: dict, offset: int) -> float | None:
        best = None
        for dt, mc in call.get("freebies", []):
            if offset * FREEBIE_WINDOW[0] <= dt <= offset * FREEBIE_WINDOW[1]:
                if best is None or abs(dt - offset) < abs(best[0] - offset):
                    best = (dt, mc)
        return best[1] if best else None

    def sweep(self, now: float | None = None):
        now = now or time.time()
        for row in self.tail.read():
            if self.harvester is not None:
                self.harvester.absorb(row)   # fail-open inside
            self.ingest(row, now)
        if self.harvester is not None:
            self.harvester.flush(force=False)
        self._read_ledger()
        need: dict[str, list] = defaultdict(list)  # mint -> (key, ck)
        for key, call in self.calls.items():
            for ck, offset in CHECKPOINTS.items():
                if ck in call["cks"]:
                    continue
                due = call["t0"] + offset
                if now < due:
                    continue
                free = self._freebie_for(call, offset)
                # a live fetch is only an honest reading of THIS checkpoint
                # while we're close to it — a 6h-old call must not get
                # today's price stamped as its "15 minutes later"
                late_cap = min(FINAL_GRACE_S, offset)
                if free is not None:
                    call["cks"][ck] = free
                elif now - due <= late_cap:
                    need[call["mint"]].append((key, ck))
                else:
                    call["cks"][ck] = None  # window missed; unknown, not 0
        if need:
            got = self.prices.fetch(sorted(need))
            for mint, wants in need.items():
                mc = got.get(mint)
                if mc is None:
                    continue  # no pair yet; retry until the window closes
                for key, ck in wants:
                    self.calls[key]["cks"][ck] = mc
        done = [k for k, c in self.calls.items()
                if all(ck in c["cks"] for ck in CHECKPOINTS)]
        for key in done:
            self._finalize(key)
        if done:
            self.report()
        self.save()

    # ---- our-bot context

    def _read_ledger(self):
        for row in self.ledger_tail.read():
            m = row.get("mint")
            if m and row.get("kind") in ("open", "close"):
                self.trades[m].append((float(row.get("t") or 0),
                                       row["kind"]))

    def _bot_context(self, mint: str, t0: float) -> dict:
        ctx = {"first_seen_t": None, "seen_before": False,
               "last_refusal": None}
        try:
            con = sqlite3.connect(f"file:{self.events_db}?mode=ro",
                                  uri=True, timeout=DB_TIMEOUT_S)
            r = con.execute(
                "select min(t) from events where mint=?", (mint,)).fetchone()
            if r and r[0]:
                ctx["first_seen_t"] = r[0]
                ctx["seen_before"] = r[0] <= t0
            r = con.execute(
                "select reason from events where mint=? and t<=? and "
                "decision in ('reject','skip') order by t desc limit 1",
                (mint, t0)).fetchone()
            if r:
                ctx["last_refusal"] = r[0]
            con.close()
        except sqlite3.Error:
            pass
        tr = self.trades.get(mint, [])
        ctx["traded_before"] = any(t <= t0 for t, k in tr if k == "open")
        ctx["traded_after"] = any(t > t0 for t, k in tr if k == "open")
        return ctx

    # ---- marks

    def _finalize(self, key: str):
        call = self.calls.pop(key)
        mc0 = call["mcap0"]
        mark = {
            "kind": f"ag:{call['kind']}", "mint": call["mint"],
            "symbol": call["symbol"], "t0": call["t0"],
            "source_key": key, "channel": call["channel"],
            "mcap0": mc0, "ag_score": call["ag_score"],
            "win_pct": call["win_pct"], "kyc": call["kyc"],
            "uniq": call["uniq"],
            "freebie_points": len(call.get("freebies", [])),
        }
        for ck in CHECKPOINTS:
            mc = call["cks"].get(ck)
            mark[ck] = mc
            mark[f"x{ck[1:]}"] = (round(mc / mc0, 4)
                                  if mc and mc0 else None)
        if any((mark.get(f"x{ck[1:]}") or 0) > SANITY_X_CAP
               for ck in CHECKPOINTS):
            # flagged, never dropped: a real 50x stays visible for review,
            # but no aggregate may count it until a human clears it
            mark["px_suspect"] = True
        mark.update(self._bot_context(call["mint"], call["t0"]))
        if mark["first_seen_t"]:
            mark["our_lead_min"] = round(
                (call["t0"] - mark["first_seen_t"]) / 60, 1)
        with open(MARKS, "a", encoding="utf-8") as f:
            f.write(json.dumps(mark, ensure_ascii=False) + "\n")
        self.marks_written += 1

    # ---- report card

    @staticmethod
    def _bucket(wp) -> str:
        if wp is None:
            return "wp:none"
        return "wp:<20" if wp < 20 else "wp:20-50" if wp < 50 else "wp:50+"

    def report(self) -> dict:
        marks = []
        try:
            with open(MARKS, encoding="utf-8") as f:
                for line in f:
                    try:
                        marks.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
        book: dict = {"generated_at": time.time(), "n_marks": len(marks),
                      "kinds": {}, "win_buckets": {}}

        def agg(rows):
            # price stats come from clean marks only — px_suspect rows are
            # dust-pair prints (or unreviewed real moonshots); counting
            # them once flipped a −11.5% scalp readout to +82%
            clean = [m for m in rows if not m.get("px_suspect")]
            xs60 = sorted(m["x60"] for m in clean if m.get("x60"))
            xs240 = sorted(m["x240"] for m in clean if m.get("x240"))
            xs15 = [m["x15"] for m in clean if m.get("x15")]
            n = len(rows)
            return {
                "n": n,
                "suspect": n - len(clean),
                "graded60": len(xs60),
                "graded240": len(xs240),
                "med_x60": xs60[len(xs60) // 2] if xs60 else None,
                "med_x240": xs240[len(xs240) // 2] if xs240 else None,
                "win1.5_x60": round(sum(x >= 1.5 for x in xs60)
                                    / len(xs60), 3) if xs60 else None,
                "win2_x240": round(sum(x >= 2.0 for x in xs240)
                                   / len(xs240), 3) if xs240 else None,
                "red_x15": round(sum(x < 0.9 for x in xs15)
                                 / len(xs15), 3) if xs15 else None,
                # the owner's "KOL pump" pattern: alert marks a local top,
                # coin dips, then recovers — red at 15m but green by 4h.
                # High share = the feed is a buy-the-dip signal, not a
                # buy-the-alert signal.
                "dip_recover": (lambda both: round(sum(
                    m["x15"] < 0.9 < 1.2 < m["x240"] for m in both)
                    / len(both), 3) if both else None)(
                    [m for m in clean if m.get("x15") and m.get("x240")]),
                "seen_before": round(sum(bool(m.get("seen_before"))
                                         for m in rows) / n, 3) if n else None,
                "traded": round(sum(bool(m.get("traded_before")
                                         or m.get("traded_after"))
                                    for m in rows) / n, 3) if n else None,
            }

        by_kind = defaultdict(list)
        by_wp = defaultdict(list)
        for m in marks:
            by_kind[m["kind"]].append(m)
            by_wp[self._bucket(m.get("win_pct"))].append(m)
        for k, rows in sorted(by_kind.items()):
            book["kinds"][k] = agg(rows)
        for k, rows in sorted(by_wp.items()):
            book["win_buckets"][k] = agg(rows)
        tmp = BOOK.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(book, indent=2, ensure_ascii=False))
        tmp.replace(BOOK)
        return book


def repair_marks() -> tuple[int, int]:
    """One-shot annotation of historical corrupt-print marks.

    Fetched checkpoints stored a single float — no per-pair breakdown
    survives, and freebie-vs-fetch provenance was never stamped — so a
    poisoned reading cannot be re-derived. The honest repair is to stamp
    px_suspect on every mark implying >SANITY_X_CAP inside the 4h window
    so no aggregate counts it, never to guess a better number.
    Returns (flagged, total). Atomic rewrite; run with the sidecar stopped.
    """
    rows: list[str] = []
    flagged = total = 0
    try:
        with open(MARKS, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                total += 1
                try:
                    m = json.loads(line)
                except ValueError:
                    rows.append(line)   # keep unparseable lines untouched
                    continue
                if (not m.get("px_suspect")
                        and any((m.get(f"x{ck[1:]}") or 0) > SANITY_X_CAP
                                for ck in CHECKPOINTS)):
                    m["px_suspect"] = True
                    flagged += 1
                    rows.append(json.dumps(m, ensure_ascii=False))
                else:
                    rows.append(line)
    except OSError:
        return (0, 0)
    tmp = MARKS.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(rows) + ("\n" if rows else ""),
                   encoding="utf-8")
    tmp.replace(MARKS)
    return (flagged, total)


def main():
    ap = argparse.ArgumentParser(description="AG alert grader (sidecar)")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=float, default=60.0)
    ap.add_argument("--repair", action="store_true",
                    help="one-shot: stamp px_suspect on historical "
                         "corrupt-print marks, regenerate the book, exit")
    args = ap.parse_args()
    if args.repair:
        flagged, total = repair_marks()
        book = AgBook()
        book.report()
        print(f"agbook: repair flagged {flagged}/{total} marks, "
              f"book regenerated", flush=True)
        return
    book = AgBook()
    book.load()
    while True:
        book.sweep()
        n_pend = len(book.calls)
        print(f"agbook: {n_pend} pending, {book.marks_written} marks written",
              flush=True)
        if not args.loop:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
