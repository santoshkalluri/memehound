"""Wallet Book: every interesting wallet, labeled once, remembered forever.

The AG-style universal classifier (§5): cheap immutable labels filled lazily,
derived labels recomputed only on new evidence, trader-lane classification,
and transport-tier allocation (wallets earn bandwidth).
"""
from __future__ import annotations

import json
import os
import time

# Trader lanes (§5) — the user's four kinds plus the insider class.
ACTIVE_COPY = "active-copy"
REACTIVATED = "reactivated-whale"
OPEN_THESIS = "open-thesis"
DORMANT = "dormant-alumni"
INSIDER = "insider"

# Transport tiers. Only OWN_WS events may ever trigger an entry (§5).
OWN_WS, CIELO, GMGN_TG, NONE = "own_ws", "cielo", "gmgn_tg", "none"
DEFAULT_CAPACITY = {OWN_WS: 45, CIELO: 50, GMGN_TG: 2000}

DORMANT_AFTER_D = 14.0     # no trade for this long => dormant
WAKE_WINDOW_D = 2.0        # first trade within this window after dormancy => reactivated

# A Cielo seat is only worth spending on a wallet with a real track record.
# Same bar v1's watch tier uses (app.py:1348-1350) so the two tiers rank the
# same population and a wallet promoted out of one is eligible for the other.
WATCHER_MIN_CLOSED = 3


class WalletBook:
    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.pending_labels: set[str] = set()   # lazy labeling queue (§5)

    # -- row shape -------------------------------------------------------------
    @staticmethod
    def _new_row(wallet: str, now: float) -> dict:
        return {
            "wallet": wallet, "first_seen": now, "last_trade_at": None,
            "prev_trade_at": None,
            # immutable cheap labels — fetched once, never refetched
            "labels": {},           # age_days, tx_count, funding_class, funder
            "labeled_at": None,
            # derived labels — recomputed on new evidence only
            "insider": None,        # {"why": ...} or None
            "prior_launches": 0, "prior_moons": 0, "prior_rugs": 0,
            # expensive label — scout funnel writes this, we only mirror
            "grade": None,          # {"passed", "net_sol", "win_rate", "closed", "graded_at"}
            "recent_realized_sol": 0.0,
            "open_value_usd": 0.0,
            "lane": None,
            "transport": NONE,
        }

    def get(self, wallet: str) -> dict | None:
        return self.rows.get(wallet)

    # -- sighting / lazy fill (§5) ------------------------------------------------
    def see(self, wallet: str, now: float | None = None) -> dict:
        """First appearance in interesting tape => row + labeling queue."""
        now = now or time.time()
        row = self.rows.get(wallet)
        if row is None:
            row = self.rows[wallet] = self._new_row(wallet, now)
            self.pending_labels.add(wallet)
        return row

    def next_to_label(self, n: int = 10) -> list[str]:
        return sorted(self.pending_labels)[:n]

    def apply_labels(self, wallet: str, now: float | None = None, **labels) -> None:
        """Store the cheap pass (age, tx_count, funding_class, funder).
        Immutable: once labeled, repeat calls only fill gaps."""
        row = self.see(wallet, now)
        for k, v in labels.items():
            if v is not None and row["labels"].get(k) is None:
                row["labels"][k] = v
        row["labeled_at"] = row["labeled_at"] or (now or time.time())
        self.pending_labels.discard(wallet)

    # -- derived: insider (recompute only on new lineage evidence) ----------------
    def derive_insider(self, wallet: str, tainted_funders: set,
                       bundled_with_dev: bool = False) -> bool:
        row = self.rows.get(wallet)
        if row is None:
            return False
        funder = row["labels"].get("funder")
        why = None
        if funder and funder in tainted_funders:
            why = f"funder-lineage:{funder}"
        elif bundled_with_dev:
            why = "same-slot-bundle-with-dev"
        row["insider"] = {"why": why} if why else None
        return row["insider"] is not None

    # -- activity + grades ----------------------------------------------------------
    def note_trade(self, wallet: str, now: float | None = None) -> None:
        now = now or time.time()
        row = self.see(wallet, now)
        last = row["last_trade_at"]
        prev = row["prev_trade_at"]
        if last is None:
            row["last_trade_at"] = now
        elif now >= last:
            row["prev_trade_at"] = last
            row["last_trade_at"] = now
        elif prev is None or now > prev:
            row["prev_trade_at"] = now

    def note_grade(self, wallet: str, passed: bool, net_sol: float,
                   win_rate: float, closed: int,
                   now: float | None = None) -> None:
        row = self.see(wallet, now)
        row["grade"] = {"passed": passed, "net_sol": net_sol,
                        "win_rate": win_rate, "closed": closed,
                        "graded_at": now or time.time()}
        if passed:
            row["recent_realized_sol"] = net_sol

    # -- lane classification (§5): copy permission = recent realized edge -------------
    def classify(self, wallet: str, now: float | None = None) -> str | None:
        row = self.rows.get(wallet)
        if row is None:
            return None
        now = now or time.time()

        if row["insider"]:
            row["lane"] = INSIDER          # never copyable, most predictive
            return INSIDER

        last = row["last_trade_at"]
        prev = row["prev_trade_at"]
        idle_d = None if last is None else (now - last) / 86400.0
        grade = row["grade"] or {}

        if idle_d is not None and idle_d > DORMANT_AFTER_D:
            row["lane"] = DORMANT
        elif (last is not None and prev is not None
              and (last - prev) / 86400.0 > DORMANT_AFTER_D
              and (now - last) / 86400.0 <= WAKE_WINDOW_D):
            # first trade after a long sleep — wakeup alert, not auto-copy
            row["lane"] = REACTIVATED
        elif grade.get("passed") and row["recent_realized_sol"] > 0:
            row["lane"] = ACTIVE_COPY
        elif row["open_value_usd"] > 0 and not grade.get("passed"):
            row["lane"] = OPEN_THESIS      # token signal, not copy signal
        else:
            row["lane"] = row["lane"] or OPEN_THESIS
        return row["lane"]

    # -- transport allocation (§5): wallets earn bandwidth ------------------------------
    def allocate_transport(self, capacity: dict | None = None,
                           now: float | None = None,
                           streamed: set | None = None) -> dict:
        """Assign transports by priority: active-copy fills own WS; the best
        wallets we do NOT already stream ourselves fill Cielo; everything else
        interesting rides GMGN TG. Insiders and dormant wallets sit in the
        broad tier — they are watch targets, never copy bandwidth.

        `streamed` is the set of wallets v1 already subscribes to on its own
        Helius WebSocket: the copy roster, the sensors, the slow roster and
        the watch tier (app.py:1319-1354). Cielo is a SEPARATE free tracker
        with 50 seats, so its only value is coverage we do not otherwise
        have. A seat spent on a wallet we already stream buys nothing.

        MEASURED 2026-08-02, before this rule existed: 47 of the 50 Cielo
        wallets were already on Helius (12 copy roster + 35 watch tier). The
        tier was holding active-copy edge ranks 46-95 — the copy list's
        near-misses — because `copyable` overflowed into it and there are 487
        active-copy wallets against 95 own-WS+Cielo seats, so the branch that
        was meant to fill Cielo never ran.

        Cielo membership is deliberately STICKY. An incumbent keeps its seat
        for as long as it stays eligible, and only vacancies are refilled by
        edge. Selection by rank alone churned 28-45 of the 50 PER DAY against
        five days of real snapshots — the wallets were stable (47-50 of 50
        stayed in the pool) but their ranking was not, and there is an hourly
        sync in front of this list that can only remove 5 wallets an hour.
        With incumbency the same five days churn 0-6 per interval."""
        cap = dict(DEFAULT_CAPACITY)
        if capacity:
            cap.update(capacity)
        now = now or time.time()

        def edge(row):
            g = row["grade"] or {}
            return (g.get("net_sol") or 0.0) * (g.get("win_rate") or 0.0)

        for w in self.rows:
            self.classify(w, now)

        rows = list(self.rows.values())
        copyable = sorted((r for r in rows if r["lane"] == ACTIVE_COPY),
                          key=edge, reverse=True)
        priority = sorted((r for r in rows if r["lane"] == REACTIVATED
                           or (r["lane"] == OPEN_THESIS and r["grade"])),
                          key=edge, reverse=True)
        rest = [r for r in rows if r["lane"] in (OPEN_THESIS, DORMANT, INSIDER)]

        # Cielo's tier: watch lanes only (active-copy wallets are copy
        # candidates, and the ones worth copying already hold an own-WS seat),
        # never something v1 streams itself, and never an ungraded punt.
        # Incumbents sort first so a seat is only ever lost by falling out of
        # the pool, not by drifting a few places down the ranking.
        streamed = streamed or set()
        incumbent = {w for w, r in self.rows.items() if r["transport"] == CIELO}
        watchers = sorted(
            (r for r in rows
             if r["lane"] != ACTIVE_COPY
             and r["wallet"] not in streamed
             and ((r["grade"] or {}).get("net_sol") or 0.0) > 0
             and ((r["grade"] or {}).get("closed") or 0) >= WATCHER_MIN_CLOSED),
            key=lambda r: (r["wallet"] not in incumbent, -edge(r), r["wallet"]))

        assigned = {OWN_WS: [], CIELO: [], GMGN_TG: []}
        for r in rows:
            r["transport"] = NONE
        for r in watchers[:cap[CIELO]]:
            assigned[CIELO].append(r["wallet"])
            r["transport"] = CIELO
        for r in copyable:
            # own WS first; the overflow rides the broad tier. It must NOT
            # fall into Cielo — that is what filled the tier with near-misses.
            tier = OWN_WS if len(assigned[OWN_WS]) < cap[OWN_WS] else GMGN_TG
            if len(assigned.get(tier, [])) < cap.get(tier, 0):
                assigned[tier].append(r["wallet"])
                r["transport"] = tier
        for r in priority:
            if r["transport"] == NONE and len(assigned[GMGN_TG]) < cap[GMGN_TG]:
                assigned[GMGN_TG].append(r["wallet"])
                r["transport"] = GMGN_TG
        for r in rest:
            if r["transport"] == NONE and len(assigned[GMGN_TG]) < cap[GMGN_TG]:
                assigned[GMGN_TG].append(r["wallet"])
                r["transport"] = GMGN_TG
        return assigned

    # -- persistence (atomic snapshot; §6) ------------------------------------------
    def save(self, path: str) -> None:
        tmp = path + ".tmp"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            for row in self.rows.values():
                fh.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: str) -> "WalletBook":
        book = cls()
        if not os.path.exists(path):
            return book
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                book.rows[d["wallet"]] = d
                if d.get("labeled_at") is None:
                    book.pending_labels.add(d["wallet"])
        return book

    def stats(self) -> dict:
        lanes: dict[str, int] = {}
        transports: dict[str, int] = {}
        for r in self.rows.values():
            lanes[r["lane"] or "?"] = lanes.get(r["lane"] or "?", 0) + 1
            transports[r["transport"]] = transports.get(r["transport"], 0) + 1
        return {"wallets": len(self.rows), "pending_labels": len(self.pending_labels),
                "lanes": lanes, "transports": transports}
