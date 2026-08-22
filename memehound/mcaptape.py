"""The tape — a market-cap/price tape for EVERY coin. Discovery phase 1.

2026-08-17: EYE (RmtM…NDYk) resolved "faded" off launch watch at 0.99 SOL
raised, climbed its bonding curve UNWATCHED for 84 minutes, graduated at
15:52:18 UTC and ran to a $1.2M market cap inside its first pool minute.
The bot had no price coverage outside its trending-feed slices and open
positions, so the launch minute happened to nobody. This sidecar RECORDS
price, everywhere, cheaply — nothing reads it yet (door-state wiring is a
later phase), exactly like agbook: a standalone loop over data/, zero app
touches.

Three sources, one store (data/tape/tape.sqlite, WAL, THIS process the
only writer; points deduped so rotation replays are harmless):

- wallet prints (src='wallet', rides the master flag — free data): tail
  data/gmgn_telegram_adapter.jsonl `wallet_trade` rows. Chosen over the
  alternatives after measuring: gmgn_wallet_bridge appends them ~5s after
  trade time with sol_amount + token_amount (decisions.jsonl only covers
  coins the bot acted on; wallet-events.db is the grader's chain-history
  cache, exact but backfilled on walk cadence, not live). price_usd =
  sol_amount * SOL/USD / token_amount, SOL/USD the house way
  (sources.sol_price → Price V3); rows without a SOL leg fall back to the
  collector's own usd_value print.

- jup polls (src='jup', flag tape.jup_polls): Price V3 batches of 50
  about every 60s through the HOUSE client (sources.jup_prices — the
  configured keys, pacer and cache; never a second unthrottled client)
  over, in shed order LAST to FIRST: mints with a WALLET print in the
  last 30 min (jup points never extend hotness — one poll must not make
  the next), then births that resolved graduated/near-bond, fresh
  graduations.json stamps, curves the heartbeat saw complete, SOL. The
  launch minute is polled before the hot backlog, so the ration sheds
  stale mints first. With tape.ear_mentions on, coins our EARS name
  (adapter mention rows + ag-alerts.jsonl — the 76-97% $150k-$5M
  blindness bands) join the set: named within the hour = every pass
  (after births, before the wallet backlog), within the day = every
  10th pass at the very END of the order — first to shed. Membership is
  mention-time-only, capped at 2,000 (oldest evicted): a stored point
  never extends it (the immortal-hot-set doctrine). Pre-pool coins are
  NOT polled — Jupiter cannot price a curve; the heartbeat owns that
  phase. Own governor data/tape-jup-spent.json, shared with the ear
  polls and SOL/USD refreshes — no separate budget.

- curve heartbeat (src='curve', flag tape.curve_heartbeat): about every
  5 min, getMultipleAccounts (chunks of 100, rpc.get_accounts_b64) over
  the bonding curves of pre-pool coins born in the last 6h (launches.jsonl
  `t0`; curve PDA derived from the mint — launch.curve_address). Reads
  ride the Alchemy batch key ONLY (config alchemy.batch_url, the
  regrade-backlog doctrine: refuse to ride the paid primary; the RPC
  ladder falls to the public node). launch.parse_curve decodes
  price/raised; an undecodable account degrades to its lamports balance
  as a raised-SOL proxy (tracked, never priced). Governor
  data/tape-curve-spent.json.

RE-IGNITION (record-only): a curve flat for >=20 min that then grows
>=2 SOL within 15 min appends one row to data/tape-reignite.jsonl
(fsynced, at most 1/mint/hour) — the recorder for the future door-state
phase. NOTHING consumes it yet.

Budgets are governors, not meters (2026-07-07 doctrine): counters persist
in their spent files, a restart never refunds the day, and the allowance
accrues hourly pro-rata with a one-hour headstart (the
gradegovernor/tape-feed ration shape). Over-cap work is SHED, never
queued.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from .agbook import B58, Tail

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

STATE_FILE = "tape-state.json"
JUP_SPENT_FILE = "tape-jup-spent.json"
CURVE_SPENT_FILE = "tape-curve-spent.json"
REIGNITE_FILE = "tape-reignite.jsonl"
ADAPTER_FILE = "gmgn_telegram_adapter.jsonl"
AG_ALERTS_FILE = "ag-alerts.jsonl"
LAUNCHES_FILE = "launches.jsonl"
GRADUATIONS_FILE = "graduations.json"

SOL_MINT = "So11111111111111111111111111111111111111112"

TICK_S = 5.0                    # wallet tail + housekeeping cadence
JUP_PASS_S = 60.0
CURVE_PASS_S = 300.0
PRUNE_EVERY_S = 86_400.0
STATE_SAVE_S = 30.0
SOL_REFRESH_S = 60.0            # SOL/USD refresh cadence (sources' own TTL)
SOL_RETRY_S = 15.0              # while SOL/USD is unknown (fail-retry)

HOT_WINDOW_S = 30 * 60          # tape point this recent keeps a mint polled
JUP_BIRTH_WINDOW_S = 2 * 3600
CURVE_BIRTH_WINDOW_S = 6 * 3600
JUP_BATCH = 50                  # Price V3 protocol batch limit
CURVE_BATCH = 100               # getMultipleAccounts protocol limit
NEAR_BOND_SOL = 40.0            # a fade this deep may still graduate soon
CURVE_COMPLETE_SOL = 60.0       # near-bond curve: give jup a head start
LAUNCH_SEED_BYTES = 8 * 1024 * 1024   # ~6h of launches.jsonl on first boot

# ear mentions (flag tape.ear_mentions) — 2026-08-22: a KOL-called coin
# printed $119k->$376k in 11 min with ZERO tape points; ear-named coins in
# the $150k-$5M bands are the measured 76-97% blindness
EAR_HOT_S = 3600                # mentioned this recently: every jup pass
EAR_WARM_S = 24 * 3600          # this recently: every EAR_WARM_EVERY-th
EAR_WARM_EVERY = 10             # ~10 min at the 60s jup cadence
EAR_CAP = 2000                  # membership ceiling; oldest mention evicted

# re-ignition detector (EYE's shape: 78 min dead at 0.99 SOL, then climb)
FLAT_S = 20 * 60
FLAT_EPS_SOL = 0.25             # raised range within the flat window
JUMP_S = 15 * 60
JUMP_SOL = 2.0
REIGNITE_COOLDOWN_S = 3600.0
CURVE_HIST_KEEP = 16            # samples ≈ 80 min at 5-min cadence


def _epoch(v, now: float | None = None) -> float:
    """Adapter rows carry ISO-8601 stamps; fixtures may carry epochs."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    try:
        return datetime.fromisoformat(str(v)).timestamp()
    except (TypeError, ValueError):
        return time.time() if now is None else float(now)


# --------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------

# $10/token = a $10B mcap at the 1B pump supply — nothing real trades
# there. The house corrupt-scale guard (launch.CORRUPT_MC_LIQ, mcap study)
# judges mc/liquidity; the tape has no liquidity leg, so it uses the flat
# band. The swapped-legs whale-print class ($338M "SOL" in one row) sits
# 9 orders of magnitude above it.
PRICE_SANITY_MAX_USD = 10.0
INSANE_LOG_EVERY_S = 3600.0


class TapeStore:
    """data/tape/tape.sqlite — points(mint, t, price, src), WAL, ONE writer
    (this sidecar). The unique index doubles as the (mint, t) lookup index
    and as the dedupe that makes tail replays after rotation harmless.

    A corrupt database file is QUARANTINED (renamed .corrupt-<ts>, with
    its -wal/-shm) and rebuilt empty — a recorder that crash-loops on its
    own bad disk records nothing (the pulse doctrine). Points above
    PRICE_SANITY_MAX_USD never enter: the door-state phase will read this
    tape, and poison stored now is a bad entry later."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._insane_n = 0
        self._insane_logged_at = 0.0
        try:
            self.db = self._open()
        except sqlite3.DatabaseError as e:
            if not self._is_corrupt(e):
                raise
            stamp = int(time.time())
            for suffix in ("", "-wal", "-shm"):
                src = str(self.path) + suffix
                if os.path.exists(src):
                    os.replace(src, f"{self.path}.corrupt-{stamp}{suffix}")
            print(f"tape: STORE CORRUPT ({e!r}) — quarantined to "
                  f"{self.path.name}.corrupt-{stamp}, rebuilding empty; "
                  f"history before this boot is lost", flush=True)
            self.db = self._open()

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=10.0)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS points ("
                " mint TEXT NOT NULL, t REAL NOT NULL,"
                " price REAL NOT NULL, src TEXT NOT NULL)")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_points_mint_t"
                " ON points(mint, t, src, price)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_points_t ON points(t)")
            db.commit()
        except sqlite3.DatabaseError:
            db.close()
            raise
        return db

    @staticmethod
    def _is_corrupt(e: Exception) -> bool:
        """Corruption only — a read-only/locked/full disk must still RAISE
        (quarantining a healthy store because of permissions deletes it)."""
        msg = str(e).lower()
        return "not a database" in msg or "malformed" in msg

    def _sane(self, p: tuple, now: float) -> bool:
        try:
            price = float(p[2])
            ok = math.isfinite(price) and 0 < price <= PRICE_SANITY_MAX_USD
        except (TypeError, ValueError, IndexError):
            ok = False
        if not ok:
            self._insane_n += 1
            if now - self._insane_logged_at >= INSANE_LOG_EVERY_S:
                self._insane_logged_at = now
                print(f"tape: rejected {self._insane_n} insane point(s)"
                      f" (price outside (0, ${PRICE_SANITY_MAX_USD:.0f}]"
                      f" per token), latest {p!r}", flush=True)
        return ok

    def add(self, points: list[tuple]) -> int:
        """Insert (mint, t, price, src) rows; exact replays are ignored,
        insane prices are rejected (counted, logged at most 1/hour)."""
        now = time.time()
        points = [p for p in points if self._sane(p, now)]
        if not points:
            return 0
        before = self.db.total_changes
        self.db.executemany(
            "INSERT OR IGNORE INTO points (mint, t, price, src)"
            " VALUES (?, ?, ?, ?)", points)
        self.db.commit()
        return self.db.total_changes - before

    def points(self, mint: str, since: float = 0.0) -> list[tuple]:
        return self.db.execute(
            "SELECT t, price, src FROM points WHERE mint = ? AND t >= ?"
            " ORDER BY t", (mint, since)).fetchall()

    def hot_mints(self, since: float,
                  srcs: tuple = ("wallet",)) -> list[str]:
        """Mints with a recent point from `srcs`. Default is WALLET ONLY:
        a jup point must never extend hotness, or one poll makes the next
        poll — the set only grows and the governor saturates on stale
        coins (validator finding 2026-08-21)."""
        marks = ",".join("?" * len(srcs))
        return [r[0] for r in self.db.execute(
            f"SELECT DISTINCT mint FROM points WHERE t >= ?"
            f" AND src IN ({marks})", (since, *srcs))]

    def prune(self, older_than_t: float) -> int:
        before = self.db.total_changes
        self.db.execute("DELETE FROM points WHERE t < ?", (older_than_t,))
        self.db.commit()
        return self.db.total_changes - before

    def close(self):
        try:
            self.db.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# the governor (house pattern: gradegovernor / feeds ration shape)
# --------------------------------------------------------------------------

class CallGovernor:
    """Daily call budget with the house ration: persisted spent file (a
    restart never refunds the day — 2026-07-07 doctrine), hourly pro-rata
    accrual through the UTC day with a one-hour headstart. Every read
    comes straight from disk, so N restarts see one shared day."""

    def __init__(self, path: Path | str, day_budget: int):
        self.path = str(path)
        self.day_budget = max(0, int(day_budget or 0))

    @staticmethod
    def _day_key(now: float) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(now))

    def _read(self, now: float) -> dict:
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict) and d.get("day") == self._day_key(now):
                return {"day": d["day"],
                        "calls": max(0, int(d.get("calls") or 0))}
        except (OSError, ValueError, TypeError):
            pass
        return {"day": self._day_key(now), "calls": 0}

    def _write(self, book: dict) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(book, fh)
            fh.flush()
            os.fsync(fh.fileno())   # a torn spent file refunds a whole day
        os.replace(tmp, self.path)

    def allowed(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        g = time.gmtime(now)
        utc_s = g.tm_hour * 3600 + g.tm_min * 60 + g.tm_sec
        return self.day_budget * min(1.0, (utc_s + 3600) / 86400.0)

    def spent_today(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return self._read(now)["calls"]

    def allow(self, n: int = 1, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self._read(now)["calls"] + max(0, int(n)) <= self.allowed(now)

    def spend(self, n: int = 1, now: float | None = None) -> None:
        """Persisted immediately, BEFORE the call lands (bench doctrine)."""
        now = time.time() if now is None else now
        book = self._read(now)
        book["calls"] += max(0, int(n))
        self._write(book)


# --------------------------------------------------------------------------
# component 1 — wallet-print tape
# --------------------------------------------------------------------------

def trade_to_point(row: dict, sol_usd: float,
                   now: float | None = None) -> tuple | None:
    """One adapter wallet_trade row -> one (mint, t, price, src) point.

    price_usd = sol_amount * SOL/USD / token_amount. A row without a SOL
    leg (or when SOL/USD is unknown) falls back to the collector's own
    usd_value print. Unusable rows are None, never a guess."""
    if not isinstance(row, dict) or row.get("kind") != "wallet_trade":
        return None
    mint = row.get("mint") or ""
    try:
        tok = float(row.get("token_amount") or 0.0)
        sol = float(row.get("sol_amount") or 0.0)
        usd = float(row.get("usd_value") or 0.0)
    except (TypeError, ValueError):
        return None
    if not mint or tok <= 0:
        return None
    t = _epoch(row.get("message_at") or row.get("observed_at"), now)
    if sol > 0 and sol_usd and sol_usd > 0:
        price = sol * float(sol_usd) / tok
    elif usd > 0:
        price = usd / tok
    else:
        return None
    if not math.isfinite(price) or price <= 0:
        return None
    return (mint, t, price, "wallet")


def _restore_cursor(tail: Tail, cursor: dict | None) -> None:
    """None = first boot ever: arm at EOF, the backlog is history. Else
    offset + inode + FINGERPRINT — the fp crosses restarts so an in-place
    truncate-then-regrow that happened while down is detected, not
    silently skipped (hardening 2026-08-21)."""
    if cursor is None:
        tail.arm_to_eof()
        return
    tail.offset = int(cursor.get("offset") or 0)
    tail.inode = cursor.get("inode")
    try:
        fp = cursor.get("fp")
        if fp:
            tail._fp = bytes.fromhex(fp)
    except (TypeError, ValueError):
        pass


def _cursor_of(tail: Tail) -> dict:
    fp = tail._fp
    return {"offset": tail.offset, "inode": tail.inode,
            "fp": fp.hex() if isinstance(fp, bytes) else None}


class WalletTape:
    """Tails the adapter jsonl with the house Tail (agbook's: byte offset +
    inode + fingerprint, truncation-aware, replay-over-loss) and turns every
    wallet_trade row into a tape point. The cursor is persisted by the
    runner so restarts resume mid-file; replays dedupe in the store. The
    same pass feeds the ear book (when handed one): a non-trade row naming
    a mint is a mention — one file read serves both."""

    def __init__(self, store: TapeStore, path: Path | str,
                 cursor: dict | None = None):
        self.store = store
        self.tail = Tail(Path(path))
        _restore_cursor(self.tail, cursor)

    def drain(self, sol_usd: float, now: float | None = None,
              ears: "EarBook | None" = None) -> int:
        pts = []
        for row in self.tail.read():
            p = trade_to_point(row, sol_usd, now)
            if p is not None:
                pts.append(p)
            elif ears is not None:
                m = ear_mention(row, now)
                if m is not None:
                    ears.note(*m)
        return self.store.add(pts)

    def cursor(self) -> dict:
        return _cursor_of(self.tail)


# --------------------------------------------------------------------------
# ear mentions — the coins our ears name (flag tape.ear_mentions)
# --------------------------------------------------------------------------

def ear_mention(row: dict, now: float | None = None) -> tuple | None:
    """A non-trade row naming a valid mint = one ear mention (mint, t).

    Covers both feeds as measured 2026-08-22: adapter mention rows carry
    kind=null with feed_kind telegram_forum_topic/channel, ag-alerts rows
    carry alert_type + mint + t. Mention time prefers message_at (the true
    call time), clamped to now — a future stamp must not pin hotness."""
    if not isinstance(row, dict) or row.get("kind") == "wallet_trade":
        return None
    mint = str(row.get("mint") or "")
    if not B58.match(mint):
        return None
    now_f = time.time() if now is None else float(now)
    t = _epoch(row.get("message_at") or row.get("observed_at")
               or row.get("t"), now_f)
    return (mint, min(t, now_f))


class EarBook:
    """Mention-time-only membership for the jup poll set.

    2026-08-22: a KOL-called coin printed $119k->$376k in 11 min with
    ZERO tape points — the poll set covered wallet-hot + graduations +
    births + completions and nothing the ears named. Doctrine from the
    immortal-hot-set fix: membership is extended by MENTIONS ONLY — a
    stored jup/curve point never re-heats it — capped at `cap` (oldest
    mention evicted first) and windowed at EAR_WARM_S."""

    def __init__(self, cap: int = EAR_CAP, mentions: dict | None = None):
        self.cap = max(1, int(cap))
        self.mentions: dict[str, float] = {}
        if isinstance(mentions, dict):
            for m, t in mentions.items():
                try:
                    self.mentions[str(m)] = float(t)
                except (TypeError, ValueError):
                    continue
            self._evict()

    def note(self, mint: str, t: float) -> None:
        try:
            t = float(t)
        except (TypeError, ValueError):
            return
        if t > self.mentions.get(mint, 0.0):
            self.mentions[mint] = t
            self._evict()

    def _evict(self) -> None:
        over = len(self.mentions) - self.cap
        if over > 0:
            for m in sorted(self.mentions, key=self.mentions.get)[:over]:
                del self.mentions[m]

    def prune(self, now: float) -> None:
        self.mentions = {m: t for m, t in self.mentions.items()
                         if now - t <= EAR_WARM_S}

    def hot(self, now: float) -> list[str]:
        """Mentioned within the hour: every-pass cadence."""
        return sorted(m for m, t in self.mentions.items()
                      if 0 <= now - t <= EAR_HOT_S)

    def warm(self, now: float) -> list[str]:
        """Mentioned within the day: every EAR_WARM_EVERY-th pass, LAST in
        the target order — the first thing the ration sheds."""
        return sorted(m for m, t in self.mentions.items()
                      if EAR_HOT_S < now - t <= EAR_WARM_S)


class EarFeed:
    """Tails data/ag-alerts.jsonl (the AG collector's capture — rows carry
    mint + message_at/t) into the ear book. Same Tail + persisted-cursor
    doctrine as the wallet tape; first boot arms to EOF."""

    def __init__(self, path: Path | str, ears: EarBook,
                 cursor: dict | None = None):
        self.ears = ears
        self.tail = Tail(Path(path))
        _restore_cursor(self.tail, cursor)

    def drain(self, now: float | None = None) -> int:
        n = 0
        for row in self.tail.read():
            m = ear_mention(row, now)
            if m is not None:
                self.ears.note(*m)
                n += 1
        return n

    def cursor(self) -> dict:
        return _cursor_of(self.tail)


# --------------------------------------------------------------------------
# births — the shared launches.jsonl tail
# --------------------------------------------------------------------------

class Births:
    """Recent births from launches.jsonl. Rows land at OUTCOME time (~15
    min after t0, feedhealth doctrine) with the real birth in `t0` — so
    this is the index of coins whose watch RESOLVED, i.e. exactly the
    coins nobody is watching any more.

    The cursor is NOT persisted on purpose: the window lives in RAM, so a
    restart must re-read the recent tail (bounded at LAUNCH_SEED_BYTES) to
    rebuild it — a saved EOF cursor would boot with an empty index and
    silently skip every birth of the last hours."""

    def __init__(self, path: Path | str, cursor: dict | None = None,
                 window_s: float = CURVE_BIRTH_WINDOW_S):
        self.tail = Tail(Path(path))
        self.window_s = float(window_s)
        self.rows: dict[str, dict] = {}
        if cursor is None:
            try:
                size = os.stat(path).st_size
            except OSError:
                size = 0
            self.tail.offset = max(0, size - LAUNCH_SEED_BYTES)
        else:                       # tests: explicit start offset
            self.tail.offset = int(cursor.get("offset") or 0)
            self.tail.inode = cursor.get("inode")

    def drain(self, now: float) -> None:
        for row in self.tail.read():
            mint = row.get("mint") if isinstance(row, dict) else None
            t0 = row.get("t0") if isinstance(row, dict) else None
            if not mint or not t0:
                continue
            try:
                t0 = float(t0)
            except (TypeError, ValueError):
                continue
            if now - t0 > self.window_s:
                continue
            self.rows[mint] = {
                "t0": t0, "outcome": row.get("outcome"),
                "raised": float(row.get("raised") or 0.0)}
        if self.rows:
            self.rows = {m: r for m, r in self.rows.items()
                         if now - r["t0"] <= self.window_s}


# --------------------------------------------------------------------------
# component 2 — Jupiter batch poller
# --------------------------------------------------------------------------

class JupPoller:
    """Price V3 batches through the injected `fetch` (the runner wires the
    house sources.jup_prices — keys, pacer, cache). Chunks of 50, one
    governor call charged per chunk BEFORE it launches; over-cap chunks
    are shed, never queued."""

    def __init__(self, store: TapeStore, governor: CallGovernor,
                 births: Births, fetch, grad_path: Path | str | None = None,
                 batch: int = JUP_BATCH, ears: EarBook | None = None):
        self.store = store
        self.gov = governor
        self.births = births
        self.fetch = fetch
        self.grad_path = grad_path
        self.batch = int(batch)
        self.ears = ears
        self._passes = 0

    def _graduations(self, now: float) -> list[str]:
        if not self.grad_path:
            return []
        try:
            with open(self.grad_path, encoding="utf-8") as fh:
                raw = json.load(fh)
            return [m for m, t in raw.items()
                    if t and 0 <= now - float(t) <= JUP_BIRTH_WINDOW_S]
        except (OSError, ValueError, TypeError, AttributeError):
            return []

    def targets(self, now: float, extra_hot=(), warm: bool = False) -> list[str]:
        """Launch-minute coverage FIRST, the backlogs LAST: SOL (free
        house SOL/USD refresh), curve completions, fresh graduations,
        near-bond births, ear-hot mints (named within the hour), THEN the
        wallet-hot backlog, and ear-warm (named within the day, every
        EAR_WARM_EVERY-th pass) at the very end. When the ration bites,
        the shed falls tail-first — ear-warm, then stale wallet mints —
        never on the EYE-class first pool minute (validator finding
        2026-08-21). Hotness is wallet-print-only with the 30-min max
        age and ear membership is mention-time-only — a jup point never
        extends either. Pre-pool coins are the heartbeat's job."""
        births = [
            m for m, r in self.births.rows.items()
            if now - r["t0"] <= JUP_BIRTH_WINDOW_S
            and (r.get("outcome") == "graduated"
                 or r.get("raised", 0.0) >= NEAR_BOND_SOL)]
        ear_hot = self.ears.hot(now) if self.ears is not None else []
        ear_warm = (self.ears.warm(now)
                    if warm and self.ears is not None else [])
        ordered = ([SOL_MINT] + list(extra_hot) + self._graduations(now)
                   + births + ear_hot
                   + sorted(self.store.hot_mints(now - HOT_WINDOW_S,
                                                 ("wallet",)))
                   + ear_warm)
        return list(dict.fromkeys(m for m in ordered if m))

    async def poll(self, now: float | None = None, extra_hot=()) -> dict:
        now = time.time() if now is None else now
        self._passes += 1
        mints = self.targets(now, extra_hot,
                             warm=self._passes % EAR_WARM_EVERY == 0)
        calls = stored = shed = 0
        for i in range(0, len(mints), self.batch):
            chunk = mints[i:i + self.batch]
            if not self.gov.allow(1, now):
                shed = len(mints) - i
                break
            self.gov.spend(1, now)
            calls += 1
            res = await self.fetch(chunk) or {}
            pts = [(m, now, float(px), "jup") for m, px in res.items()
                   if m in chunk and m != SOL_MINT and px and px > 0]
            stored += self.store.add(pts)
        return {"targets": len(mints), "calls": calls,
                "stored": stored, "shed": shed}


# --------------------------------------------------------------------------
# component 3 — curve heartbeat + re-ignition recorder
# --------------------------------------------------------------------------

class CurveHeartbeat:
    """Reads bonding-curve accounts for pre-pool births and keeps the
    per-mint raised-SOL history that the re-ignition detector judges.
    `reader` is injected (the runner wires rpc.get_accounts_b64 on the
    Alchemy batch key); `addr_fn` defaults to the pump PDA derivation."""

    def __init__(self, store: TapeStore, governor: CallGovernor,
                 births: Births, reader, reignite_path: Path | str,
                 state: dict | None = None, addr_fn=None,
                 batch: int = CURVE_BATCH):
        self.store = store
        self.gov = governor
        self.births = births
        self.reader = reader
        self.reignite_path = str(reignite_path)
        self.state = state if isinstance(state, dict) else {}
        self.addr_fn = addr_fn
        self.batch = int(batch)

    # ---- targets

    def _active(self, mint: str, now: float) -> bool:
        st = self.state.get(mint)
        try:
            hist = st["hist"]
            recent = [r for t, r in hist if now - t <= HOT_WINDOW_S]
            return len(recent) >= 2 and max(recent) - min(recent) > 0.01
        except (TypeError, KeyError, ValueError):
            return False

    def targets(self, now: float) -> list[str]:
        rows = [
            (m, r) for m, r in self.births.rows.items()
            if now - r["t0"] <= CURVE_BIRTH_WINDOW_S
            and r.get("outcome") != "graduated"
            and not (self.state.get(m) or {}).get("complete")]
        rows.sort(key=lambda mr: (0 if self._active(mr[0], now) else 1,
                                  now - mr[1]["t0"]))
        return [m for m, _ in rows]

    def completed(self, now: float) -> list[str]:
        """Curves seen complete recently — jup's cue to start pricing the
        pool the moment it opens (EYE's graduation minute)."""
        out = []
        for m, st in self.state.items():
            try:
                if st.get("complete") and \
                        now - float(st.get("complete_at") or 0) \
                        <= JUP_BIRTH_WINDOW_S:
                    out.append(m)
            except (TypeError, ValueError):
                continue
        return sorted(out)

    # ---- the beat

    async def beat(self, now: float | None = None,
                   sol_usd: float = 0.0) -> dict:
        from .launch import parse_curve
        if self.addr_fn is None:
            from .launch import curve_address
            self.addr_fn = curve_address
        now = time.time() if now is None else now
        mints = self.targets(now)
        calls = stored = shed = fired = 0
        for i in range(0, len(mints), self.batch):
            chunk = mints[i:i + self.batch]
            if not self.gov.allow(1, now):
                shed = len(mints) - i
                break
            self.gov.spend(1, now)
            calls += 1
            accounts = await self.reader([self.addr_fn(m) for m in chunk])
            for m, acct in zip(chunk, accounts or []):
                if not isinstance(acct, dict):
                    continue                    # closed/unknown account
                parsed = None
                data = acct.get("data")
                if isinstance(data, (list, tuple)) and data:
                    parsed = parse_curve(data[0])
                if parsed:
                    raised = float(parsed["sol_raised"])
                    price = (float(parsed["price_sol"]) * sol_usd
                             if sol_usd and sol_usd > 0 else 0.0)
                    complete = (bool(parsed["complete"])
                                or raised >= CURVE_COMPLETE_SOL)
                else:
                    # layout uncertainty: not a pump-shaped curve account.
                    # The lamports balance is the raised-SOL proxy — good
                    # enough for the re-ignition detector, never a price.
                    raised = float(acct.get("lamports") or 0) / 1e9
                    price, complete = 0.0, False
                st = self.state.get(m)
                if not isinstance(st, dict):
                    st = {"hist": [], "fired_at": 0.0}
                    self.state[m] = st
                if complete and not st.get("complete"):
                    st["complete"] = True
                    st["complete_at"] = now
                if price > 0 and price != st.get("last_price"):
                    stored += self.store.add([(m, now, price, "curve")])
                    st["last_price"] = price
                fired += self._note(m, st, now, raised,
                                    proxy=parsed is None)
        self._evict(now)
        return {"targets": len(mints), "calls": calls, "stored": stored,
                "shed": shed, "reignites": fired}

    def _evict(self, now: float) -> None:
        for m in [m for m, r in list(self.state.items())
                  if m not in self.births.rows]:
            self.state.pop(m, None)

    # ---- re-ignition

    def _note(self, mint: str, st: dict, now: float, raised: float,
              proxy: bool = False) -> int:
        """Flat >=20 min, then >=2 SOL of growth within 15 min => one
        recorded row per mint per hour. Corrupt state resets, never
        crashes — the recorder must outlive its own bad disk."""
        try:
            hist = st.setdefault("hist", [])
            hist.append([float(now), float(raised)])
            del hist[:-CURVE_HIST_KEEP]
            base = None
            for t, r in reversed(hist[:-1]):
                if now - t >= JUMP_S:
                    base = (float(t), float(r))
                    break
            if base is None or raised - base[1] < JUMP_SOL:
                return 0
            flat = [(float(t), float(r)) for t, r in hist
                    if base[0] - FLAT_S <= t <= base[0]]
            if not flat or base[0] - flat[0][0] < FLAT_S * 0.9:
                return 0                        # not enough flat history yet
            lows = [r for _, r in flat]
            if max(lows) - min(lows) > FLAT_EPS_SOL:
                return 0                        # it was drifting, not dead
            if now - float(st.get("fired_at") or 0.0) < REIGNITE_COOLDOWN_S:
                return 0
            st["fired_at"] = now
            self._fire(mint, now, {
                "raised": round(raised, 4), "raised_base": round(base[1], 4),
                "jump_sol": round(raised - base[1], 4),
                "jump_s": round(now - base[0], 1),
                "flat_span_s": round(base[0] - flat[0][0], 1),
                "flat_range_sol": round(max(lows) - min(lows), 4),
                "proxy": bool(proxy)})
            return 1
        except Exception:
            st.clear()
            st.update({"hist": [], "fired_at": 0.0})
            return 0

    def _fire(self, mint: str, now: float, evidence: dict) -> None:
        row = {"t": round(now, 3), "mint": mint, "kind": "reignite",
               "evidence": evidence}
        with open(self.reignite_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
            fh.flush()
            os.fsync(fh.fileno())


# --------------------------------------------------------------------------
# the runner
# --------------------------------------------------------------------------

def _wire_jupiter(cfg) -> None:
    """The house Jupiter lanes, exactly as the standalone nightly wires
    them (selfaudit.configure_jupiter_for_audit) — keys from config only."""
    from . import sources as S
    from .jupiter_priority import (
        DEVELOPER, FREE_CANDIDATES, FREE_DUST_A, FREE_DUST_B)
    S.JUPITER_KEY = str(getattr(cfg, "jupiter_key", "") or "")
    S.JUPITER_KEY_2 = str(getattr(cfg, "jupiter_key_2", "") or "")
    jcfg = getattr(cfg, "jupiter", object())
    free_keys = list(getattr(jcfg, "free_keys", []) or [])[:3]
    free_keys += [""] * (3 - len(free_keys))
    S.configure_jupiter({
        DEVELOPER: str(getattr(jcfg, "developer_key", "") or ""),
        FREE_CANDIDATES: str(free_keys[0] or ""),
        FREE_DUST_A: str(free_keys[1] or ""),
        FREE_DUST_B: str(free_keys[2] or ""),
    }, developer_rps=float(getattr(jcfg, "developer_rps", 9.0)),
        free_rps=float(getattr(jcfg, "free_rps", 1.0)),
        max_in_flight=int(getattr(jcfg, "max_in_flight", 16)))


def _curve_reader(cfg, say):
    """rpc.get_accounts_b64 on the Alchemy batch key — sweeps/experiments
    ride key 3 (regrade-backlog doctrine). No key, no heartbeat: this
    sidecar never rides the paid primary."""
    url = str(getattr(getattr(cfg, "alchemy", None), "batch_url", "") or "")
    if not url:
        return None
    from .rpc import Rpc
    return Rpc(url, say=say).get_accounts_b64


def _load_state(path: Path) -> tuple[dict, bool]:
    """(state, lost): lost=True means the file EXISTED but was unreadable —
    the caller must say so loudly, a silent cursor loss is a silent gap."""
    try:
        d = json.loads(path.read_text())
        return (d, False) if isinstance(d, dict) else ({}, True)
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        return {}, True


def _save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(state))
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(path)


class Runner:
    def __init__(self, cfg, data_dir: Path | None = None):
        tcfg = getattr(cfg, "tape", object())
        data = data_dir or Path(str(getattr(cfg, "data_dir", "data")))
        if not data.is_absolute():
            data = ROOT / data
        self.data = data
        self.state_path = data / STATE_FILE
        state, lost = _load_state(self.state_path)
        if lost:
            self._say(f"CURSOR LOST ({STATE_FILE} unreadable) — arming the"
                      " wallet tail at EOF; prints between the last save"
                      " and now are a GAP")
        self.store = TapeStore(data / "tape" / "tape.sqlite")
        self.retention_s = 86_400.0 * float(
            getattr(tcfg, "retention_days", 14) or 14)
        self.wallet = WalletTape(self.store, data / ADAPTER_FILE,
                                 state.get("adapter"))
        self.births = Births(data / LAUNCHES_FILE)   # always re-seeded
        self.ears = None
        self.earfeed = None
        if bool(getattr(tcfg, "ear_mentions", False)):
            # membership survives restarts (mention times, <= EAR_CAP)
            self.ears = EarBook(mentions=state.get("ears"))
            self.earfeed = EarFeed(data / AG_ALERTS_FILE, self.ears,
                                   state.get("ag"))
        self.jup = None
        self.curve = None
        if bool(getattr(tcfg, "jup_polls", False)):
            _wire_jupiter(cfg)
            from . import sources as S
            gov = CallGovernor(data / JUP_SPENT_FILE,
                               getattr(tcfg, "jup_day_call_budget", 60_000))

            async def fetch(mints):
                return await S.jup_prices(mints, priority="background")

            self.jup = JupPoller(self.store, gov, self.births, fetch,
                                 grad_path=data / GRADUATIONS_FILE,
                                 ears=self.ears)
        if bool(getattr(tcfg, "curve_heartbeat", False)):
            reader = _curve_reader(cfg, self._say)
            if reader is None:
                self._say("tape: curve heartbeat ON but alchemy.batch_url"
                          " is empty — refusing to ride the paid primary;"
                          " heartbeat idle")
            else:
                gov = CallGovernor(
                    data / CURVE_SPENT_FILE,
                    getattr(tcfg, "curve_day_call_budget", 8_000))
                self.curve = CurveHeartbeat(
                    self.store, gov, self.births, reader,
                    data / REIGNITE_FILE, state=state.get("curve"))
        # SOL/USD refreshes ride the same spent file as the jup polls so
        # the meters see EVERY Price V3 spender (validator: ~5.7k/day
        # worst case was invisible). Accounting only, never a gate —
        # SOL/USD is load-bearing for wallet prints (fail-open doctrine).
        self.sol_meter = CallGovernor(
            data / JUP_SPENT_FILE,
            getattr(tcfg, "jup_day_call_budget", 60_000))
        self._sol_cache = (0.0, 0.0)         # (price, refreshed_at)
        self._next_jup = 0.0
        self._next_curve = 0.0
        self._next_prune = float(state.get("next_prune") or 0.0)
        self._last_save = 0.0
        self._oops_at: dict[str, float] = {}

    @staticmethod
    def _say(msg: str) -> None:
        print(f"tape: {msg}", flush=True)

    def _oops(self, stage: str, exc: Exception, now: float) -> None:
        """A failed stage degrades THIS pass and logs (rate-limited); it
        must never kill the process — the daemon's 3-day zombie was one
        uncaught error away from exactly this loop."""
        if now - self._oops_at.get(stage, 0.0) >= 300.0:
            self._oops_at[stage] = now
            self._say(f"PASS DEGRADED ({stage}): {exc!r} — continuing")

    async def _sol_usd(self, now: float) -> float:
        """House SOL/USD (sources.sol_price), refreshed at most every
        SOL_REFRESH_S (SOL_RETRY_S while unknown); each refresh attempt is
        charged to the jup spent file BEFORE it launches."""
        price, at = self._sol_cache
        ttl = SOL_REFRESH_S if price > 0 else SOL_RETRY_S
        if now - at < ttl:
            return price
        self._sol_cache = (price, now)       # stamp the attempt, not success
        self.sol_meter.spend(1, now)
        try:
            from . import sources as S
            p = float(await S.sol_price() or 0.0)
        except Exception as e:
            self._oops("sol_price", e, now)
            p = 0.0
        if p > 0:
            self._sol_cache = (p, now)
        return p or price

    def save(self, now: float) -> None:
        state = {"adapter": self.wallet.cursor(),
                 "next_prune": self._next_prune, "saved_at": now}
        if self.curve is not None:
            state["curve"] = self.curve.state
        if self.ears is not None:
            state["ears"] = self.ears.mentions
            state["ag"] = self.earfeed.cursor()
        _save_state(self.state_path, state)
        self._last_save = now

    async def pass_once(self, now: float | None = None) -> None:
        """One tick. Every stage is guarded independently: a bad pass in
        one source degrades that source for this pass and the rest keep
        recording — one exception must never kill the recorder."""
        now = time.time() if now is None else now
        sol = await self._sol_usd(now)
        try:
            n = self.wallet.drain(sol, now, ears=self.ears)
            if n:
                self._say(f"{n} wallet prints")
        except Exception as e:
            self._oops("wallet", e, now)
        if self.earfeed is not None:
            try:
                self.earfeed.drain(now)
                self.ears.prune(now)
            except Exception as e:
                self._oops("ears", e, now)
        if self.jup is not None and now >= self._next_jup:
            self._next_jup = now + JUP_PASS_S
            try:
                self.births.drain(now)
                extra = self.curve.completed(now) if self.curve else ()
                res = await self.jup.poll(now, extra_hot=extra)
                self._say(f"jup {res['stored']} pts / {res['targets']}"
                          f" targets ({res['calls']} calls,"
                          f" shed {res['shed']})")
            except Exception as e:
                self._oops("jup", e, now)
        if self.curve is not None and now >= self._next_curve:
            self._next_curve = now + CURVE_PASS_S
            try:
                self.births.drain(now)
                res = await self.curve.beat(now, sol)
                self._say(f"curve {res['stored']} pts / {res['targets']}"
                          f" curves ({res['calls']} calls,"
                          f" shed {res['shed']},"
                          f" reignites {res['reignites']})")
            except Exception as e:
                self._oops("curve", e, now)
        if now >= self._next_prune:
            self._next_prune = now + PRUNE_EVERY_S
            try:
                gone = self.store.prune(now - self.retention_s)
                self._say(f"pruned {gone} points past retention")
            except Exception as e:
                self._oops("prune", e, now)
        if now - self._last_save >= STATE_SAVE_S:
            try:
                self.save(now)
            except Exception as e:
                self._oops("save", e, now)


async def _run(args) -> int:
    from . import config as mh_config
    cfg = mh_config.load(args.config)
    while not bool(getattr(getattr(cfg, "tape", object()),
                           "enabled", False)):
        print("tape: disabled (config tape.enabled) — idle", flush=True)
        if not args.loop:
            return 0
        await asyncio.sleep(60.0)
        cfg = mh_config.load(args.config)
    runner = Runner(cfg)
    print("tape: recording (jup="
          f"{'on' if runner.jup else 'off'}, curve="
          f"{'on' if runner.curve else 'off'})", flush=True)
    try:
        while True:
            await runner.pass_once()
            if not args.loop:
                break
            await asyncio.sleep(args.interval)
    finally:
        runner.save(time.time())
        runner.store.close()
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m memehound.mcaptape",
        description="The tape — market-cap/price recorder sidecar."
                    " Reads data/ feeds, writes data/tape/tape.sqlite;"
                    " trades nothing, decides nothing.")
    ap.add_argument("--loop", action="store_true", help="run forever (service)")
    ap.add_argument("--interval", type=float, default=TICK_S)
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    args = ap.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
