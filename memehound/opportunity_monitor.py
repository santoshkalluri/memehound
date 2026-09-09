"""Stable observation seats, not buy eligibility or discovery nomination."""
from __future__ import annotations

import json
import math
import os
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .fomo_discovery import is_solana_mint
from .models import QUOTE_MINTS

GROUPS = ("trending", "early", "recovery", "quiet")
CAPACITY = 200
MAX_STATE_BYTES = 4_000_000
MEMORY_LIMIT = 2000


def number(value, default=0.0):
    if isinstance(value, bool):
        return default
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default


def atomic_json(path, payload):
    path = Path(path)
    data = (json.dumps(payload, separators=(",", ":"), sort_keys=True,
                       allow_nan=False) + "\n").encode("utf-8")
    if len(data) > MAX_STATE_BYTES:
        raise ValueError("monitor snapshot exceeds size limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


@dataclass(frozen=True)
class RosterSettings:
    targets: dict = field(default_factory=lambda: dict(
        trending=60, early=60, recovery=50, quiet=30))
    min_dwell_s: float = 600
    early_age_s: float = 3600
    recovery_keep_s: float = 21600
    quiet_keep_s: float = 86400
    trend_keep_s: float = 600
    fresh_s: float = 10
    market_fresh_s: float = 180
    trend_move_pct: float = 10
    recovery_drawdown_pct: float = 20
    lease_s: float = 120

    def __post_init__(self):
        if (set(self.targets) != set(GROUPS)
                or any(type(n) is not int or n < 0 for n in self.targets.values())
                or sum(self.targets.values()) != CAPACITY):
            raise ValueError("monitor targets must allocate exactly 200 seats")
        for key, value in vars(self).items():
            if key != "targets" and (number(value, -1) <= 0):
                raise ValueError(f"invalid monitor setting: {key}")
        if self.lease_s > 300 or self.recovery_drawdown_pct >= 100:
            raise ValueError("invalid monitor lease or drawdown")


class OpportunityRoster:
    def __init__(self, data_dir, settings=None):
        self.directory = Path(data_dir)
        self.settings = settings or RosterSettings()
        self.members: dict[str, dict] = {}
        self.memory: dict[str, dict] = {}
        self.generation = 0
        self.restore_errors = 0
        self.write_errors = 0
        self.reconcile_errors = 0
        self.removals: dict[str, int] = {}
        self._restore()

    def _restore(self):
        path = self.directory / "opportunity-state.json"
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_STATE_BYTES + 1)
            if len(raw) > MAX_STATE_BYTES:
                raise ValueError("state too large")
            state = json.loads(raw)
            entries = state["entries"]
            memory = state["memory"]
            if (state.get("schema") != 1 or not isinstance(entries, list)
                    or len(entries) > CAPACITY or not isinstance(memory, dict)
                    or len(memory) > MEMORY_LIMIT):
                raise ValueError("invalid monitor state")
            members = {}
            sockets = Counter()
            for row in entries:
                mint = row["mint"]
                if (not is_solana_mint(mint) or mint in members
                        or row.get("group") not in GROUPS
                        or type(row.get("socket_id")) is not int
                        or row["socket_id"] not in (0, 1)
                        or number(row.get("entered_at"), -1) < 0):
                    raise ValueError("invalid monitor entry")
                members[mint] = {key: row[key] for key in (
                    "mint", "group", "socket_id", "entered_at", "reason")}
                sockets[row["socket_id"]] += 1
            if any(count > 100 for count in sockets.values()):
                raise ValueError("unbalanced monitor state")
            clean = {}
            for mint, rec in memory.items():
                if not is_solana_mint(mint) or not isinstance(rec, dict):
                    raise ValueError("invalid monitor memory")
                clean[mint] = {key: number(rec.get(key)) for key in (
                    "last_interest_at", "last_trending_at", "last_selected_at",
                    "peak_price", "price_at", "last_price", "recovery_at")}
                points = rec.get("recent_prices", [])
                if (not isinstance(points, list) or len(points) > 301
                        or any(not isinstance(p, list) or len(p) != 2
                               or number(p[0], -1) <= 0 or number(p[1], -1) <= 0
                               for p in points)):
                    raise ValueError("invalid price episode")
                clean[mint]["recent_prices"] = points
                if rec.get("observed_group") in GROUPS:
                    clean[mint]["observed_group"] = rec["observed_group"]
            self.members, self.memory = members, clean
            self.generation = max(0, int(state.get("generation", 0)))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            self.restore_errors += 1

    def _event(self, event, mint, now, **fields):
        path = self.directory / "opportunity-lifecycle.jsonl"
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            raw = (json.dumps(dict(event=event, mint=mint, at=now, **fields),
                              separators=(",", ":"), allow_nan=False) + "\n").encode()
            cap = 1_000_000
            if len(raw) > cap:
                raise ValueError("lifecycle record too large")
            if path.exists() and path.stat().st_size + len(raw) > cap:
                os.replace(path, str(path) + ".1")
            with path.open("ab") as stream:
                stream.write(raw)
        except (OSError, ValueError):
            self.write_errors += 1

    @staticmethod
    def _recent(stamp, now, horizon):
        stamp = number(stamp)
        return stamp > 0 and 0 <= now - stamp <= horizon

    def _classify(self, mint, tok, mentions, watch, trending, views, now):
        s = self.settings
        rec = self.memory.setdefault(mint, {})
        first = number(getattr(tok, "first_seen", 0))
        first = first if 0 < first <= now else 0
        mention = number(mentions.get(mint))
        mentioned = self._recent(mention, now, 3600)
        watchlisted = mint in watch or bool(getattr(tok, "in_watch", 0))
        interest = max(number(rec.get("last_interest_at")), first,
                       mention if mentioned else 0)
        # Watch ownership is current context, not a made-up social timestamp.
        if watchlisted:
            interest = now
        view = views.get(mint) or {}
        fresh = (view.get("status") == "fresh"
                 and self._recent(view.get("received_at"), now, s.fresh_s))
        price = number(view.get("price_usd")) if fresh else 0
        stamp = number(view.get("received_at"))
        previous_price = number(rec.get("last_price"))
        previous_at = number(rec.get("price_at"))
        previous_peak = number(rec.get("peak_price"))
        observed_high = max(price, number(view.get("high_120s"))) if fresh else 0
        own_move = (price > 0 and previous_price > 0 and
                    0 < stamp - previous_at <= 120 and
                    ((price / previous_price - 1) * 100 >= s.trend_move_pct
                     or (observed_high > previous_peak and
                         (observed_high / previous_price - 1) * 100 >= s.trend_move_pct)))
        if price > 0 and stamp > number(rec.get("price_at")):
            peak = number(rec.get("peak_price"))
            # A gap beyond the recovery horizon starts a new observed episode.
            if now - number(rec.get("price_at")) > s.recovery_keep_s:
                peak = 0
            rec.update(peak_price=max(peak, observed_high), last_price=price, price_at=stamp)
            points = [p for p in rec.get("recent_prices", []) if 0 <= stamp - p[0] <= 300]
            if points and int(points[-1][0]) == int(stamp):
                points[-1] = [stamp, price]
            else:
                points.append([stamp, price])
            rec["recent_prices"] = points[-301:]
            if view.get("reasons"):
                interest = max(interest, stamp)
        points = rec.get("recent_prices", [])
        window_move = (fresh and len(points) >= 2 and 0 < stamp - points[0][0] <= 300
                       and (price / points[0][1] - 1) * 100 >= s.trend_move_pct)
        market_at = number(getattr(tok, "_pair_market_seen_at", 0)
                           or getattr(tok, "seen_at", 0))
        market_fresh = self._recent(market_at, now, s.market_fresh_s)
        canonical_trend = (market_fresh and
                           number(getattr(tok, "chg_m5", 0)) >= s.trend_move_pct)
        fast_trend = window_move or own_move or (fresh and number(view.get("change_30s_pct")) >= s.trend_move_pct)
        list_stamp = number(trending.get(mint))
        list_trend = self._recent(list_stamp, now, 300)
        had_trend = self._recent(rec.get("last_trending_at"), now, s.recovery_keep_s)
        peak = number(rec.get("peak_price"))
        drawdown = 100 * (1 - price / peak) if price > 0 and peak > 0 else None
        rec["last_interest_at"] = interest
        if (had_trend or own_move) and drawdown is not None and drawdown >= s.recovery_drawdown_pct:
            if own_move:
                rec["last_trending_at"] = max(number(rec.get("last_trending_at")), stamp)
            rec["recovery_at"] = max(number(rec.get("recovery_at")), stamp)
            return "recovery", "observed-drawdown", 2
        recovering = self._recent(rec.get("recovery_at"), now, s.recovery_keep_s)
        if recovering and not (fresh and peak > 0 and price >= peak * .95):
            return "recovery", "recovery-observation", 2
        if canonical_trend or fast_trend or list_trend:
            observed_at = max(market_at if canonical_trend else 0,
                              stamp if fast_trend else 0,
                              list_stamp if list_trend else 0)
            rec["last_trending_at"] = max(number(rec.get("last_trending_at")), observed_at)
            rec["last_interest_at"] = max(interest, observed_at)
            rec["recovery_at"] = 0
            return "trending", "fresh-trend-context", 3
        if had_trend and self._recent(rec.get("last_trending_at"), now, s.trend_keep_s):
            return "trending", "trend-observation", 2
        birth = number(getattr(tok, "pair_created_ms", 0)) / 1000
        birth = birth if 0 < birth <= now else first
        if birth and now - birth <= s.early_age_s:
            return "early", "early-observation", 2 if mentioned else 1
        if self._recent(interest, now, s.quiet_keep_s):
            return "quiet", "context-watch" if (mentioned or watchlisted) else "retained-observation", 2 if (mentioned or watchlisted) else 0
        return None

    def record_views(self, tokens, views, *, now):
        """Remember each fast update, even between slower membership refreshes."""
        hints = {}
        for mint in self.members:
            tok = tokens.get(mint)
            if tok is not None and mint in views:
                previous = self.memory.get(mint, {}).get("observed_group", self.members[mint]["group"])
                choice = self._classify(mint, tok, {}, set(), {}, views, now)
                if choice:
                    group = choice[0]
                    self.memory[mint]["observed_group"] = group
                    if group != previous and views[mint].get("status") == "fresh":
                        if group == "trending":
                            hints[mint] = "trend-emerging"
                        elif group == "recovery":
                            hints[mint] = "recovery-watch"
        return hints

    def reconcile(self, tokens, *, held, mentions, watch, trending, views, now,
                  pending_restore=(), expired_restore=()):
        now = number(now, -1)
        if now < 0:
            raise ValueError("invalid roster time")
        candidates = {}
        exclusions = {mint: "restart-rediscovery-expired" for mint in expired_restore}
        exclusions.update({mint: "position-owned" for mint in held})
        restoring = set(pending_restore).intersection(self.members) - set(tokens) - held
        for mint in restoring:
            row = self.members[mint]
            candidates[mint] = dict(mint=mint, group=row["group"],
                                    reason=row["reason"], priority=0)
        for mint, tok in list(tokens.items()):
            if not is_solana_mint(mint) or mint in QUOTE_MINTS:
                exclusions[mint] = "not-observable-mint"
                continue
            if mint in held:
                exclusions[mint] = "position-owned"
                continue
            if getattr(tok, "gmgn_is_honeypot", None) is True:
                exclusions[mint] = "confirmed-honeypot"
                continue
            if getattr(tok, "t22_traps", None):
                exclusions[mint] = "confirmed-token-trap"
                continue
            try:
                choice = self._classify(mint, tok, mentions, watch, trending, views, now)
            except (ValueError, TypeError, AttributeError, OverflowError):
                self.reconcile_errors += 1
                choice = None
            if choice is not None:
                group, reason, priority = choice
                candidates[mint] = dict(mint=mint, group=group, reason=reason,
                                        priority=priority)
            elif mint in self.members and 0 <= now - self.members[mint]["entered_at"] < self.settings.min_dwell_s:
                row = self.members[mint]
                candidates[mint] = dict(mint=mint, group=row["group"],
                                        reason="minimum-observation", priority=0)
            else:
                exclusions[mint] = "interest-expired"

        def order(mint):
            return (-candidates[mint]["priority"],
                    number(self.memory.get(mint, {}).get("last_selected_at")), mint)

        chosen = {mint for mint in self.members if mint in candidates
                  and (mint in restoring or
                       0 <= now - self.members[mint]["entered_at"] < self.settings.min_dwell_s)}
        counts = Counter(candidates[m]["group"] for m in chosen)
        for group in GROUPS:
            need = min(CAPACITY - len(chosen), max(0, self.settings.targets[group] - counts[group]))
            pool = sorted((m for m in candidates if m not in chosen
                           and candidates[m]["group"] == group), key=order)
            chosen.update(pool[:need])
        spare = sorted((m for m in candidates if m not in chosen), key=order)
        chosen.update(spare[:CAPACITY - len(chosen)])
        sockets = Counter(self.members[m]["socket_id"] for m in chosen if m in self.members)
        members = {}
        changed = set(chosen) != set(self.members)
        for mint in sorted(chosen):
            candidate = candidates[mint]
            previous = self.members.get(mint)
            socket = previous["socket_id"] if previous else min((0, 1), key=lambda i: sockets[i])
            if previous is None:
                sockets[socket] += 1
                self.memory[mint]["last_selected_at"] = now
                self._event("admitted", mint, now, group=candidate["group"],
                            reason=candidate["reason"])
            elif previous["group"] != candidate["group"]:
                changed = True
                self._event("transition", mint, now, previous_group=previous["group"],
                            group=candidate["group"], reason=candidate["reason"])
            members[mint] = dict(mint=mint, group=candidate["group"],
                                 reason=candidate["reason"], socket_id=socket,
                                 entered_at=previous["entered_at"] if previous else now)
        for mint in set(self.members) - chosen:
            reason = exclusions.get(mint, "category1-forgotten" if mint not in tokens else "capacity-replaced")
            self.removals[reason] = self.removals.get(reason, 0) + 1
            self._event("removed", mint, now, group=self.members[mint]["group"], reason=reason)
        self.members = members
        self.generation += int(changed)
        keep = sorted(self.memory, key=lambda m: (m not in members,
                      -number(self.memory[m].get("last_interest_at")), m))[:MEMORY_LIMIT]
        self.memory = {m: self.memory[m] for m in keep}
        for mint, rec in self.memory.items():
            if mint not in members:
                rec.pop("recent_prices", None)
        entries = list(members.values())
        self.checkpoint(now=now)
        return entries

    def checkpoint(self, *, now):
        entries = list(self.members.values())
        try:
            atomic_json(self.directory / "opportunity-state.json", dict(
                schema=1, updated_at=now, generation=self.generation,
                entries=entries, memory=self.memory))
            atomic_json(self.directory / "opportunity-watchlist.json", dict(
                schema=1, updated_at=now, expires_at=now + self.settings.lease_s,
                generation=self.generation, entries=entries))
        except (OSError, ValueError, TypeError):
            self.write_errors += 1

    def health(self):
        counts = Counter(row["group"] for row in self.members.values())
        return dict(capacity=CAPACITY, selected=len(self.members),
                    groups={g: dict(target=self.settings.targets[g], selected=counts[g]) for g in GROUPS},
                    sockets={str(i): sum(row["socket_id"] == i for row in self.members.values()) for i in (0, 1)},
                    generation=self.generation, restore_errors=self.restore_errors,
                    write_errors=self.write_errors, reconcile_errors=self.reconcile_errors,
                    removals=dict(self.removals))
