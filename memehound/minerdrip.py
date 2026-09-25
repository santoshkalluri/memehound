"""C4 MINER DRIP: the wallet-miner's collected library flows through the
judge at ~2,000-2,500 wallets/day — volume ore, unique wallets.

Plan research/plan-grader-overhaul-2026-08-11.md §6: the miner
(memehound/walletminer.py) COLLECTS GMGN winner-wallets into
data/coin-winners.jsonl and nothing in memehound ever read them — tens of
thousands of judged-by-nobody rows. This drip walks that library through
the EXISTING chain grader under every guard the plan demands:

  * DEDUPE BEFORE ANY CALL: a wallet already in graded.json, already in
    the permanent grade history (graded-history.jsonl — ever graded,
    ever), or already seated in any tier is skipped for free, before a
    single RPC call is spent. Expectation ~2% pass — the ore pays only
    for genuinely new wallets.
  * OWN persisted daily ration `scout.miner_grades_per_day` (default
    2,250 — the 2,000-2,500 band's middle): data/miner-drip-spent.json, a
    governor whose counter survives restarts (house rule).
  * Rides the C1 master governor on the "miner" line — the LOWEST
    priority: it sheds first, always, before hunt/lists/watch/bench/
    roster ever feel the squeeze.
  * Spare keys only (reval-pool rungs, alchemy grader overflow) — the
    paid key is NEVER an option for miner work, whatever other flags say.
  * Provenance: every grade records via="miner" (first_via sticks), so
    the source hit-rate and the C5 cohort stamp can always find them.
  * Miner REJECTS ARE NOT BENCHED — a deliberate deviation from plan
    item 1's "every reject joins the bench", because ~2,000 fails/day
    would grow the bench line ~10x past the plan's own §7 budget table
    within weeks; the permanent grade-history dedupe already guarantees a
    miner reject never costs a second call. (Reported to the owner in the
    Phase C notes; flip only with an owner ruling.)

The miner's COLLECTION side is untouched (its own GMGN weight budget).

Cursor: data/miner-drip-state.json holds a byte offset into the library
(append-only, never truncated by its writer). The offset advances only
past rows whose wallets were actually judged or deduped, so a sweep cut
short by rations/keys re-scans the tail next time — dupes cost a line
parse, never a call. A trailing partial line (the miner mid-append) is
never consumed.

Flag: scout.miner_drip (code default False = the library stays unread,
today's behavior exactly).
"""
from __future__ import annotations

import contextlib

import json
import os
import time
from datetime import date

from . import gradegovernor, revalpool, walletcache
from .audit import NullAudit, wallet_grade_snapshot
from .marketstructure import wallet_class
from .rpc import Rpc
from .tracker import wallet_history

LIBRARY_FILE = "coin-winners.jsonl"
STATE_FILE = "miner-drip-state.json"
SPENT_FILE = "miner-drip-spent.json"
HISTORY_FILE = "graded-history.jsonl"
DRIP_CHUNK = 40                 # per-sweep ceiling: with the 15-min loop this
                                # paces ~3,840/day max — the persisted daily
                                # ration (scout.miner_grades_per_day) binds
                                # first, so a backlog never becomes one burst

# permanent grade-history wallets, kept warm per process: the file only
# appends, so each call reads just the new bytes. path -> [offset, set]
_seen_cache: dict[str, list] = {}


def history_wallets(path: str) -> set:
    """Every wallet that EVER got a grade/revalidation row — the permanent
    half of the dedupe (graded.json only keeps the freshest 5,000)."""
    ent = _seen_cache.setdefault(path, [0, set()])
    try:
        size = os.path.getsize(path)
    except OSError:
        return ent[1]
    if size < ent[0]:               # rewritten/shrunk: rebuild from zero
        ent[0], ent[1] = 0, set()
    if size == ent[0]:
        return ent[1]
    try:
        with open(path, encoding="utf-8") as fh:
            fh.seek(ent[0])
            chunk = fh.read()
    except OSError:
        return ent[1]
    # never consume a partial trailing line (the daemon mid-append)
    end = chunk.rfind("\n") + 1
    for line in chunk[:end].splitlines():
        try:
            w = json.loads(line).get("wallet")
        except (ValueError, AttributeError):
            continue
        if isinstance(w, str) and w:
            ent[1].add(w)
    ent[0] += len(chunk[:end].encode("utf-8"))
    return ent[1]


class Drip:
    """Cursor + daily ration state. All disk, all restart-surviving."""

    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.library_path = os.path.join(data_dir, LIBRARY_FILE)
        self.state_path = os.path.join(data_dir, STATE_FILE)
        self.spent_path = os.path.join(data_dir, SPENT_FILE)
        self.history_path = os.path.join(data_dir, HISTORY_FILE)

    @staticmethod
    def _read_json(path: str) -> dict:
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_json(self, path: str, payload: dict) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, path)

    # ------------------------------------------------------------ cursor

    def offset(self) -> int:
        try:
            return max(0, int(self._read_json(self.state_path).get(
                "offset") or 0))
        except (TypeError, ValueError):
            return 0

    def commit(self, offset: int) -> None:
        self._write_json(self.state_path, {"offset": int(offset),
                                           "updated": time.time()})

    # ------------------------------------- daily ration (governor, house rule)

    def spent_today(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        d = self._read_json(self.spent_path)
        if d.get("day") != date.fromtimestamp(now).isoformat():
            return 0
        try:
            return max(0, int(d.get("graded") or 0))
        except (TypeError, ValueError):
            return 0

    def spend(self, n: int = 1, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._write_json(self.spent_path,
                         {"day": date.fromtimestamp(now).isoformat(),
                          "graded": self.spent_today(now) + max(0, int(n))})

    def ration_left(self, per_day: int, now: float | None = None) -> int:
        return max(0, int(per_day) - self.spent_today(now))

    # -------------------------------------------------------- candidates

    def candidates(self, store, limit: int) -> tuple[list[tuple[str, int]],
                                                     int, int]:
        """Up to `limit` never-judged wallets from the library, each with
        the byte offset just past its row — DEDUPED BEFORE ANY CALL.

        Returns (picks, scanned_to, deduped): `picks` are (wallet,
        offset_after) pairs in library order; `scanned_to` is how far the
        scan read (the cursor may advance there for free once every pick
        is judged — all-dupe stretches must not be re-parsed forever);
        `deduped` counts rows skipped without spending anything."""
        seen = history_wallets(self.history_path)
        graded = getattr(store, "graded", {}) or {}
        seated = (set(getattr(store, "wallets", {}) or {})
                  | set(getattr(store, "sensors", {}) or {})
                  | set(getattr(store, "slow", {}) or {}))
        picks: list[tuple[str, int]] = []
        picked: set[str] = set()
        deduped = 0
        # part 2: the deduped rows are proposals too — each is refused
        # with its reason by the sweep (never a call, never a mystery)
        self.last_deduped: list[tuple[str, str]] = []
        pos = self.offset()
        try:
            fh = open(self.library_path, "rb")
        except OSError:
            return [], pos, 0
        with fh:
            fh.seek(pos)
            while len(picks) < max(0, int(limit)):
                line = fh.readline()
                if not line or not line.endswith(b"\n"):
                    break               # EOF or a mid-append partial line
                pos = fh.tell()
                try:
                    w = json.loads(line).get("wallet")
                except (ValueError, AttributeError):
                    continue
                if not isinstance(w, str) or len(w) < 30:
                    continue
                if (w in picked or w in graded or w in seen
                        or w in seated):
                    deduped += 1
                    self.last_deduped.append((w, (
                        "already-tracked" if w in seated
                        else "already-graded" if w in graded
                        else "in-history" if w in seen
                        else "duplicate-in-batch")))
                    continue
                picks.append((w, pos))
                picked.add(w)
        return picks, pos, deduped


async def sweep(cfg, store, progress=None, audit=None,
                limit: int | None = None) -> dict:
    """One drip pass: dedupe (free), then judge the fresh ore on spare
    keys under both governors. Returns counts."""
    say = progress or (lambda *_: None)
    audit = audit or NullAudit()
    out = {"checked": 0, "passed": 0, "near": 0, "failed": 0, "deduped": 0}
    scfg = cfg.scout
    if not bool(getattr(scfg, "miner_drip", False)):
        return out
    pool = revalpool.for_cfg(cfg)
    if pool is None:
        say("miner drip: no spare-key pool (grade.spare_keys=0) — the drip "
            "idles, the paid key is never an option here")
        return out
    drip = Drip(getattr(cfg, "data_dir", "data"))
    now = time.time()
    per_day = int(getattr(scfg, "miner_grades_per_day", 2250) or 0)
    chunk = min(drip.ration_left(per_day, now),
                DRIP_CHUNK if limit is None else int(limit))
    if chunk <= 0:
        return out
    gov = gradegovernor.for_cfg(cfg)
    picks, scanned_to, out["deduped"] = drip.candidates(store, chunk)
    consumed = drip.offset()
    ledger = getattr(store, "discovery", None)
    if ledger is not None:
        ledger.audit = audit
        for w, why in getattr(drip, "last_deduped", ()):
            ledger.propose_and_settle(w, "miner", "refused", why, via="miner")
    props = {w: ledger.propose(w, "miner", via="miner") for w, _ in picks} \
        if ledger is not None else {}

    def _end(w, outcome, reason, passed=None):
        if ledger is not None and w in props:
            ledger.settle(props[w], outcome, reason, passed=passed)
    # miner walks never see the paid key: spare rung first, alchemy
    # grader overflow second (classic walk), else the sweep waits
    _alch = getattr(cfg, "alchemy", None)
    _url = getattr(_alch, "grader_url", "") or ""
    overflow = Rpc(
        _url,
        day_call_budget=int(getattr(
            _alch, "grader_wide_day_call_budget", 0) or 0),
        persist_path=os.path.join(getattr(cfg, "data_dir", "data"),
                                  "alchemy-grader-wide-spent.json"),
        label="alchemy-grader",
    ) if _url else None
    # B3 merge semantics ride along (miner wallets are fresh, but the flag
    # keeps record() uniform across every grading entry point)
    store._keep_entry_mcap = bool(getattr(scfg, "preserve_entry_mcap",
                                          False))
    # C5: seatings record their provenance while cohort tagging is on
    store._stamp_seats = bool(getattr(scfg, "cohort_tagging", False))
    cache = walletcache.for_cfg(cfg)
    from . import scout as scout_mod
    for i, (w, after) in enumerate(picks):
        if gov is not None and not gov.allow("miner"):
            say("miner drip: master governor out of ration — the drip "
                "sheds first, always; rest of the batch waits")
            for left, _ in picks[i:]:        # retried: the cursor rewinds
                _end(left, "dropped", "governor")
            break
        grpc = pool.pick() or overflow
        if grpc is None:
            say("miner drip: spare-key rations dry — the drip waits")
            for left, _ in picks[i:]:
                _end(left, "dropped", "spare-pool-dry")
            break
        drip.spend(1, now=time.time())      # persisted BEFORE the verdict
        depth = scfg.swaps_per_wallet * 2
        # charged per call SENT, as the walk sends it (Category 3 part 1)
        with (gov.walk("miner", grpc) if gov is not None
              else contextlib.nullcontext()):
            events = await wallet_history(grpc, w, depth, max_tx=depth + 10,
                                          max_age_s=30 * 86400, cache=cache)
        g = scout_mod.grade(events, w)
        ok = scout_mod.passes(g, scfg)
        near = scout_mod.near_miss(g, scfg)
        store.record(g, ok, "miner", near=near)
        row_g = getattr(store, "graded", {}).get(g.wallet)
        if row_g is not None:
            row_g["size_class"] = wallet_class(events)
        out["checked"] += 1
        out["passed" if ok else "near" if near else "failed"] += 1
        consumed = after
        _end(w, "graded", "passed" if ok else "near-miss" if near
             else "below-bar", passed=ok)
        audit.write(
            "scout", "grade",
            wallet=w,
            decision="track" if ok else "reject",
            reason="passed" if ok else "near-miss" if near else "below-bar",
            evidence={"via": "miner", **wallet_grade_snapshot(g, events)},
        )
        say(f"⛏ miner {w[:6]}…: {g.closed_trades}cl {g.win_rate:.0%} "
            f"{g.net_sol:+.2f} SOL → "
            + ("adoption path" if ok else "watch pool" if near
               else "rejected (never re-spent: history dedupe)"))
    if out["checked"]:
        store.save()
    if ledger is not None:
        ledger.flush()
    if out["checked"] == len(picks):
        # every pick judged (or none existed): the whole scanned stretch —
        # trailing dupes included — is consumed; a cut-short sweep instead
        # re-scans from the last judged row (dupes cost a parse, no calls)
        consumed = max(consumed, scanned_to)
    if consumed > drip.offset():
        drip.commit(consumed)
    return out
