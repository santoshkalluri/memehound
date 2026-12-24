"""Local Category2 fast loop: four cohorts, awareness, and recorded evidence."""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from .opportunity_history import OpportunityHistory
from .opportunity_handoff import BarReader
from .opportunity_monitor import OpportunityRoster, RosterSettings, atomic_json, number


class OpportunityMonitor:
    def __init__(self, cfg, scanner, *, positions_fn=None, trader=None,
                 kolbook=None, fomo=None):
        self.scanner = scanner
        self.positions_fn = positions_fn
        self.trader, self.kolbook, self.fomo = trader, kolbook, fomo
        section = cfg.category2
        defaults = RosterSettings()
        targets = getattr(section, "monitor_targets", defaults.targets)
        if hasattr(targets, "as_dict"):
            targets = targets.as_dict()
        settings = RosterSettings(targets=dict(targets), **{
            name: float(getattr(section, f"monitor_{name}", getattr(defaults, name)))
            for name in ("min_dwell_s", "early_age_s", "recovery_keep_s", "quiet_keep_s",
                         "fresh_s", "trend_move_pct", "recovery_drawdown_pct")})
        self.directory = Path(cfg.data_dir)
        self.handoff = BarReader(self.directory)
        self.roster = OpportunityRoster(self.directory, settings)
        self._restoring = set(self.roster.members)
        self._restore_deadline = None
        self.history = OpportunityHistory(self.directory,
            max_bytes=getattr(section, "monitor_history_max_bytes", 128_000_000),
            fresh_s=settings.fresh_s,
            move_pct=getattr(section, "monitor_attention_move_pct", 5))
        self.roster_interval = float(getattr(section, "monitor_roster_interval_s", 15))
        self.next_roster_at = 0.0
        self.views: dict[str, dict] = {}
        self.attention: dict[str, dict] = {}
        self._context_seen = {}
        self.cycles = 0
        self.snapshot_errors = 0
        self.snapshot_at = None
        self.write_errors = 0
        self.last_cycle_at = None
        self.last_cycle_s = None

    def _mentions(self, now):
        mentions = {}
        sightings = getattr(self.kolbook, "_x_sightings", None) or {}
        for mint, handles in list(sightings.items()):
            if isinstance(handles, dict):
                stamp = max((number(t) for t in handles.values()), default=0)
                if 0 < stamp <= now:
                    mentions[mint] = stamp
        ag = getattr(getattr(self.trader, "ag", None), "mints", None) or {}
        for mint, rec in list(ag.items()):
            if isinstance(rec, (list, tuple)) and rec:
                stamp = number(rec[0])
                if 0 < stamp <= now:
                    mentions[mint] = max(mentions.get(mint, 0), stamp)
        return mentions

    def _snapshot(self):
        try:
            with (self.directory / "fomo-latest.json").open("rb") as stream:
                raw = stream.read(4_000_001)
            if len(raw) > 4_000_000:
                raise ValueError("snapshot too large")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("snapshot shape")
            stamp = number(payload.get("updated_at"), -1)
            self.snapshot_at = stamp if stamp > 0 else None
            return payload
        except (OSError, ValueError, TypeError, RecursionError):
            self.snapshot_errors += 1
            self.snapshot_at = None
            return {"status": "missing", "observations": {}}

    def _context(self, tok):
        stamp = number(getattr(tok, "_pair_market_seen_at", 0)
                       or getattr(tok, "seen_at", 0))
        source = getattr(tok, "market_src", "")
        context = {"market_observed_at": stamp or None,
                   "market_source": source if isinstance(source, str) else "",
                   "sources": sorted(str(x)[:64] for x in tok.sources)[:32]}
        for field in ("market_cap_usd", "liquidity_usd", "vol_m5", "vol_h1"):
            value = number(getattr(tok, field, None), -1)
            context[field] = value if stamp > 0 and source and value > 0 else None
        for field in ("in_roster", "in_watch", "confluence"):
            value = getattr(tok, field, None)
            context[field] = number(value) if value is not None else None
        return context

    def cycle(self, *, now=None):
        live_clock = now is None
        now = time.time() if now is None else float(now)
        cycle_at = now
        started = time.monotonic()
        tokens = self.scanner.tokens
        held = set(self.positions_fn() or ()) if self.positions_fn else set()
        # Scanner starts empty and rediscovers asynchronously. Retain only
        # previously selected seats for a bounded bootstrap grace, without
        # admitting synthetic tokens to Category 1 or the trading registry.
        if self._restore_deadline is None:
            self._restore_deadline = now + min(600, self.roster.settings.min_dwell_s)
        rediscovered = self._restoring.intersection(tokens)
        self._restoring.difference_update(rediscovered)
        expired = set(self._restoring) if now >= self._restore_deadline else set()
        pending = self._restoring - expired - held
        # Held coins and forgotten registry entries release immediately; a
        # price gap alone never forces a roster rebuild or market conclusion.
        if (now >= self.next_roster_at or held.intersection(self.roster.members)
                or set(self.roster.members) - set(tokens) - pending
                or rediscovered or expired):
            self.roster.reconcile(tokens, held=held, mentions=self._mentions(now),
                watch=set(getattr(self.trader, "second_look", None) or ()),
                trending=dict(getattr(self.fomo, "trending_latest", None) or {}),
                views=self.views, now=now, pending_restore=pending,
                expired_restore=expired)
            self.next_roster_at = now + self.roster_interval
        self._restoring.difference_update(expired | held)
        active = set(self.roster.members)
        removed = set(self.views) - active
        for mint in removed:
            if mint in tokens and hasattr(tokens[mint], "opportunity"):
                delattr(tokens[mint], "opportunity")
            self._context_seen.pop(mint, None)
        payload = self._snapshot()
        if live_clock:
            now = max(now, time.time())
        completed = self.handoff.read(now)
        if live_clock:
            # Validate against receipt time after I/O, not the cycle's old
            # timestamp. Never move behind the handoff's eligibility cutoff.
            now = max(now, time.time())
        stats = payload.get('stats')
        journal_producer = isinstance(stats, dict) and 'handoff_records' in stats
        if completed is not None or journal_producer:
            # Only the ordered handoff advances bar cursors. Display bars can
            # be newer than unread backlog and would make replay skip it.
            payload['second_bars'] = completed or []
        self.views = self.history.ingest(payload, active, now=now)
        observation_tokens = dict(tokens)
        for mint in pending:
            observation_tokens[mint] = SimpleNamespace(sources=set())
        for mint, reason in self.roster.record_views(observation_tokens, self.views, now=now).items():
            self.views[mint]["reasons"] = list(dict.fromkeys(
                self.views[mint]["reasons"] + [reason]))
        self.attention = {m: event for m, event in self.attention.items()
                          if m in active and now - event["at"] <= 60}
        rows = []
        for mint, view in self.views.items():
            tok = observation_tokens.get(mint)
            if tok is None:
                continue
            member = self.roster.members[mint]
            tok.opportunity = {**view, "group": member["group"],
                               "monitored_since": member["entered_at"]}
            context = self._context(tok)
            context["registry_status"] = "awaiting-rediscovery" if mint in pending else "present"
            if context != self._context_seen.get(mint):
                self.roster._event("context", mint, now, group=member["group"], **context)
                self._context_seen[mint] = context
            if view["reasons"]:
                attention = dict(mint=mint, at=now, reasons=list(view["reasons"]),
                                 generation=view["generation"])
                self.attention[mint] = attention
                self.roster._event("attention", mint, now, reasons=attention["reasons"],
                                   generation=attention["generation"])
            rows.append(dict(mint=mint, **tok.opportunity, context=context))
        try:
            atomic_json(self.directory / "opportunity-latest.json", dict(
                schema=1, updated_at=now, coins=rows, attention=list(self.attention.values()),
                health=self.health(now=now)))
        except (OSError, ValueError, TypeError):
            self.write_errors += 1
        self.cycles += 1
        self.last_cycle_at = cycle_at
        self.last_cycle_s = round(time.monotonic() - started, 4)
        return self.views

    def close(self, *, now=None):
        now = time.time() if now is None else float(now)
        self.roster.checkpoint(now=now)

    def health(self, *, now=None):
        now = time.time() if now is None else float(now)
        history = self.history.health(now)
        age = now - self.snapshot_at if self.snapshot_at is not None else None
        if age is None or not 0 <= age <= self.roster.settings.fresh_s:
            history["reported_feedstatus"] = history["feedstatus"]
            history["reported_connected_sockets"] = history["connected_sockets"]
            history["feedstatus"] = "stale" if age is not None else "unknown"
            history["connected_sockets"] = None
        return dict(roster=self.roster.health(), history=history, snapshot_age_s=age,
                    handoff=self.handoff.health(),
                    awaiting_rediscovery=len(self._restoring),
                    snapshot_errors=self.snapshot_errors, write_errors=self.write_errors,
                    cycles=self.cycles, last_cycle_at=self.last_cycle_at,
                    last_cycle_s=self.last_cycle_s, attention=len(self.attention),
                    lifecycle_cap_bytes=2_000_000)
