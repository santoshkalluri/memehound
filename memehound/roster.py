"""One roster row per wallet (Category 3 part 3, 2026-09-25).

Membership used to live in seven places — tracked.json, sensors.json,
slow-tracked.json, watch-tier.json, data/v2/own-ws-wallets.txt,
bench.json and the cursor file — and a tier change was whatever a save
happened to write. This module is the one durable store (data/roster.json)
with one row per wallet:

    tier            leader | sensor | slow | watch | own-ws | bench | retired
    since           when it entered this tier
    reason          the RULE that put it there (grade-pass, adopt-import,
                    cap-evicted-leader, revalidate-demoted, ...)
    source          the ORIGIN channel (dune / miner / winner / smartmoney /
                    kol / launchwin / import / ear / cielo / ...), set once
                    from the first grade's channel and never overwritten by
                    a later re-test channel such as "bench"
    by              who owns the row's tier: "store" (the scout Store's
                    tiers), "app" (watch tier, own-ws, manual, config) or
                    "migrate"
    last_grade      {ts, passed, via, numbers} from the latest grade
    last_copy_grade placeholder for part 4 (did copying them make US money)
    last_event_ts   the newest wallet event the tracker dispatched
    cursor_state    the durable cursor boundary from wallet-cursors.json
    moves           bounded history of tier changes [{ts, from, to, rule}]
    lane            the app lane that still FOLLOWS the wallet in the
                    tracker ("own-ws" | "watch" | null): set by the
                    lane's own move, cleared by Roster.release

Lane hold (09-26, the 09-25 line's three leaks): the own-ws and watch
lanes keep a wallet in the tracker for as long as their export lists
it, whatever the Store does with its seat. A Store move that would take
such a wallet below the live tiers (cap-evicted-sensor in the same
sweep that adopted it, grade-fail-benched, dropped-*, save-reconcile)
is routed back to the lane's tier through the same move function with
the rule named "<lane>-held:<rule>"; when the row already sits there
the move is refused and audited (roster/hold). The row leaves the lane
only when the lane releases it (own-ws-export-dropped, watch-tier-evict).

Every tier change goes through Roster.move, which writes the row and one
audit row (stage "roster", action "move", decision = the new tier,
reason = the rule). The tier files stay as views the Store writes in the
same save; Store.save reconciles them against the roster and names any
difference a site forgot to move as "save-reconcile:<tier>" — the daily
CAT-1 line counts those as unnamed moves, so a missed site shows up
instead of hiding. A wallet the tracker follows with no live roster row
is a leak (Roster.leaks / check_leaks); the daily line counts those too.
"""
from __future__ import annotations

import json
import os
import time

ROSTER_FILE = "roster.json"
TIERS = ("leader", "sensor", "slow", "watch", "own-ws", "bench", "retired")
LIVE_TIERS = frozenset(("leader", "sensor", "slow", "watch", "own-ws"))
LANE_TIERS = frozenset(("own-ws", "watch"))    # app lanes that hold a wallet
STORE_TIERS = ("leader", "sensor", "slow")     # the scout Store's tiers
MOVES_KEEP = 24                                # per-wallet move history
GRADE_NUMBERS = ("closed_trades", "wins", "win_rate", "net_sol",
                 "best_multiple", "median_hold_min", "bags_held",
                 "swaps_seen")

_SOURCE_OF_VIA = {
    "import": "import", "tg-ear": "ear", "ear": "ear",
    "miner": "miner", "winner": "winner", "seller": "winner",
    "scout": "winner", "gmgn-smartmoney": "smartmoney",
    "gmgn-kol": "kol", "launchwin": "launchwin", "hot-pair": "hotpair",
    "position": "birdeye", "manual": "manual", "config": "config",
    "cli": "config", "v2:own-ws": "own-ws", "own-ws": "own-ws",
    "cielo": "cielo", "bench": "bench", "watch": "watch",
}


class _NullAudit:
    def write(self, *_, **__) -> None:
        return None


def source_of_via(via) -> str:
    """The origin channel a `via` tag names. `dune-YYYYMMDD` is "dune",
    never "import" (the batch adoption path folds the two together for
    the A-bar; the roster does not)."""
    v = str(via or "").strip().lower()
    if not v:
        return "unknown"
    if v.startswith("dune"):
        return "dune"
    return _SOURCE_OF_VIA.get(v, v)


def grade_numbers(row_or_grade) -> dict:
    """The few grade numbers the roster keeps per row."""
    if row_or_grade is None:
        return {}
    if isinstance(row_or_grade, dict):
        src = row_or_grade
    else:
        src = getattr(row_or_grade, "as_dict", lambda: {})()
    out = {}
    for k in GRADE_NUMBERS:
        v = src.get(k)
        if v is not None:
            out[k] = v
    return out


class Roster:
    def __init__(self, data_dir: str, audit=None):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, ROSTER_FILE)
        self.audit = audit or _NullAudit()
        self.read_only = False
        self.rows: dict[str, dict] = {}
        self.meta: dict = {}
        self._dirty = False
        self._leaks_told: dict[str, str] = {}      # wallet -> UTC day told
        self._read()

    # ---------------------------------------------------------- persist

    def _read(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(doc, dict):
            return
        rows = doc.get("wallets")
        if isinstance(rows, dict):
            self.rows = {str(w): r for w, r in rows.items()
                         if isinstance(r, dict) and r.get("tier") in TIERS}
        meta = doc.get("meta")
        if isinstance(meta, dict):
            self.meta = meta

    def save(self, force: bool = False) -> None:
        """tmp + replace; a no-op unless something moved (batched: the
        Store saves after every grade)."""
        if self.read_only or not (self._dirty or force):
            return
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"v": 1, "written_at": time.time(),
                                 "meta": self.meta, "wallets": self.rows},
                                separators=(",", ":")))
        os.replace(tmp, self.path)
        self._dirty = False

    # ------------------------------------------------------------ reads

    def get(self, wallet: str) -> dict | None:
        return self.rows.get(wallet)

    def tier(self, wallet: str) -> str | None:
        row = self.rows.get(wallet)
        return row.get("tier") if row else None

    def by_tier(self, tier: str) -> list[str]:
        return [w for w, r in self.rows.items() if r.get("tier") == tier]

    def counts(self) -> dict[str, int]:
        out = {t: 0 for t in TIERS}
        for r in self.rows.values():
            out[r.get("tier")] = out.get(r.get("tier"), 0) + 1
        return out

    def moves_since(self, ts: float) -> list[dict]:
        out = []
        for w, r in self.rows.items():
            for m in r.get("moves") or ():
                if float(m.get("ts") or 0.0) >= ts:
                    out.append({"wallet": w, **m})
        out.sort(key=lambda m: float(m.get("ts") or 0.0))
        return out

    @staticmethod
    def _lane(row: dict | None) -> str | None:
        """The app lane that still follows the wallet: the row's lane,
        or — for a row written before the field existed — an app-owned
        row sitting in a lane tier."""
        if not isinstance(row, dict):
            return None
        lane = row.get("lane")
        if lane in LANE_TIERS:
            return lane
        if row.get("by") == "app" and row.get("tier") in LANE_TIERS:
            return row.get("tier")
        return None

    def lane(self, wallet: str) -> str | None:
        return self._lane(self.rows.get(wallet))

    def leaks(self, members) -> list[str]:
        """Wallets the tracker follows that hold no LIVE roster row."""
        return sorted(w for w in set(members)
                      if self.tier(w) not in LIVE_TIERS)

    # ----------------------------------------------------------- writes

    def move(self, wallet: str, tier: str, reason: str, *,
             source: str | None = None, by: str = "store",
             now: float | None = None, evidence: dict | None = None) -> bool:
        """THE tier change. Writes the row, the bounded history and one
        audit row (roster/move). Same tier = no-op (False). `source` is
        the origin: it lands once and is never replaced by a later
        channel, except that the "unknown" placeholder yields to a real
        one."""
        if tier not in TIERS:
            raise ValueError(f"unknown roster tier {tier!r}")
        now = time.time() if now is None else float(now)
        row = self.rows.get(wallet)
        src = source_of_via(source) if source else None
        asked = None
        held = self._lane(row)
        if held is not None and by != "app" and tier not in LIVE_TIERS:
            # the lane still follows the wallet: the Store's leave-move
            # lands in the lane's tier, named; already there = refused
            asked, tier, by = tier, held, "app"
            reason = f"{held}-held:{reason}"
            if row.get("tier") == held:
                try:
                    self.audit.write(
                        "roster", "hold", wallet=wallet, decision=held,
                        reason=reason[len(held) + len("-held:"):],
                        evidence={"asked": asked, "lane": held,
                                  "tier": row.get("tier")})
                except Exception:
                    pass
                return False
        if row is None:
            row = {"tier": None, "since": now, "reason": "", "source": None,
                   "by": by, "last_grade": None, "last_copy_grade": None,
                   "last_event_ts": None, "cursor_state": None, "moves": []}
            self.rows[wallet] = row
        if src and (not row.get("source") or row.get("source") == "unknown"):
            row["source"] = src
            self._dirty = True
        if row.get("source") is None:
            row["source"] = "unknown"
            self._dirty = True
        prev = row.get("tier")
        if by == "app":
            lane = tier if tier in LANE_TIERS else None
            if row.get("lane") != lane:
                row["lane"] = lane
                self._dirty = True
        if prev == tier:
            return False
        row["tier"] = tier
        row["since"] = now
        row["reason"] = str(reason)
        row["by"] = by
        moves = row.setdefault("moves", [])
        moves.append({"ts": now, "from": prev, "to": tier, "rule": str(reason)})
        if len(moves) > MOVES_KEEP:
            del moves[:len(moves) - MOVES_KEEP]
        self._dirty = True
        ev = {"from": prev, "source": row.get("source"), "by": by}
        if asked is not None:
            ev.update({"asked": asked, "lane": row.get("lane")})
        if evidence:
            ev.update(evidence)
        try:
            self.audit.write("roster", "move", wallet=wallet, decision=tier,
                             reason=str(reason), evidence=ev)
        except Exception:
            pass
        return True

    def release(self, wallet: str, lane: str, reason: str, *,
                now: float | None = None) -> bool:
        """The lane stops following the wallet: the hold is cleared and,
        when the row sits in the lane's tier, it retires with the rule
        named. False when the lane never held it (a Store seat, another
        lane, no row)."""
        row = self.rows.get(wallet)
        if row is None or self._lane(row) != lane:
            return False
        row["lane"] = None
        self._dirty = True
        if row.get("tier") == lane:
            self.move(wallet, "retired", reason, by="app", now=now)
        return True

    def note_grade(self, wallet: str, *, ts: float, passed: bool,
                   via: str, numbers: dict) -> None:
        row = self.rows.get(wallet)
        if row is None:
            return
        row["last_grade"] = {"ts": float(ts), "passed": bool(passed),
                             "via": str(via or ""),
                             "numbers": dict(numbers or {})}
        self._dirty = True

    def note_copy_grade(self, wallet: str, grade: dict | None) -> None:
        """Part 4a: the latest copy grade (did copying them make US money)
        on the row — copygrade.grade_leader's dict, kept whole."""
        row = self.rows.get(wallet)
        if row is None:
            return
        row["last_copy_grade"] = dict(grade) if isinstance(grade, dict) else None
        self._dirty = True

    def note_event(self, wallet: str, ts: float | None) -> None:
        row = self.rows.get(wallet)
        if row is None:
            return
        ts = float(ts or time.time())
        if (row.get("last_event_ts") or 0.0) < ts:
            row["last_event_ts"] = ts
            self._dirty = True

    def note_cursor(self, wallet: str, state: dict | None) -> None:
        row = self.rows.get(wallet)
        if row is None:
            return
        if state != row.get("cursor_state"):
            row["cursor_state"] = state
            self._dirty = True

    def refresh_cursors(self, cursor_store) -> int:
        """Copy the durable cursor boundary of every live wallet from the
        tracker's cursor store (read-only on the store)."""
        if cursor_store is None:
            return 0
        n = 0
        for w, row in self.rows.items():
            if row.get("tier") not in LIVE_TIERS:
                continue
            try:
                cur = cursor_store.restore(w)
            except Exception:
                cur = None
            state = None
            if cur:
                state = {"sig": cur.get("sig"),
                         "block_time": cur.get("block_time"),
                         "updated_at": cur.get("updated_at"),
                         "owed": len(cur.get("owed") or ())}
                bt = cur.get("block_time")
                if bt and (row.get("last_event_ts") or 0.0) < float(bt):
                    row["last_event_ts"] = float(bt)
                    self._dirty = True
            if state != row.get("cursor_state"):
                row["cursor_state"] = state
                self._dirty = True
                n += 1
        return n

    def check_leaks(self, members, now: float | None = None) -> list[str]:
        """Leak check against the tracker's live membership; the result is
        kept in the file's meta for the daily line, and each leak is
        audited once per UTC day (roster/leak)."""
        now = time.time() if now is None else float(now)
        leaks = self.leaks(members)
        self.meta["leak_check"] = {"ts": now, "leaks": leaks[:200]}
        self._dirty = True
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        for w in leaks:
            if self._leaks_told.get(w) == day:
                continue
            self._leaks_told[w] = day
            try:
                self.audit.write("roster", "leak", wallet=w, decision="leak",
                                 reason="tracked-without-roster-row",
                                 evidence={"tier": self.tier(w)})
            except Exception:
                pass
        return leaks

    def reconcile(self, *, leader: dict, sensor: dict, slow: dict,
                  bench=None, now: float | None = None) -> dict:
        """The Store's safety net, run on every save AFTER the caps: the
        tier dicts are the truth of what the Store holds; any row that
        disagrees and was not moved by a named site is moved here and
        named "save-reconcile:<tier>" (counted as unnamed on the daily
        line). Rows the app owns (watch, own-ws, manual, config) are not
        touched. A bench row that is no longer benched and holds no seat
        was popped by a pass and awaits adoption: retired, named."""
        now = time.time() if now is None else float(now)
        bench = set(bench or ())
        out: dict[str, int] = {}

        def _count(k):
            out[k] = out.get(k, 0) + 1

        live: set[str] = set()
        for tier, members in (("leader", leader), ("sensor", sensor),
                              ("slow", slow)):
            for w, meta in members.items():
                if w in live:
                    continue                # fast roster owns the seat
                live.add(w)
                if self.tier(w) != tier:
                    meta = meta if isinstance(meta, dict) else {}
                    self.move(w, tier, f"save-reconcile:{tier}",
                              source=(meta.get("first_via")
                                      or meta.get("via")), by="store",
                              now=now)
                    _count("unnamed")
        for w, row in list(self.rows.items()):
            if w in live:
                continue
            tier = row.get("tier")
            if tier in STORE_TIERS and row.get("by") == "store":
                self.move(w, "bench" if w in bench else "retired",
                          "save-reconcile:left", by="store", now=now)
                _count("unnamed")
            elif tier == "bench" and w not in bench:
                self.move(w, "retired", "bench-comeback-unseated",
                          by="store", now=now)
                _count("bench-comeback-unseated")
        return out
