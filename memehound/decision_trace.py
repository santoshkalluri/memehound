"""Category 3A/3F baseline observability. Never grants entry permission.

Scopes belong to one asyncio task, Trader and mint. No mutable per-mint
"last result" crosses concurrent attempts or survives as trading permission.
The existing audit store owns retention; this module owns no background work.
"""
from __future__ import annotations

import asyncio
import copy
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import hashlib
import json
import time
from uuid import uuid4


_decision = ContextVar("entry_decision", default=None)
_entry = ContextVar("entry_attempt", default=None)
POLICY_VERSION = "baseline-v1"
POLICY_FIELDS = {
    "copy": (
        "enabled", "require_safety", "max_entry_slip_pct", "max_chase_m5_pct",
        "max_open_positions", "paper_max_open_positions", "max_sol_per_trade",
        "daily_sol_budget", "paper_daily_sol_budget", "paper_budget_ration",
        "slippage_bps", "fresh_green_paper", "fresh_green_max_age_min",
        "fresh_green_age_from", "fresh_green_old_alive",
        "fresh_green_symbol_cooldown_h", "regime_lookback", "regime_min_hit",
        "min_regime_samples", "re_look_paper", "re_look_max_open",
        "re_look_size_sol", "accum_paper", "accum_per_day", "accum_size_sol",
        "whale_fomo_paper", "smart_inflow_paper", "min_inflow_proven",
        "slow_copy_paper", "slow_max_open", "slow_size_sol",
        "explore_probes_per_day", "explore_size_sol", "max_positions_per_leader",
        "convergence_window_min", "convergence_red_candle_m5",
        "convergence_min_age_min", "sensor_quorum",
    ),
    "radar": ("min_liquidity_usd", "old_alive_min_liq_usd",
              "old_alive_min_vol5_usd"),
    "score": ("organic_unknown_passes",),
    "honeypot": ("min_roundtrip_pct",),
}


def _error(trader, exc):
    # Diagnostics cannot change entry permission or hide an original exception.
    trader.decision_trace_errors = getattr(trader, "decision_trace_errors", 0) + 1
    try:
        trader.log(f"category3 trace error: {type(exc).__name__}")
    except Exception:
        pass


def _emit(trader, stage, action, **fields):
    try:
        trader.audit.write(stage, action, **fields)
    except Exception as exc:
        _error(trader, exc)


def _current(var, trader=None, mint=None):
    ctx = var.get()
    if ctx is None:
        return None
    try:
        task = asyncio.current_task()
    except RuntimeError:  # to_thread inherits context, but not task ownership
        return None
    if (ctx.task is not task
            or (trader is not None and ctx.trader is not trader)
            or (mint is not None and ctx.mint != mint)):
        return None
    return ctx


def _inputs(obj):
    from .audit import token_snapshot
    from .field_provenance import snapshot_fields
    from .models import Token
    if isinstance(obj, Token):
        value = token_snapshot(obj)
        for key in ("mint_renounced", "freeze_renounced", "t22_traps",
                    "shakeout", "inflow_promising", "first_seen_price"):
            value[key] = getattr(obj, key, None)
        value["provenance"] = snapshot_fields(obj, (
            "price_usd", "liquidity_usd", "vol_m5", "tape_organic",
            "mint_renounced", "freeze_renounced", "roundtrip_pct"))
    else:
        value = {k: getattr(obj, k, None) for k in (
            "mint", "wallet", "side", "ts", "sig", "source", "stale",
            "sol_amount", "token_amount", "source_lag_s")}
    return copy.deepcopy(value)


def _policy(trader):
    # Explicit allowlist: never serialize cfg, credentials or provider responses.
    out = {}
    for section, names in POLICY_FIELDS.items():
        cfg = getattr(trader.cfg, section, None)
        out[section] = {name: getattr(cfg, name, None) for name in names}
    return out


def classify(reason, *, action="", decision=""):
    """Interpret an observed baseline refusal, not evaluate a trading policy."""
    if reason == "already-held":
        return "HELD", "position-management"
    if reason in {"disabled", "copy-disabled", "live-mode", "sensor-watch-only",
                  "gmgn-vote-disabled", "gmgn-vote-recorded", "sensor-observation"}:
        return "OBSERVE_ONLY", "authorized-policy-change"
    if (reason in {"tape-organic-unknown", "liquidity-unknown", "no-token-data",
                   "age-unknown", "stale-event", "authorities-unverified",
                   "jupiter-divergence", "invalid-quote-evidence"}
            or action.startswith("paper_entry_quote")
            or reason.startswith("invalid-paper")):
        return "WAIT_DATA", "required-data-change"
    if reason in {"rug-ban", "banned-leader", "safety", "red-verdict",
                  "bad-roundtrip"} or action == "entry_blocked_lineage":
        return "BLOCKED_RISK", "authoritative-risk-review"
    if "cooldown" in reason or reason == "fade-churn-24h":
        return "DEFERRED_PORTFOLIO", "cooldown-expiry-and-revalidation"
    if reason in {"slot-full", "daily-budget", "already-inflight", "capacity",
                  "max-open-positions", "slow-max-open", "leader-slot-cap",
                  "daily-cap", "breaker", "size-too-small",
                  "network-fee-exceeds-headroom"}:
        return "DEFERRED_PORTFOLIO", "portfolio-or-budget-change"
    if reason in {"live-integrity-unverified", "live-buy-failed",
                  "live-fill-missing", "live-post-balance-missing"}:
        return "WAIT_DATA", "executor-reconciliation"
    return "WATCH_SETUP", "relevant-evidence-or-policy-change"


@dataclass
class Decision:
    trader: object
    obj: object
    lane: str
    task: object = field(default_factory=asyncio.current_task)
    decision_id: str = field(default_factory=lambda: uuid4().hex)
    evaluated_at: float = field(default_factory=time.time)
    observations: list = field(default_factory=list)
    observations_dropped: int = 0
    last_entry: dict = field(default_factory=dict)
    inputs: dict = field(init=False)
    policy: dict = field(init=False)

    def __post_init__(self):
        self.mint = self.obj.mint
        self.inputs = _inputs(self.obj)
        self.inputs["captured_at"] = self.evaluated_at
        self.inputs["field_generation"] = getattr(self.obj, "_field_generation", None)
        self.inputs["portfolio"] = {
            "open_positions": len(self.trader.positions),
            "opening": len(self.trader._opening),
            "day_spent_sol": self.trader.day_spent_sol,
            "day_reserved_sol": self.trader.day_reserved_sol,
            "mode": "live" if self.trader.executor is not None else "paper",
        }
        self.policy = _policy(self.trader)
        self.policy_id = hashlib.sha256(json.dumps(
            self.policy, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def record(self, action="evaluated", interrupted=""):
        terminal = next((row for row in reversed(self.observations)
                         if row["stage"] in {"strategy", "copy"}
                         and row.get("decision") in {
                             "skip", "reject", "blocked", "shadow-only",
                             "record", "observe-only"}), {})
        result = self.last_entry
        reason = result.get("reason") or terminal.get("reason") or "no-entry-request"
        cause = result.get("cause_action") or terminal.get("action", "")
        state, condition = classify(reason, action=cause)
        if result.get("outcome") == "booked":
            state, condition = "HELD", "position-management"
        elif result.get("outcome") == "uncertain":
            state, condition = "WAIT_DATA", "executor-reconciliation"
        elif interrupted:
            state, condition = "WAIT_DATA", "interrupted-evaluation-retry"
            reason = interrupted
        if action == "requested":
            state, reason, condition = "ENTRY_REQUESTED", "caller-requested-entry", "executor-outcome"
        reasons = [reason]
        if terminal.get("reason") and terminal["reason"] not in reasons:
            reasons.append(terminal["reason"])
        _emit(self.trader, "decision", action, mint=self.mint, lane=self.lane,
              decision_id=self.decision_id, policy_version=POLICY_VERSION,
              policy_id=self.policy_id, policy=self.policy,
              evaluated_at=self.evaluated_at, state=state, decision=state,
              reason=reason, reasons=reasons,
              next_evaluation={"condition": condition, "scheduled": False},
              inputs=self.inputs, observations=self.observations,
              observations_dropped=self.observations_dropped,
              snapshot_id=self.decision_id + ":inputs",
              input_scope="baseline-lane-inputs-and-observed-gates",
              interrupted=interrupted or None, **{
                  k: result[k] for k in ("intent_id", "operation_id", "outcome")
                  if k in result})


@dataclass
class Entry:
    trader: object
    mint: str
    decision: Decision
    task: object = field(default_factory=asyncio.current_task)
    intent_id: str = field(default_factory=lambda: uuid4().hex)
    reason: str = ""
    cause_action: str = ""
    cause_evidence: dict = field(default_factory=dict)
    booked: bool = False
    merged: bool = False


def links(trader, mint):
    ctx = _current(_entry, trader, mint)
    if ctx is not None:
        return {"decision_id": ctx.decision.decision_id, "intent_id": ctx.intent_id}
    return {}


def observe_audit(audit, stage, action, fields):
    """Attach causal fields and retain gate facts BEFORE audit evidence slimming."""
    if stage not in {"strategy", "copy", "wallet", "trade"}:
        return
    ctx = _current(_decision, mint=fields.get("mint"))
    if ctx is None or ctx.trader.audit is not audit:
        return
    # Never attach an entry ID to an eviction/exit on another mint.
    if fields.get("mint") != ctx.mint:
        return
    fields["decision_id"] = ctx.decision_id
    entry = _current(_entry, ctx.trader, ctx.mint)
    if entry:
        fields["intent_id"] = entry.intent_id
        if stage == "trade" and (fields.get("decision") in {"skip", "reject"}
                                 or action == "executor_result"):
            entry.reason = str(fields.get("reason") or action)
            entry.cause_action = action
            entry.cause_evidence = copy.deepcopy(fields.get("evidence") or {})
        if stage == "trade" and action in {"open", "live_buy_merged"}:
            entry.booked = True
            entry.merged = action == "live_buy_merged"
    elif ctx.last_entry and stage in {"strategy", "copy"}:
        fields["intent_id"] = ctx.last_entry["intent_id"]
        fields["entry_outcome"] = ctx.last_entry["outcome"]
        fields["entry_reason"] = ctx.last_entry["reason"]
    if stage in {"strategy", "copy"}:
        row = {"stage": stage, "action": action}
        row.update(copy.deepcopy({k: fields[k] for k in (
            "decision", "reason", "evidence") if k in fields}))
        # One invocation has only a handful of gates; this isn't a tick history.
        if len(ctx.observations) >= 16:
            ctx.observations.pop(0)
            ctx.observations_dropped += 1
        ctx.observations.append(row)


def refuse(trader, mint, reason, **evidence):
    _emit(trader, "trade", "entry_refused", mint=mint, decision="skip",
          reason=reason, evidence=evidence)
    return False


def execution_result(trader, mint, reason, **evidence):
    # A failed executor call may already have broadcast. Classify only after
    # consulting this intent's durable operation, not from its boolean alone.
    _emit(trader, "trade", "executor_result", mint=mint,
          decision="reconcile-outcome", reason=reason, evidence=evidence)
    return False


def lane_skip(trader, mint, lane, reason, **evidence):
    _emit(trader, "strategy", lane, mint=mint, decision="skip",
          reason=reason, evidence=evidence)


def traced_lane(lane, *, buy_only=False):
    def decorate(fn):
        @wraps(fn)
        async def wrapped(trader, obj, *args, **kwargs):
            if buy_only and getattr(obj, "side", None) != "BUY":
                return await fn(trader, obj, *args, **kwargs)
            try:
                ctx = Decision(trader, obj, lane)
            except Exception as exc:
                _error(trader, exc)
                return await fn(trader, obj, *args, **kwargs)
            token = _decision.set(ctx)
            interrupted = ""
            try:
                return await fn(trader, obj, *args, **kwargs)
            except asyncio.CancelledError:
                interrupted = "cancelled"
                raise
            except BaseException as exc:
                interrupted = type(exc).__name__
                raise
            finally:
                try:
                    ctx.record(interrupted=interrupted)
                except Exception as exc:
                    _error(trader, exc)
                finally:
                    _decision.reset(token)
        return wrapped
    return decorate


def _finish_entry(entry, ok, interrupted):
    trader, ctx = entry.trader, entry.decision
    pos = trader.positions.get(entry.mint)
    owned_position = bool(pos and (
        pos.evidence.get("intent_id") == entry.intent_id
        or pos.evidence.get("last_entry", {}).get("intent_id") == entry.intent_id))
    operation = None
    journal = getattr(trader.executor, "journal", None)
    if journal is not None and callable(getattr(journal, "operations", None)):
        operation = next((op for op in journal.operations().values()
                          if op.get("context", {}).get("intent_id")
                          == entry.intent_id), None)
    outcome = "refused"
    reason = entry.reason or "unreported-entry-refusal"
    if ok or entry.booked:
        outcome, reason = "booked", "merged" if entry.merged else "booked"
    elif owned_position:
        outcome, reason = "uncertain", "booking-incomplete"
    elif operation and operation.get("state") not in {"failed", "abandoned"}:
        outcome = "uncertain"
        reason = entry.reason or "live-recovery-required"
    elif interrupted:
        outcome = "cancelled" if interrupted == "cancelled" else "failed"
        reason = interrupted
    result = dict(decision_id=ctx.decision_id, intent_id=entry.intent_id,
                  outcome=outcome, reason=reason, cause_action=entry.cause_action,
                  cause_evidence=entry.cause_evidence)
    if operation:
        result.update(operation_id=operation["id"], operation_state=operation["state"])
    ctx.last_entry = result
    _emit(trader, "entry", "outcome", mint=entry.mint, lane=ctx.lane,
          interrupted=interrupted or None, **result)


def traced_entry(fn):
    @wraps(fn)
    async def wrapped(trader, tok, sol, reason, leader, sol_price):
        ctx = _current(_decision, trader, tok.mint)
        parent_token = None
        try:
            standalone = ctx is None
            if ctx is None:
                ctx = Decision(trader, tok, reason)
            entry = Entry(trader, tok.mint, ctx)
            if standalone:
                parent_token = _decision.set(ctx)
        except Exception as exc:
            _error(trader, exc)
            return await fn(trader, tok, sol, reason, leader, sol_price)
        token = _entry.set(entry)
        ok, interrupted = False, ""
        try:
            try:
                ctx.record(action="requested")
                _emit(trader, "entry", "requested", mint=tok.mint, lane=ctx.lane,
                      **links(trader, tok.mint), requested_sol=sol,
                      entry_reason=reason, leader=leader,
                      inputs=_inputs(tok))
            except Exception as exc:
                _error(trader, exc)
            ok = await fn(trader, tok, sol, reason, leader, sol_price)
            return ok
        except asyncio.CancelledError:
            interrupted = "cancelled"
            raise
        except BaseException as exc:
            interrupted = type(exc).__name__
            raise
        finally:
            try:
                _finish_entry(entry, ok, interrupted)
                if parent_token is not None:
                    ctx.record(interrupted=interrupted)
            except Exception as exc:
                _error(trader, exc)
            finally:
                _entry.reset(token)
                if parent_token is not None:
                    _decision.reset(parent_token)
    return wrapped
