"""Master grading governor: ONE daily call budget over EVERY grading line.

Phase C1 of research/plan-grader-overhaul-2026-08-11.md (§7, owner-set):
the grading consumers — roster revalidation, the bench sweep, watch
re-ranks, the dune/gmgn/import batch grading, the hunt (winner channel)
and the miner drip — share a single HARD budget of 100,000 calls/day.
Before this, each line carried at best its own meter and nothing bounded
the sum (the July burn incidents: every new spender ships a governor,
not a meter — house rule, written in blood).

Shape (the tape/rpc governor pattern):
  * the counter PERSISTS across restarts (data/grading-spent.json) — a
    restart never refunds the day;
  * the allowance accrues hourly pro-rata through the UTC day with a
    one-hour headstart, so bursts shed instead of the tail hours going
    dark (feeds.TapeGovernor / tracker._sensor_allowance ration shape);
  * PRIORITY SHED ORDER (plan §7): when the budget tightens, lines stop
    in reverse priority — miner first, always; roster re-checks last.
    Mechanically each line owns a graduated cutoff FRACTION of the
    accrued allowance: a line may spend only while total spend sits
    under its cutoff, so as spend climbs the low-priority lines go
    quiet one by one and the head of the queue keeps breathing.

Charging is per CALL SENT (Category 3 part 1, 2026-09-25). Until then
every walk was charged an estimate from the plan's table (5 warm / 30
cold) while a real walk sends one or two calls (a warm cache is one
signatures call; a cold Helius walk one getTransactionsForAddress page):
measured 22.8 charged per walk against about 1.4 sent, a 16x
overcharge that shed 384-604 nominations a day and left 513-592 Dune
wallets ungraded per pull. Now a grading line opens a ``walk`` context
around its wallet walk and every physical response published on the
api event path (memehound.http -> eventbus.publish_api_*) inside that
context charges ONE call to the line and to the key it rode. The
governor's number and the events table's row count are the same number
by construction; the daily CAT-1 TRUTH `budget` area checks that they
still are. A row sent inside a walk carries the line and the key it
rode (``walk_line`` / ``walk_key`` in the row, through
eventbus.API_ROW_HOOKS), so the area compares the governor's per-key
and per-line tally with the rows that carry the same label (WATCH past
5%). Calls sent outside any walk (the tracker, the radar, Jupiter) are
tallied per host only — a lagging record, never the grading ration,
and information only on the daily line.

Every grading charge is persisted at once (a restart never refunds the
day) as a read-merge-write of the day book on disk — the Dune pull and
the other grading commands run in their own process beside the daemon,
so no process may keep the book in RAM and write it back whole. The
per-host tally is held as pending deltas and merged in every
PERSIST_HOST_EVERY calls or PERSIST_HOST_S seconds. The brief/pulse
show where the day went per line and per key (plan verification #2).

Flag: scout.master_grading_governor (code default False = today's
behavior exactly: no shared cap, each line under its own governor only).
Budget knob: scout.grading_day_call_budget (default 100,000).
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
import time
from urllib.parse import urlsplit

from . import eventbus

SPENT_FILE = "grading-spent.json"

# priority order, sheds LAST -> FIRST (plan §7: roster re-checks > bench >
# watch re-ranks > dune/gmgn lists > hunt > miner — miner sheds first, always)
PRIORITY = ("roster", "bench", "watch", "lists", "hunt", "miner")

# graduated shed cutoffs: a line spends only while TOTAL day spend sits under
# cutoff x the accrued allowance. Equal 5-point steps off the top; the miner
# gets a deeper step (0.70) because it is the one line the plan sizes at ~70%
# of the whole day — it must go quiet with real headroom left for the rest.
CUTOFF = {"roster": 1.00, "bench": 0.95, "watch": 0.90,
          "lists": 0.85, "hunt": 0.80, "miner": 0.70}

# the per-host tally (calls outside a walk) is a record, not the ration:
# it may lag the disk by this many calls or seconds, never more
PERSIST_HOST_EVERY = 200
PERSIST_HOST_S = 30.0

_instances: dict[str, "GradeGovernor"] = {}
# cold attack F3.1 (round 4): a passive App flips this — the day book is
# read from disk once, then kept in RAM: a viewer's grades never spend
# the daemon's ration and its unlocked read-modify-write never lands
READ_ONLY = False

# the open walk of the current task: (governor, line, key label, key cap,
# fixed clock or None). Copied into child tasks (asyncio.wait_for), so the
# charge lands on the walk that sent the call.
_WALK: contextvars.ContextVar = contextvars.ContextVar("grading_walk",
                                                       default=None)


def for_cfg(cfg) -> "GradeGovernor | None":
    """Singleton per data_dir; None while scout.master_grading_governor is
    off — every caller degrades to today's ungoverned behavior on None."""
    scfg = getattr(cfg, "scout", None)
    if not bool(getattr(scfg, "master_grading_governor", False)):
        return None
    data_dir = getattr(cfg, "data_dir", "data")
    if data_dir not in _instances:
        budget = int(getattr(scfg, "grading_day_call_budget", 100_000)
                     or 100_000)
        # C3(a): the hunt's share of the master day shrinks ~50% -> 15%
        # (plan §5); the share cap rides this governor because the governor
        # IS where the day is divided.
        share = float(getattr(scfg, "hunt_day_share", 0.15) or 0.15)
        _instances[data_dir] = GradeGovernor(data_dir, budget,
                                             shares={"hunt": share})
    return _instances[data_dir]


def key_label(rpc) -> str | None:
    """The key a walk rides, as the brief names it: ``<provider>/<label>``
    when the Rpc carries a keyring label (pool rungs, the alchemy grader
    overflow), else the provider host — the urls in the events table are
    redacted, so the label is the only per-key name there is."""
    if rpc is None:
        return None
    url = str(getattr(rpc, "url", "") or "")
    host = urlsplit(url).netloc if url else ""
    label = getattr(rpc, "label", None)
    if not label:
        return host or None
    provider = ("helius" if "helius" in host else
                "alchemy" if "alchemy" in host else host or "?")
    return f"{provider}/{label}"


def _on_api_call(method: str, host: str) -> None:
    """eventbus API-call hook: one physical response was published."""
    ctx = _WALK.get()
    if ctx is not None:
        gov, line, key, cap, now = ctx
        gov.charge(1, line, key=key, cap=cap, host=host, now=now)
        return
    for gov in list(_instances.values()):
        gov.charge_host(host)


if _on_api_call not in eventbus.API_CALL_HOOKS:
    eventbus.API_CALL_HOOKS.append(_on_api_call)


def _api_row_fields() -> dict:
    """eventbus api-row hook: the open walk's line and key on the row."""
    ctx = _WALK.get()
    if ctx is None:
        return {}
    _gov, line, key, _cap, _now = ctx
    return {"walk_line": line, "walk_key": key}


if _api_row_fields not in eventbus.API_ROW_HOOKS:
    eventbus.API_ROW_HOOKS.append(_api_row_fields)


class GradeGovernor:
    def __init__(self, data_dir: str, day_budget: int,
                 shares: dict[str, float] | None = None):
        self.data_dir = data_dir
        self.spent_path = os.path.join(data_dir, SPENT_FILE)
        self.day_budget = int(day_budget)
        # per-line ceilings as a fraction of the DAY budget (on top of the
        # shed cutoffs): {"hunt": 0.15} caps the winner channel at 15% of
        # the day even while the total still has headroom.
        self.shares = dict(shares or {})
        self._ram_book: dict | None = None      # READ_ONLY: the viewer's copy
        # calls outside a walk, not yet merged into the book on disk
        self._pending_hosts: dict[str, int] = {}
        self._pending_day: str | None = None
        self._pending_now = 0.0
        self._host_flushed_at = 0.0

    # ------------------------------------------------------------ persistence

    @staticmethod
    def _day_key(now: float) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(now))

    @staticmethod
    def _empty(day: str) -> dict:
        return {"day": day, "total": 0, "lines": {}, "keys": {}, "hosts": {}}

    def _load(self, now: float) -> dict:
        """Today's book straight from disk. Any other day on disk reads as
        a fresh zero book; the day is never refunded by a crash."""
        day = self._day_key(now)
        try:
            with open(self.spent_path, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict) and d.get("day") == day:
                book = self._empty(day)
                book["total"] = max(0, int(d.get("total") or 0))
                lines = d.get("lines")
                book["lines"] = {str(k): max(0, int(v or 0))
                                 for k, v in (lines or {}).items()}
                keys = d.get("keys")
                for k, v in (keys or {}).items():
                    if isinstance(v, dict):
                        book["keys"][str(k)] = {
                            "calls": max(0, int(v.get("calls") or 0)),
                            "cap": max(0, int(v.get("cap") or 0))}
                hosts = d.get("hosts")
                book["hosts"] = {str(k): max(0, int(v or 0))
                                 for k, v in (hosts or {}).items()}
                return book
        except (OSError, ValueError, TypeError):
            pass
        return self._empty(day)

    def _read(self, now: float) -> dict:
        """Today's book, straight from disk on every call (other grading
        processes write the same file); a passive viewer reads it once
        and keeps its own RAM copy."""
        day = self._day_key(now)
        if READ_ONLY:
            if self._ram_book is None or self._ram_book.get("day") != day:
                self._ram_book = self._load(now)
            return self._ram_book
        return self._load(now)

    def _write(self, book: dict) -> None:
        for k in ("lines", "keys", "hosts"):
            book.setdefault(k, {})
        book["day_budget"] = self.day_budget
        if READ_ONLY:
            self._ram_book = book
            return
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.spent_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(book, fh)
        os.replace(tmp, self.spent_path)

    def _merge_pending(self, book: dict) -> None:
        """Fold the pending per-host deltas into `book` (same day only)."""
        if self._pending_day == book.get("day"):
            for host, n in self._pending_hosts.items():
                book["hosts"][host] = book["hosts"].get(host, 0) + n
        self._pending_hosts = {}
        self._pending_day = None

    def flush(self, now: float | None = None) -> None:
        """Merge the pending per-host tally into the book on disk now."""
        if not self._pending_hosts:
            return
        now = self._pending_now if now is None else now
        book = self._read(now)
        self._merge_pending(book)
        self._write(book)
        self._host_flushed_at = time.time()

    # ------------------------------------------------------------ the ration

    def allowed(self, now: float | None = None) -> float:
        """Calls spendable so far today: hourly pro-rata through the UTC day
        with a one-hour headstart (the governors' shared ration shape)."""
        now = time.time() if now is None else now
        g = time.gmtime(now)
        utc_s = g.tm_hour * 3600 + g.tm_min * 60 + g.tm_sec
        return self.day_budget * min(1.0, (utc_s + 3600) / 86400.0)

    def spent_today(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return self._read(now)["total"]

    def line_spent(self, line: str, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return self._read(now)["lines"].get(line, 0)

    def allow(self, line: str, now: float | None = None) -> bool:
        """May `line` start one more wallet walk right now?

        False once total spend has reached the line's shed cutoff of the
        accrued allowance (miner quiets first, roster last), or the line's
        own day-share ceiling (the hunt's 15%). Spend is real calls sent,
        so a walk that starts under the cutoff overshoots it by at most
        the one or two calls it sends. Unknown lines shed with the lowest
        priority — a new spender is never accidentally privileged."""
        now = time.time() if now is None else now
        book = self._read(now)
        cutoff = CUTOFF.get(line, min(CUTOFF.values()))
        if book["total"] >= self.allowed(now) * cutoff:
            return False
        share = self.shares.get(line)
        if share is not None and \
                book["lines"].get(line, 0) >= share * self.day_budget:
            return False
        return True

    @contextlib.contextmanager
    def walk(self, line: str, rpc=None, now: float | None = None):
        """One wallet walk on `line`, riding `rpc`: every physical call the
        walk sends (published on the api event path) is charged to the
        line and to the key, as it is sent. `now` fixes the clock (tests)."""
        token = _WALK.set((self, line, key_label(rpc),
                           int(getattr(rpc, "day_call_budget", 0) or 0),
                           now))
        try:
            yield self
        finally:
            _WALK.reset(token)

    def charge(self, n: int, line: str, *, key: str | None = None,
               cap: int | None = None, host: str | None = None,
               now: float | None = None) -> None:
        """Charge n calls SENT to `line` (and the key/host they rode);
        persisted immediately — a restart never refunds the day."""
        now = time.time() if now is None else now
        n = max(0, int(n))
        if self._pending_hosts and self._pending_day != self._day_key(now):
            self.flush()                      # yesterday's tally, to its book
        book = self._read(now)
        book["total"] += n
        book["lines"][line] = book["lines"].get(line, 0) + n
        if key:
            row = book["keys"].setdefault(key, {"calls": 0, "cap": 0})
            row["calls"] += n
            if cap:
                row["cap"] = int(cap)
        if host:
            book["hosts"][host] = book["hosts"].get(host, 0) + n
        self._merge_pending(book)
        self._write(book)
        self._host_flushed_at = time.time()

    def charge_host(self, host: str, now: float | None = None) -> None:
        """A call sent outside any walk: tallied per host (the record the
        daily truth line checks against the events table), never charged
        to a grading line. Held as a pending delta and merged into the
        book on disk every PERSIST_HOST_EVERY calls / PERSIST_HOST_S."""
        now = time.time() if now is None else now
        day = self._day_key(now)
        if self._pending_hosts and self._pending_day != day:
            self.flush()                      # yesterday's tally, to its book
        self._pending_hosts[host] = self._pending_hosts.get(host, 0) + 1
        self._pending_day, self._pending_now = day, now
        if (sum(self._pending_hosts.values()) >= PERSIST_HOST_EVERY
                or time.time() - self._host_flushed_at >= PERSIST_HOST_S):
            self.flush(now)

    def spend(self, line: str, n: int, now: float | None = None) -> None:
        """Charge n explicit calls to `line` (a caller that counted its own
        calls). There is no estimate any more: a walk charges through
        ``walk``."""
        self.charge(n, line, now=now)

    # ------------------------------------------------------------ visibility

    def stats(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        book = self._read(now)
        if self._pending_day == book.get("day"):
            book = {**book, "hosts": dict(book["hosts"])}
            for host, n in self._pending_hosts.items():
                book["hosts"][host] = book["hosts"].get(host, 0) + n
        return {"day_budget": self.day_budget,
                "allowed": round(self.allowed(now), 1),
                "spent": book["total"],
                "ration": (book["total"] / self.day_budget
                           if self.day_budget else 0.0),
                "lines": {ln: book["lines"].get(ln, 0) for ln in PRIORITY
                          if book["lines"].get(ln, 0)
                          or ln in ("roster", "miner")},
                "keys": {k: dict(v) for k, v in book["keys"].items()},
                "hosts": dict(book["hosts"]),
                "shedding": [ln for ln in PRIORITY
                             if not self.allow(ln, now)]}
