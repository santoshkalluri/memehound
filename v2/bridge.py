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
import hashlib
import json
import os
import signal
import time

from datetime import datetime

from .contract import Event, make_fields
from .spine import Spine
from .tokenbook import TokenBook
from .walletbook import CIELO, GMGN_TG, OWN_WS, WalletBook

SNAPSHOT_EVERY_S = 60.0        # small derived exports (blocked/hot/transports)
BOOK_SNAPSHOT_EVERY_S = 900.0  # the full Token Book (~100s of MB): cursors
                               # persist ONLY alongside it, so a crash replays
                               # the gap instead of losing it
TICK_EVERY_S = 300.0
# Lineage idempotency (audit 2026-09-21 finding 3; first written up
# 2026-08-10, v2books finding 12): every (mint, outcome) counts ONCE, keyed
# in lineage.json beside the counters it feeds — one atomic write, so a
# replayed launch row (cursor lag, rotation reread, crash) never inflates a
# creator's or funder's tally. Keys are pruned by age and capped by count.
LINEAGE_KEY_KEEP_S = 2 * 86400     # replay window is <=15 min of cursor lag
                                   # or one reread of the current file
LINEAGE_KEYS_MAX = 120_000
EAR_UNGRADED_FRESH_S = 48 * 3600   # an ear wallet stays a grading candidate…
EAR_UNGRADED_CAP = 400             # …this long; newest-first, capped

# v1's own Helius subscriptions, mirrored so the Cielo tier can avoid them
# (Cielo is a separate free tracker; a seat spent on a wallet we already
# stream buys no coverage). Mirrors app.py:1319-1354 — copy roster
# (tracked.json, priority 0), sensors (sensors.json, 50), slow roster
# (slow-tracked.json, 10) and the watch tier (80).
STREAM_ROSTERS = ("tracked.json", "sensors.json", "slow-tracked.json")
# config.yaml tracker.watch_tier_max. Duplicated rather than imported: v2 is
# deliberately stdlib-only and reads no v1 config. projectmap/verify_page.py
# asserts this against the live config, so drift fails the guard. Since
# 2026-08-04 these constants are FALLBACK-only: v1 exports its actual picks
# to data/watch-tier.json and compute_streamed prefers that file.
WATCH_TIER_MAX = 1000              # mirrors tracker.watch_tier_max (500->600
                                   # 2026-08-04; fallback synced 2026-08-05
                                   # when verify_page flagged the drift;
                                   # 600->1000 at the 2026-08-12 deploy,
                                   # constant and config moved together)
WATCH_TIER_MIN_CLOSED = 3          # app.py watch-tier quality bar


def read_roster_file(data_dir: str, name: str) -> set:
    """A v1 roster file as a set: a {wallet: state} map or a bare list.

    An unreadable file yields the EMPTY set rather than raising. For the
    streamed set that is the safe direction: a roster we cannot read makes
    its wallets look un-streamed, which only ever protects them.
    """
    try:
        with open(os.path.join(data_dir, name), encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return set()
    if isinstance(data, dict):
        return {str(w) for w in data}
    return {str(w.get("wallet") if isinstance(w, dict) else w)
            for w in data or ()}


def compute_streamed(data_dir: str, graded: dict | None = None) -> set:
    """v1's own Helius subscription set — the ONE implementation of the rule.

    Mirrors app.py:1319-1354: the copy roster (tracked.json, priority 0), the
    sensors (sensors.json, 50), the slow roster (slow-tracked.json, 10) and
    the watch tier — the top WATCH_TIER_MAX of graded.json by `net_sol`, kept
    to wallets with a positive `net_sol` and at least WATCH_TIER_MIN_CLOSED
    closed trades (priority 80).

    v1 exports its ACTUAL watch-tier picks to data/watch-tier.json at every
    daemon start (2026-08-04, activity-aware selection). When that file is
    readable it IS the truth and wins outright — the net_sol mirror below
    cannot reproduce activity ranking and survives only as the fallback for
    a missing/corrupt export (same safe direction as before: wallets look
    un-streamed, which only ever protects them from seat loss — while a
    fabricated "streamed" reading is impossible because the file is written
    atomically by the one process that owns the subscriptions).

    With no export file, raises if graded.json cannot be read. Every caller
    MUST treat that as "nothing is known to be streamed" and fall back to its
    safest behaviour; a silently empty set here is how Cielo seats get spent
    on wallets we already stream, and how a Cielo-only wallet could get
    deleted.

    Used by `Bridge._recompute_streamed` (which tier gets a Cielo seat) and by
    `memehound.cielo_sync.read_streamed` (which copy-roster wallets may be
    freed from a Cielo seat). They MUST agree: if the allocator says a wallet
    is streamed and so does not deserve a seat, the sync has to be allowed to
    take that seat back.
    """
    already = set()
    for name in STREAM_ROSTERS:
        already |= read_roster_file(data_dir, name)
    try:
        with open(os.path.join(data_dir, "watch-tier.json"),
                  encoding="utf-8") as fh:
            watch = {str(w) for w in json.load(fh)["watch"]}
        return already | watch
    except Exception:
        pass
    if graded is None:
        with open(os.path.join(data_dir, "graded.json"), encoding="utf-8") as fh:
            graded = json.load(fh)
    ranked = sorted(
        ((w, float(g.get("net_sol") or 0.0)) for w, g in graded.items()
         if w not in already and float(g.get("net_sol") or 0.0) > 0
         and int(g.get("closed_trades") or 0) >= WATCH_TIER_MIN_CLOSED),
        key=lambda kv: kv[1], reverse=True)
    return already | {w for w, _ in ranked[:WATCH_TIER_MAX]}


# forensics doctrine (mirrors memehound/forensics.py `blocked`):
CREATOR_RUGS_BLOCK = 1
CREATOR_DEATHS_BLOCK = 3
FUNDER_RUGS_BLOCK = 2

# TG alert_types -> spine kinds (REPROMOTE_KINDS members ignite the book)
TG_KIND = {
    "fdv_surge": "fdv_surge", "smart_money": "smart_buy", "kol": "kol_buy",
    "kol_fomo": "kol_buy", "dex_screener_social": "paid_dex_update",
    "cto": "cto_signal", "dex_paid": "paid_dex_update",
    "pump_dev_sold": "dev_sold", "pump_dev_bought": "dev_bought",
    "new_pool": "new_pool", "pump_completed": "pump_completed",
    "pump_koth": "koth", "lp_burn": "lp_burn",
    # Solbix Community Calls: a caller nomination, and the later X-milestone
    # outcome for that same call. Neither is in REPROMOTE_KINDS — a single
    # community call must not ignite the book on its own; it counts as one
    # more source in the overlap window.
    "solbix_call": "community_call", "solbix_outcome": "call_outcome",
}


def _epoch(ts) -> float | None:
    """Adapter rows carry ISO strings; v1 rows carry epochs. Accept both."""
    if ts is None:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except Exception:
        return None


class Tail:
    """Cursor-tracked line tailer. Rotation-aware: a new inode or a file
    shorter than our offset means the file was rotated/truncated — reread
    from zero and let spine dedup absorb the overlap.

    cold attack C3.2 (2026-09-21, round 4): the file is opened FIRST and
    judged by ``os.fstat`` of that handle, so a rotation between a stat
    and the open can no longer land the old offset on the new file (rows
    of both generations lost or read twice unflagged); the handle pins
    the generation whose inode and offset are recorded, so a second
    rotation while the rotated-out file is drained is traced on the next
    pass instead of skewing the cursor. ``state["tail"]`` fingerprints
    the last bytes read; when the inode matches but those bytes do not
    (ext4 hands a freed inode to the newest file after 3+ rotations were
    missed) the file is treated as an untraceable rotation, never as
    "same file, grown"."""

    TAIL_FINGERPRINT_BYTES = 64

    def __init__(self, path: str, state: dict):
        self.path = path
        self.state = state  # {"inode": int, "offset": int, "tail": str}
        # cold attack C-1 (2026-09-21): True while the line just yielded
        # by read_new() is one this Tail cannot vouch it has NOT read
        # before — a reread below the persisted offset after a rewind
        # (new inode, truncation), a rotated generation it cannot trace,
        # or the whole file when the cursor was lost. A line past the
        # persisted offset is a first read, whatever its age. Consumers
        # that do not care keep iterating plain lines as before.
        self.replay = False

    @classmethod
    def _fingerprint(cls, fh, offset: int) -> str:
        n = min(offset, cls.TAIL_FINGERPRINT_BYTES)
        if n <= 0:
            return ""
        fh.seek(offset - n)
        return hashlib.sha1(fh.read(n)).hexdigest()[:16]

    def _same_generation(self, fh, st) -> bool:
        """The open handle is the file the cursor was recorded on: same
        inode, at least as long as the offset, and the bytes just below
        the offset are the ones read last (when a fingerprint exists)."""
        if st.st_ino != self.state.get("inode"):
            return False
        offset = self.state.get("offset", 0)
        if st.st_size < offset:
            return False
        want = self.state.get("tail")
        if want and offset > 0:
            return self._fingerprint(fh, offset) == want
        return True

    def read_new(self):
        self.replay = False
        try:
            fh = open(self.path, "rb")
        except FileNotFoundError:
            return
        with fh:
            st = os.fstat(fh.fileno())
            replay_below = 0        # C-1: bytes of this file already read once
            if not self._same_generation(fh, st):
                if self.state.get("inode") is None:
                    # lost (or first) cursor: nothing says how much of the
                    # file was read before, so all of it counts as a reread
                    replay_below = st.st_size
                else:
                    # rotation (or an inode reused by a newer generation):
                    # drain the unread tail of the rotated-out file first —
                    # if the bridge was down across a rotation, that tail
                    # is otherwise lost
                    traced = yield from self._drain_rotated()
                    if not traced:
                        # tracked inode gone (compaction, 3+ rotations): the
                        # new file may hold what we already read up to offset
                        replay_below = self.state.get("offset", 0)
                self.state["inode"] = st.st_ino
                self.state["offset"] = 0
                self.state["tail"] = ""
            offset = self.state.get("offset", 0)
            if st.st_size == offset:
                self.replay = False
                return
            # rolling copy of the last bytes below the cursor: the
            # fingerprint of what was read last, kept per line so an
            # interrupted pass leaves offset and fingerprint in step
            n = self.TAIL_FINGERPRINT_BYTES
            fh.seek(max(0, offset - n))
            tail = fh.read(offset - max(0, offset - n))
            fh.seek(offset)
            while True:
                start = self.state.get("offset", 0)
                raw = fh.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    break  # torn tail mid-append; retry next pass
                self.state["offset"] = fh.tell()
                tail = (tail + raw)[-n:]
                self.state["tail"] = hashlib.sha1(tail).hexdigest()[:16]
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self.replay = start < replay_below
                    yield line
        self.replay = False

    def _drain_rotated(self):
        """Drain rotated-out generations before resetting the cursor. v1 now
        keeps two (.old.1 older, .old newer). Wherever our tracked inode is
        found, read its tail from the cursor, then every newer generation in
        full. If the tracked file is gone (3+ rotations missed), fall back to
        the reread-from-zero doctrine — spine dedup absorbs the overlap.
        Returns True when the tracked inode was found (every line yielded
        was a first read), False when it was not (C-1: those lines, and the
        new file up to the old offset, are flagged as replays)."""
        tracked = self.state.get("inode")
        offset = self.state.get("offset", 0)
        old1, old = self.path + ".old.1", self.path + ".old"

        def ino(p):
            try:
                return os.stat(p).st_ino
            except OSError:
                return None

        self.replay = False
        if ino(old) == tracked and self._generation_matches(old, offset):
            yield from self._read_final(old, offset)
            return True
        if ino(old1) == tracked and self._generation_matches(old1, offset):
            yield from self._read_final(old1, offset)
            yield from self._read_final(old, 0)
            return True
        if tracked is not None:
            self.replay = True
            yield from self._read_final(old1, 0)
            yield from self._read_final(old, 0)
        return False

    def _generation_matches(self, path: str, offset: int) -> bool:
        """A rotated-out file with our inode is ours only if the bytes
        below the offset are the ones we read (inode reuse otherwise)."""
        want = self.state.get("tail")
        if not want or offset <= 0:
            return True
        try:
            with open(path, "rb") as fh:
                if os.fstat(fh.fileno()).st_size < offset:
                    return False
                return self._fingerprint(fh, offset) == want
        except OSError:
            return False

    @staticmethod
    def _read_final(path, offset):
        """Read a finished (rotated) file from offset — no torn-tail retry."""
        try:
            if os.stat(path).st_size <= offset:
                return
        except OSError:
            return
        with open(path, encoding="utf-8", errors="replace") as fh:
            fh.seek(offset)
            for line in fh:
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
                          "creator": d.get("creator"),
                          "funder": d.get("funder")})


def tg_to_event(line: str) -> Event | None:
    """GMGN Telegram adapter nomination row -> spine event."""
    try:
        d = json.loads(line)
    except Exception:
        return None
    mint = d.get("mint") or (d.get("mints") or [None])[0]
    wallet = d.get("wallet")
    if not mint and not wallet:
        return None
    source = d.get("source") or d.get("provider") or "gmgn_tg"
    if not isinstance(source, str) or not source:
        source = "gmgn_tg"
    msg_at = _epoch(d.get("message_at"))
    obs_at = _epoch(d.get("observed_at")) or msg_at or time.time()
    kinds = [TG_KIND[a] for a in (d.get("alert_types") or []) if a in TG_KIND]
    row_kind = d.get("kind")
    kind = kinds[0] if kinds else (row_kind if isinstance(row_kind, str) else None)
    if kind is None:
        # forum-topic lanes (CTO, KOL FOMO, DEX Screener Social...) carry the
        # signal in the lane title, not in parsed alert_types
        title = (d.get("feed_title") or "").lower()
        for frag, k in (("cto", "cto_signal"), ("kol", "kol_buy"),
                        ("dex screener social", "paid_dex_update"),
                        ("king of the hill", "koth"),
                        ("completed", "pump_completed")):
            if frag in title:
                kind = k
                break
    kind = kind or ("wallet_trade" if wallet and not mint else "tg_nomination")
    ev_fields = {}
    for k in ("market_cap_usd", "liquidity_usd", "holders", "richness_score",
              # gmgn rich lines — RECORD-ONLY: the book keeps latest-per-mint
              # for the ledger to judge later; nothing gates or sizes on these
              "txs_5m", "volume_5m_usd",
              "change_5m_pct", "change_1h_pct", "change_6h_pct",
              "top10_holder_pct", "progress_pct",
              "nomint", "blacklist", "burned", "renounced",
              "dev_buy_sol", "dev_sell_sol",
              "dev_holding_before_pct", "dev_holding_after_pct",
              "dev_balance_sol", "dev_balance_usd", "dev_wealth",
              "rug_prob_pct", "kol_buy_count", "kol_inflow_usd",
              "kol_inflow_sol", "kol_buys", "kol_sells", "dex_spend_usd",
              # Solbix: caller track record + the call/outcome market caps
              "caller_avg_x", "outcome_x", "mc_when_called_usd", "mc_now_usd"):
        if d.get(k) is not None:
            ev_fields[k] = d[k]
    return Event(kind=kind, source=source,
                 observed_at=obs_at, source_time=msg_at, mint=mint,
                 wallet=wallet,
                 sig=d.get("sig") if isinstance(d.get("sig"), str) and d.get("sig") else None,
                 fields=make_fields(source, seen_at=obs_at, **ev_fields),
                 payload={"channel": d.get("channel"),
                          "feed_key": d.get("feed_key"),
                          "feed_title": d.get("feed_title"),
                          "feed_kind": d.get("feed_kind"),
                          "topic_id": d.get("topic_id"),
                          "topic_title": d.get("topic_title"),
                          "alert_types": d.get("alert_types"),
                          "wallet": wallet,
                          "side": d.get("side"),
                          "symbol": d.get("symbol"),
                          "token_amount": d.get("token_amount"),
                          "sol_amount": d.get("sol_amount"),
                          "usd_value": d.get("usd_value"),
                          "platform": d.get("platform"),
                          "age": d.get("age"),
                          "caller": d.get("caller"),
                          "caller_avg_x": d.get("caller_avg_x"),
                          "caller_total_calls": d.get("caller_total_calls"),
                          "outcome_x": d.get("outcome_x"),
                          "outcome_elapsed_s": d.get("outcome_elapsed_s"),
                          "mc_when_called_usd": d.get("mc_when_called_usd"),
                          "mc_now_usd": d.get("mc_now_usd")})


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
            # the TG ear: flows the moment the adapter starts writing
            "tg": (Tail(os.path.join(data_dir, "gmgn_telegram_adapter.jsonl"),
                        self.cursors.setdefault("tg", {})),
                   tg_to_event),
        }
        self.spine = Spine()          # v1 files ARE the journal; no second copy
        self.book = TokenBook.load(self.book_path)
        self.lineage_path = os.path.join(state_dir, "lineage.json")
        self.blocked_path = os.path.join(state_dir, "blocked.json")
        self.walletbook_path = os.path.join(state_dir, "walletbook.jsonl")
        self.transports_path = os.path.join(state_dir, "transports.json")
        self.lineage = self._load_lineage()
        self.lineage_stale_skipped = 0      # C1: rows too old to count
        self.lineage_book_skipped = 0       # C3.1: the book already carried it
        self._replay = False                # C-1: row in flight is a reread
        # C1: a double count needs prior counts to exist. A bridge whose
        # lineage came back EMPTY (first-ever start, or lineage.json lost
        # along with its counters) counts every row once; one that loaded
        # counts skips rows older than the key window (see _on_launch)
        self._lineage_loaded = any(
            bool(self.lineage.get(k)) for k in ("creators", "funders",
                                                "counted"))
        self.wallets = WalletBook.load(self.walletbook_path)
        self.spine.subscribe(self.book.on_event)
        self.spine.subscribe(self._on_launch)
        self.spine.subscribe(self._on_wallet)
        self._last_snapshot = 0.0
        self._last_book_snapshot = time.time()  # relative to process start
        self._last_tick = 0.0
        self._dirty = 0
        self._stop_requested = False
        # Wallets v1 already streams itself. Filled by seed_wallets(), which
        # the first tick calls before the first snapshot — but a bare set()
        # here would silently hand Cielo wallets we already stream if that
        # order ever changed, so it is computed up front instead.
        self._streamed: set[str] = set()
        self._recompute_streamed()

    # -- wallet sightings from any ear (TG wallet-track, Cielo, ...) -----------
    def _on_wallet(self, ev: Event) -> None:
        if not ev.wallet:
            return
        self.wallets.see(ev.wallet, now=ev.observed_at)
        if ev.kind in ("trade", "smart_buy", "kol_buy", "wallet_trade"):
            row = self.wallets.get(ev.wallet)
            prev = row.get("last_trade_at")
            self.wallets.note_trade(ev.wallet, now=ev.observed_at)
            # seam #5: first trade after a long sleep -> wildcard request
            # (warden `serve` consumes the queue; never auto-copies)
            from .walletbook import DORMANT_AFTER_D
            if prev and ev.observed_at - prev > DORMANT_AFTER_D * 86400:
                self._enqueue_wildcard(ev.wallet, ev.observed_at,
                                       f"wake after {(ev.observed_at - prev) / 86400:.0f}d")

    def _enqueue_wildcard(self, wallet: str, ts: float, reason: str) -> None:
        path = os.path.join(self.state_dir, "wildcard-queue.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"t": ts, "wallet": wallet,
                                 "reason": reason}) + "\n")

    # -- seam #4-lite: live mirror of scout grades ------------------------------
    def _maybe_reload_grades(self) -> bool:
        """graded.json is rewritten by the scout; when its mtime moves,
        re-mirror so lanes/transports track scout decisions automatically.
        Returns True when a re-mirror actually happened."""
        path = os.path.join(self.data_dir, "graded.json")
        try:
            mtime = os.stat(path).st_mtime
        except FileNotFoundError:
            return False
        if mtime == getattr(self, "_graded_mtime", None):
            return False
        self._graded_mtime = mtime
        self.seed_wallets()
        return True

    # -- what v1 already streams (so Cielo does not pay for it twice) -----------
    def _read_roster(self, name: str) -> set:
        """A {wallet: state} map or a bare list of wallets, as a set."""
        return read_roster_file(self.data_dir, name)

    def _recompute_streamed(self, graded: dict | None = None) -> set:
        """Reproduce v1's own Helius subscription set (app.py:1319-1354).

        A read failure KEEPS the previous set rather than shrinking it: an
        empty set silently means "nothing is streamed", which would refill
        Cielo with the very wallets this exists to keep out.
        """
        try:
            self._streamed = compute_streamed(self.data_dir, graded)
        except Exception:
            pass
        return self._streamed

    # -- seed the Wallet Book from v1's earned corpus ----------------------------
    def seed_wallets(self) -> dict:
        """Import graded.json/tracked.json/sensors.json (read-only) so lanes,
        grades and transport tiers exist before external wallet feeds arrive."""
        counts = {"graded": 0, "tracked": 0, "sensors": 0}
        graded: dict | None = None
        path = os.path.join(self.data_dir, "graded.json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                graded = json.load(fh)
            for w, g in graded.items():
                ts = g.get("graded_at") or g.get("at")
                self.wallets.see(w, now=ts)
                if g.get("at"):
                    self.wallets.note_trade(w, now=float(g["at"]))
                closed = int(g.get("closed_trades") or 0)
                self.wallets.note_grade(
                    w, passed=bool(g.get("passed")),
                    net_sol=float(g.get("net_sol") or 0.0),
                    win_rate=float(g.get("win_rate") or
                                   ((g.get("wins") or 0) / closed if closed else 0.0)),
                    closed=closed, now=ts)
                counts["graded"] += 1
        for name in ("tracked", "sensors"):
            path = os.path.join(self.data_dir, f"{name}.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as fh:
                    for w in json.load(fh):
                        self.wallets.see(w)
                        counts[name] += 1
        # graded.json is already parsed above; reuse it rather than re-reading
        # 2.5MB of JSON on the 60s export cadence.
        self._recompute_streamed(graded)
        return counts

    # -- creator/funder rug lineage -> token-level blocks (the EVA fix) --------
    def _load_lineage(self) -> dict:
        try:
            with open(self.lineage_path, encoding="utf-8") as fh:
                lineage = json.load(fh)
        except Exception:
            lineage = {}
        if not isinstance(lineage, dict):
            lineage = {}
        for key in ("creators", "funders", "counted"):
            if not isinstance(lineage.get(key), dict):
                lineage[key] = {}
        if not isinstance(lineage.get("epoch"), int):
            # C3.1 (round 4): the counts' identity. A lineage.json that is
            # lost starts a new epoch, so marks the Token Book carries from
            # the old counts do not silence the fresh ones
            lineage["epoch"] = int(time.time())
        return lineage

    def _count_once(self, mint: str, outcome: str) -> bool:
        """True the first time this (mint, outcome) is seen; False on any
        replay. Two memories: the key set (bounded, LINEAGE_KEY_KEEP_S)
        for rows re-read within days, and — cold attack C3.1 (round 4) —
        the Token Book row itself, which outlives the keys: v1 writes the
        same (mint, outcome) again days or weeks later (real
        launches.jsonl: 392 repeated pairs, 49 past the key window), and
        the key alone let one launch die twice and block the creator's
        next coin. The row remembers the epoch of the counts it was
        counted under; a mark from another epoch (lineage.json lost) is
        ignored, so a fresh lineage still counts every row once."""
        counted = self.lineage["counted"]
        key = f"{mint}:{outcome}"
        epoch = self.lineage.get("epoch")
        row = self.book.rows.get(mint)
        marks = (row or {}).get("lineage_counted")

        def stamp():
            nonlocal marks
            if row is not None:
                if not isinstance(marks, dict):
                    marks = row["lineage_counted"] = {}
                marks[outcome] = epoch

        if key in counted:
            # cold attack C4.2 (round 5): a key hit is a count under THIS
            # epoch (keys and epoch live in the same file), so the row
            # gets its mark here too. Returning before the stamp let a
            # crash-lag re-read (lineage saved, book + cursor not yet)
            # be absorbed by the key with the row left unmarked; once
            # the key was pruned, v1's late re-emit counted the death
            # again. snapshot() still writes lineage before the book.
            stamp()
            return False
        if isinstance(marks, dict) and marks.get(outcome) == epoch:
            self.lineage_book_skipped += 1
            return False
        counted[key] = int(time.time())
        while len(counted) > LINEAGE_KEYS_MAX:
            counted.pop(next(iter(counted)))
        stamp()
        return True

    def _prune_counted(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        counted = self.lineage["counted"]
        stale = [k for k, t in counted.items()
                 if now - float(t or 0) > LINEAGE_KEY_KEEP_S]
        for k in stale:
            counted.pop(k, None)
        return len(stale)

    def _on_launch(self, ev: Event) -> None:
        if ev.kind != "v1:launch":
            return
        stale = (self._replay and self._lineage_loaded
                 and time.time() - float(ev.observed_at or 0.0)
                 > LINEAGE_KEY_KEEP_S)
        # cold attack C1 (2026-09-21): the idempotency keys live
        # LINEAGE_KEY_KEEP_S; the file they guard spans months and is
        # re-read from offset 0 after a rotation the cursor cannot follow,
        # a compaction, or a lost bridge-cursor.json. With counts already
        # on disk, a row older than the key window was COUNTED when it was
        # fresh (its key has since been pruned): it is still judged on the
        # priors (a block is idempotent) but never counted again.
        # cold attack C-1 (2026-09-21): that rule holds for REPLAYED rows
        # only (the Tail flags them). A row past the persisted offset is a
        # first read — after a bridge outage longer than the key window it
        # is old, yet never counted — so its age does not skip it.
        creator = ev.payload.get("creator")
        funder = ev.payload.get("funder")
        outcome = ev.payload.get("outcome")
        creators, funders = self.lineage["creators"], self.lineage["funders"]
        if stale:
            self.lineage_stale_skipped += 1
            reason = self._taint_reason(creator, funder)
            if reason:
                self.book.block(ev.mint, reason, now=ev.observed_at)
            return              # judged, never counted again
        if creator and outcome and not self._count_once(ev.mint, outcome):
            # a replayed observation (cursor lag, rotation reread): it was
            # judged AND counted the first time. Judging it again would
            # read outcomes that came AFTER it as its priors.
            return
        # judge on PRIORS first — a creator's first rug doesn't block that
        # same launch retroactively, it taints the NEXT one
        reason = self._taint_reason(creator, funder)
        if reason:
            self.book.block(ev.mint, reason, now=ev.observed_at)
        if creator and outcome:
            row = creators.setdefault(creator, {"rugs": 0, "deaths": 0})
            if outcome == "rugged":
                row["rugs"] += 1
                if funder:
                    funders[funder] = funders.get(funder, 0) + 1
            if outcome in ("rugged", "faded"):
                row["deaths"] += 1

    def _taint_reason(self, creator, funder) -> str | None:
        c = self.lineage["creators"].get(creator or "", {})
        if c.get("rugs", 0) >= CREATOR_RUGS_BLOCK:
            return f"creator-rugged-{c['rugs']}x"
        if c.get("deaths", 0) >= CREATOR_DEATHS_BLOCK:
            return f"creator-{c['deaths']}-dead-launches"
        f = self.lineage["funders"].get(funder or "", 0)
        if f >= FUNDER_RUGS_BLOCK:
            return f"funder-backed-{f}-rugs"
        return None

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
                    self._replay = tail.replay      # C-1: see _on_launch
                    self.spine.ingest(ev)
                    n += 1
            self._replay = False
        now = time.time()
        self._dirty += n
        if now - self._last_tick > TICK_EVERY_S:
            # dirty only when the tick actually changed the book: an
            # unconditional +=1 made the "dirty-gated" full snapshot fire
            # every 900s regardless (280MB book x 96 rewrites/day = the bulk
            # of 35GB/day measured writes). Tier demotions are derived from
            # timestamps, so ones lost to a crash re-derive on the next tick.
            self._dirty += self.book.tick(now)
            graded_moved = self._maybe_reload_grades()
            if graded_moved:
                self._dirty += 1
            self._last_tick = now
        if now - self._last_book_snapshot > BOOK_SNAPSHOT_EVERY_S:
            if self._dirty:
                self.snapshot()
            self._last_book_snapshot = now
            self._last_snapshot = now
        elif now - self._last_snapshot > SNAPSHOT_EVERY_S:
            if self._dirty:
                self.snapshot_light()
            self._last_snapshot = now
        return n

    def snapshot(self) -> None:
        """Full persistence: the Token Book, the Wallet Book and the read
        cursors move TOGETHER — cursors ahead of a stale book would turn a
        crash into silent event loss (the gap is never re-read)."""
        # cold attack C-2 (2026-09-21): lineage BEFORE the cursor. A kill
        # between the two then leaves the cursor behind lineage, and the
        # rows it re-reads are absorbed by the (mint, outcome) keys; the
        # old order left the cursor past rows whose counts lived only in
        # RAM. Both writes are tmp + os.replace, so neither can be torn.
        # C3.1 (round 4): lineage BEFORE the book too — the book rows now
        # carry the counted marks, and a mark on disk whose count is not
        # would silence the row's re-read (same epoch) for good.
        self.snapshot_light()
        self.book.save(self.book_path)
        self.wallets.save(self.walletbook_path)
        self._save_cursors()
        self._dirty = 0

    def snapshot_light(self) -> None:
        """The small derived exports v1 actually reads (seams #1/#2) — cheap
        enough for the 60s cadence; the multi-hundred-MB book is not."""
        assigned = self.wallets.allocate_transport(streamed=self._streamed)
        self._prune_counted()
        for path, obj in ((self.lineage_path, self.lineage),
                          (self.blocked_path, self.blocked_map()),
                          (os.path.join(self.state_dir, "hot.json"),
                           self.hot_map()),
                          (self.transports_path, assigned)):
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(obj, fh, separators=(",", ":"))
            os.replace(tmp, path)
        # plain wallet lists, ready to paste into each tracking service
        for tier, fname in ((CIELO, "cielo-wallets.txt"),
                            (GMGN_TG, "gmgn-track-wallets.txt"),
                            (OWN_WS, "own-ws-wallets.txt")):
            tmp = os.path.join(self.state_dir, fname + ".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(assigned.get(tier, [])) + "\n")
            os.replace(tmp, os.path.join(self.state_dir, fname))
        # ear arrivals the scout has never judged: recently-trading wallets
        # with no grade mirror. v1's ear-grader loop consumes this — before
        # it existed, ear wallets reached the book but NEVER the grading
        # queue, so the convergence quorum couldn't grow from the ears.
        fresh = [(r["last_trade_at"], r["wallet"])
                 for r in self.wallets.rows.values()
                 if r.get("grade") is None and r.get("last_trade_at")
                 and time.time() - r["last_trade_at"] <= EAR_UNGRADED_FRESH_S]
        fresh.sort(reverse=True)
        path = os.path.join(self.state_dir, "ear-ungraded.txt")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(w for _, w in fresh[:EAR_UNGRADED_CAP]) + "\n")
        os.replace(tmp, path)

    def blocked_map(self) -> dict:
        """Small {mint: reason} export the v1 gate reads (seam #1)."""
        return {m: r["blocked"]["reason"] for m, r in self.book.rows.items()
                if r["blocked"]}

    def hot_map(self) -> dict:
        """{mint: ignition reason} export the v1 radar reads (seam #2).
        Blocked mints never reach the radar this way."""
        return {m: r.get("promoted_reason") or "hot"
                for m, r in self.book.rows.items()
                if r["tier"] == "hot" and not r["blocked"]}

    def _install_stop_handler(self) -> None:
        """SIGTERM (the unit's KillSignal) asks for a clean stop: the loop
        finishes its current drain and takes one FULL snapshot — book and
        cursors together — before exiting. Without it every deploy restart
        rolled the cursor back up to 15 min and replayed that window. The
        handler only raises a flag; nothing is written from signal context."""
        def _on_term(_signum, _frame):
            self._stop_requested = True
        try:
            signal.signal(signal.SIGTERM, _on_term)
        except (ValueError, OSError):
            pass                    # not the main thread: no handler, as before

    def run(self, interval_s: float = 5.0, once: bool = False) -> None:
        self._stop_requested = False
        if not once:
            self._install_stop_handler()
        while not self._stop_requested:
            n = self.drain_once()
            if once:
                self.book.tick(time.time())
                self.snapshot()
                print(json.dumps({"ingested_rows": n,
                                  "book": self.book.stats(),
                                  "spine": self.spine.stats()}, indent=1))
                return
            deadline = time.monotonic() + interval_s
            while not self._stop_requested:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                time.sleep(min(0.25, left))
        self.snapshot()
        print(json.dumps({"stopped": "sigterm", "snapshot": "full",
                          "book": self.book.stats()}), flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="memehound v2 shadow bridge")
    ap.add_argument("--data", default="data")
    ap.add_argument("--state", default="data/v2")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--seed-wallets", action="store_true",
                    help="import graded/tracked/sensors into the Wallet Book, "
                         "export transport lists, and exit")
    args = ap.parse_args()
    bridge = Bridge(args.data, args.state)
    if args.seed_wallets:
        counts = bridge.seed_wallets()
        bridge.snapshot()
        print(json.dumps({"seeded": counts, "wallets": bridge.wallets.stats()},
                         indent=1))
        return
    bridge.run(interval_s=args.interval, once=args.once)


if __name__ == "__main__":
    main()
