"""Max-age sweep: the owner's rule of 2026-09-03 — "max hold time is 20
days, no reason in having dead bags more than 40 days".

Observed before this change (data/trader_state.json, 2026-09-03): 18 of 39
open positions older than 20 days ($288.84 basis), all 330 legacy micro
bags older than 20 days ($365.75 basis); `exits.max_hold_min` is 0 and the
max-hold rung inside `_exit_ladder` only runs on a fresh mark, so a coin
with no price never reaches a clock exit. Three positions carry a
paper-exit pending on `client_error` at 612 / 369 / 23 attempts — the
"immortal" class: a pending blocks every other close on the mint and is
retried forever.

Under test: a maintenance-epoch sweep (knob-gated, dark by default) that
closes positions past `exits.max_age_days` and bags past
`exits.bag_max_age_days` through the normal paper exit truth, at most
`exits.max_age_per_epoch` attempts per epoch, oldest first; and the
escalation that retires a holding whose pending has sat on Jupiter-side
UNKNOWN outcomes for `exits.unquotable_after_h` while the SOL->USDC
control quote is healthy. RED-first: every pin fails against a trader
without the sweep.
"""
import asyncio
import json
import os
import time

import pytest

from memehound import config
from memehound.models import Position, SOL_MINT, USDC_MINT
from memehound.trader import PaperExitKind, PaperExitQuote, Trader

DAY = 86400.0
SOL_USD = 100.0


class _Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})

    def named(self, action):
        return [r for r in self.rows if r["action"] == action]


def _mint(i: int) -> str:
    return f"AGE{i:02d}" + "x" * 39


def _position(mint: str, age_days: float, *, qty: float = 10.0,
              entry: float = 1.0) -> Position:
    return Position(
        mint=mint, symbol=f"S{mint[3:5]}", qty=qty, entry_price=entry,
        opened=time.time() - age_days * DAY, pair_address="PAIR",
        sol_in=0.1, usd_in=qty * entry, reason="copy:LEAD")


def _bag(mint: str, age_days: float, *, qty: float = 1000.0,
         entry: float = 0.01, route: str = "alive") -> dict:
    now = time.time()
    return {"mint": mint, "symbol": f"B{mint[3:5]}", "qty": qty,
            "entry_price": entry, "keep_px": entry, "peak": entry,
            "last_px": entry, "last_px_t": now, "t": now - age_days * DAY,
            "from": "trailing-stop", "kind": "micro", "decimals": 6,
            "qty_raw": int(qty * 10 ** 6), "route": route,
            # probed a moment ago: the rationed bag probe stays throttled,
            # so the only Jupiter traffic in these tests is the sweep's
            "probe_t": now}


def _trader(cfg, *, max_age_days=20, bag_max_age_days=0, per_epoch=5,
            unquotable_after_h=24) -> Trader:
    cfg._d["exits"]["max_age_days"] = max_age_days
    cfg._d["exits"]["bag_max_age_days"] = bag_max_age_days
    cfg._d["exits"]["max_age_per_epoch"] = per_epoch
    cfg._d["exits"]["unquotable_after_h"] = unquotable_after_h
    t = Trader(cfg, cfg.data_dir)
    t.audit = _Audit()
    return t


def _quote_stub(t, outcomes: dict, calls: list):
    """Deterministic `_paper_exit_quote`: outcomes[mint] in
    quote | no_route | unknown. Records every call."""
    async def quoted(mint, qty, decimals, sol_price, requested_raw=None,
                     *, trigger_price=0.0):
        calls.append(mint)
        raw = requested_raw or int(qty * 10 ** decimals)
        sold = raw / (10 ** decimals)
        kind = outcomes.get(mint, "quote")
        if kind == "quote":
            proceeds = 0.5 * sold           # fill $0.50/token, fee-free
            return PaperExitQuote(
                PaperExitKind.QUOTE, requested_raw=raw, sold_qty=sold,
                out_lamports=int(proceeds / sol_price * 1e9),
                proceeds_usd=proceeds, fill_price=0.5,
                evidence={"source": "test-quote",
                          "net_out_lamports": int(proceeds / sol_price * 1e9)})
        if kind == "no_route":
            return PaperExitQuote(
                PaperExitKind.NO_ROUTE, requested_raw=raw, sold_qty=sold,
                reason="verified-no-route",
                evidence={"source": "jupiter-verified-no-route"})
        return PaperExitQuote(PaperExitKind.UNKNOWN, requested_raw=raw,
                              reason="client_error")
    t._paper_exit_quote = quoted


def _control_stub(monkeypatch, healthy: bool, calls: list | None = None):
    """`S.jup_quote` answering ONLY the SOL->USDC control; every other
    pair fails typed (server_error), so the reaper can never route."""
    async def jup(in_mint, out_mint, raw, _slippage=250, **kwargs):
        if calls is not None:
            calls.append((in_mint, out_mint, raw))
        oc = kwargs.get("outcome")
        if in_mint == SOL_MINT and out_mint == USDC_MINT and healthy:
            if oc is not None:
                oc["kind"] = "ok"
            return {"inAmount": str(raw), "outAmount": "15000000000"}
        if oc is not None:
            oc["kind"] = "server_error"
        return None
    monkeypatch.setattr("memehound.trader.S.jup_quote", jup)


def _quiet_pass(t, monkeypatch):
    """The per-position exit pass is another engine; keep it out of the
    picture so every close here is the sweep's."""
    async def noop(*_a, **_k):
        return None
    monkeypatch.setattr(t, "_refresh_position_pass", noop)


def _refresh(t):
    asyncio.run(t.refresh({}, {}, SOL_USD))


def _ledger(t):
    path = os.path.join(t.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def _closes(t, reason=None):
    rows = [r for r in _ledger(t) if r.get("kind") == "close"]
    return [r for r in rows if reason is None or r.get("reason") == reason]


def _pending(t, mint):
    return t.positions[mint].evidence.get("paper_exit_pending")


# ----------------------------------------------------------------- knobs

def test_shipped_defaults_are_dark():
    c = config.load("/nonexistent/max-age.yaml")
    assert c.exits.max_age_days == 0
    assert c.exits.bag_max_age_days == 0
    assert c.exits.max_age_per_epoch == 5
    assert c.exits.unquotable_after_h == 24


def test_knob_off_is_byte_identical(cfg, monkeypatch):
    """max_age_days 0 (shipped): a 30-day position and a 30-day bag are
    untouched, no quote is spent, and the maintenance remainder carries
    no age_* key at all (the flag-off done row keeps its exact shape)."""
    t = _trader(cfg, max_age_days=0, bag_max_age_days=0)
    t.positions[_mint(1)] = _position(_mint(1), 30)
    t.micro_bags[_mint(2)] = _bag(_mint(2), 30)
    calls = []
    _quote_stub(t, {}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    assert _mint(1) in t.positions and _mint(2) in t.micro_bags
    assert calls == []
    assert _closes(t) == []
    remainder = t.last_maintenance_remainder
    assert not any(k.startswith("age_") for k in remainder)
    assert "max-age" not in remainder.get("phases_skipped", [])


# ------------------------------------------------------------- positions

def test_position_past_cap_closes_max_age_at_quoted_price(cfg, monkeypatch):
    t = _trader(cfg)
    t.positions[_mint(1)] = _position(_mint(1), 21)
    calls = []
    _quote_stub(t, {_mint(1): "quote"}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    assert _mint(1) not in t.positions
    assert calls == [_mint(1)]
    rows = _closes(t, "max-age")
    assert len(rows) == 1
    assert rows[0]["price"] == 0.5
    assert rows[0]["price_src"] == "jupiter-exact-quote"
    assert rows[0]["pnl_usd"] == pytest.approx((0.5 - 1.0) * 10.0, abs=0.01)
    assert t.closed[-1].exit_reason == "max-age"
    assert t.last_maintenance_remainder["age_served"] == 1
    assert t.last_maintenance_remainder["age_deferred"] == 0
    assert t.last_maintenance_remainder["age_unquotable"] == 0


def test_position_under_cap_is_untouched(cfg, monkeypatch):
    """Fault: dropping the age comparison closes this 19-day position."""
    t = _trader(cfg)
    t.positions[_mint(1)] = _position(_mint(1), 19)
    calls = []
    _quote_stub(t, {}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    assert _mint(1) in t.positions
    assert calls == []
    assert _closes(t) == []
    assert t.last_maintenance_remainder["age_served"] == 0


def test_per_epoch_bound_serves_oldest_first(cfg, monkeypatch):
    """12 eligible, bound 5: exactly the 5 oldest close this epoch, 7 are
    counted deferred; the next epoch takes the next 5, then the last 2."""
    t = _trader(cfg, per_epoch=5)
    ages = {_mint(i): 21 + i for i in range(12)}        # 21..32 days
    for mint, age in ages.items():
        t.positions[mint] = _position(mint, age)
    calls = []
    _quote_stub(t, {}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)
    oldest5 = sorted(ages, key=ages.get, reverse=True)[:5]
    assert calls == oldest5
    assert len(t.positions) == 7
    assert t.last_maintenance_remainder["age_served"] == 5
    assert t.last_maintenance_remainder["age_deferred"] == 7

    calls.clear()
    _refresh(t)
    assert calls == sorted(ages, key=ages.get, reverse=True)[5:10]
    assert t.last_maintenance_remainder["age_deferred"] == 2
    calls.clear()
    _refresh(t)
    assert len(calls) == 2 and not t.positions
    assert t.last_maintenance_remainder["age_deferred"] == 0


def test_verified_no_route_books_zero(cfg, monkeypatch):
    t = _trader(cfg)
    t.positions[_mint(1)] = _position(_mint(1), 25, qty=10.0, entry=2.0)
    _quote_stub(t, {_mint(1): "no_route"}, [])
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    rows = _closes(t, "max-age")
    assert len(rows) == 1 and _mint(1) not in t.positions
    assert rows[0]["price"] == 0.0
    assert rows[0]["price_src"] == "jupiter-verified-no-route"
    assert rows[0]["pnl_usd_exact"] == pytest.approx(-20.0)
    assert _mint(1) not in t.micro_bags        # a max-age close keeps no bag


def test_unknown_outcome_is_pending_not_booked(cfg, monkeypatch):
    t = _trader(cfg)
    t.positions[_mint(1)] = _position(_mint(1), 25)
    _quote_stub(t, {_mint(1): "unknown"}, [])
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    assert _mint(1) in t.positions
    pend = _pending(t, _mint(1))
    assert pend["reason"] == "max-age" and pend["outcome"] == "unknown"
    assert pend["detail"] == "client_error"
    assert _closes(t) == []
    assert t.last_maintenance_remainder["age_served"] == 1
    assert t.last_maintenance_remainder["age_unquotable"] == 0


def test_not_retired_before_unquotable_after_h(cfg, monkeypatch):
    """Fault: writing off before the clock ran books a coin Jupiter may
    still price tomorrow. 2h into a 24h clock: still pending, no row."""
    t = _trader(cfg, unquotable_after_h=24)
    t.positions[_mint(1)] = _position(_mint(1), 25)
    _quote_stub(t, {_mint(1): "unknown"}, [])
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)
    _refresh(t)
    pend = _pending(t, _mint(1))
    pend["first_at"] = time.time() - 2 * 3600
    pend["retry_at"] = time.time() + 600

    _refresh(t)

    assert _mint(1) in t.positions
    assert _closes(t) == []
    assert t.last_maintenance_remainder["age_unquotable"] == 0
    assert t.last_maintenance_remainder["age_pending"] == 1


def test_unquotable_after_h_with_healthy_control_retires_at_minus_basis(
        cfg, monkeypatch):
    """The immortal class: pending on client_error for longer than the
    knob while SOL->USDC quotes fine. Retire: qty written off, close row
    reason max-age-unquotable, price_src unquotable, pnl = -basis, an
    audit row naming the last error and the attempt count."""
    t = _trader(cfg, unquotable_after_h=24)
    t.positions[_mint(1)] = _position(_mint(1), 25, qty=10.0, entry=3.0)
    quote_calls = []
    _quote_stub(t, {_mint(1): "unknown"}, quote_calls)
    control_calls = []
    _control_stub(monkeypatch, True, control_calls)
    _quiet_pass(t, monkeypatch)
    _refresh(t)
    pend = _pending(t, _mint(1))
    pend["first_at"] = time.time() - 25 * 3600
    pend["attempts"] = 506
    pend["retry_at"] = time.time() + 600
    quote_calls.clear()
    day0 = t.day_realized_usd

    _refresh(t)

    assert _mint(1) not in t.positions
    assert quote_calls == []                      # nothing re-quoted
    assert [c[:2] for c in control_calls] == [(SOL_MINT, USDC_MINT)]
    rows = _closes(t, "max-age-unquotable")
    assert len(rows) == 1
    assert rows[0]["price"] == 0.0
    assert rows[0]["price_src"] == "unquotable"
    assert rows[0]["pnl_usd_exact"] == pytest.approx(-30.0)
    assert rows[0]["booked_full"] is True
    assert t.day_realized_usd - day0 == pytest.approx(-30.0)
    assert t.closed[-1].exit_reason == "max-age-unquotable"
    audit = t.audit.named("max-age-unquotable")
    assert len(audit) == 1
    assert audit[0]["decision"] == "retire"
    assert audit[0]["evidence"]["attempts"] == 506
    assert audit[0]["evidence"]["last_error"] == "client_error"
    assert audit[0]["evidence"]["pending_reason"] == "max-age"
    assert t.last_maintenance_remainder["age_unquotable"] == 1


def test_unquotable_but_control_failing_is_not_retired(cfg, monkeypatch):
    """Fault: a Jupiter outage is not a dead coin. Same 25h-old pending,
    control quote fails -> the position stays, counted deferred."""
    t = _trader(cfg, unquotable_after_h=24)
    t.positions[_mint(1)] = _position(_mint(1), 25)
    _quote_stub(t, {_mint(1): "unknown"}, [])
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)
    _refresh(t)
    pend = _pending(t, _mint(1))
    pend["first_at"] = time.time() - 25 * 3600
    pend["retry_at"] = time.time() + 600
    _control_stub(monkeypatch, False)

    _refresh(t)

    assert _mint(1) in t.positions
    assert _closes(t) == []
    assert t.audit.named("max-age-unquotable") == []
    assert t.last_maintenance_remainder["age_unquotable"] == 0
    assert t.last_maintenance_remainder["age_deferred"] == 1


def test_local_failure_pending_is_never_retired(cfg, monkeypatch):
    """Only a JUPITER-side unknown (client_error / transport / 429 /
    5xx) can prove unquotable. A pending on our own fsync failure is
    our fault, not the coin's."""
    t = _trader(cfg, unquotable_after_h=24)
    t.positions[_mint(1)] = _position(_mint(1), 25)
    _quote_stub(t, {}, [])
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)
    t.positions[_mint(1)].evidence["paper_exit_pending"] = {
        "reason": "max-age", "fraction": 1.0, "trigger_price": 0.0,
        "trigger_src": "", "outcome": "unknown",
        "detail": "close-intent-fsync-failed", "attempts": 40,
        "first_at": time.time() - 40 * 3600, "last_at": time.time(),
        "retry_at": time.time() + 600, "retry_exhausted": False,
        "last_alert_at": 0.0}

    _refresh(t)

    assert _mint(1) in t.positions
    assert _closes(t) == []


def test_higher_urgency_pending_is_left_alone_until_unquotable(
        cfg, monkeypatch):
    """A stop-loss pending outranks max-age: the sweep spends no quote on
    it (its own retry path owns it) — until it has been unknown for
    longer than the knob, when it is retired like any other immortal
    (the live NEX Ai manual-100 at 612 attempts is exactly this)."""
    t = _trader(cfg, unquotable_after_h=24)
    t.positions[_mint(1)] = _position(_mint(1), 25, qty=4.0, entry=5.0)
    calls = []
    _quote_stub(t, {_mint(1): "unknown"}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)
    t.positions[_mint(1)].evidence["paper_exit_pending"] = {
        "reason": "stop-loss", "fraction": 1.0, "trigger_price": 0.1,
        "trigger_src": "", "outcome": "unknown", "detail": "client_error",
        "attempts": 9, "first_at": time.time() - 3 * 3600,
        "last_at": time.time(), "retry_at": time.time() + 600,
        "retry_exhausted": False, "last_alert_at": 0.0}

    _refresh(t)
    assert calls == [] and _mint(1) in t.positions
    assert _pending(t, _mint(1))["reason"] == "stop-loss"
    assert t.last_maintenance_remainder["age_pending"] == 1

    _pending(t, _mint(1))["first_at"] = time.time() - 30 * 3600
    _refresh(t)
    assert _mint(1) not in t.positions
    rows = _closes(t, "max-age-unquotable")
    assert len(rows) == 1 and rows[0]["pnl_usd_exact"] == pytest.approx(-20.0)
    assert t.audit.named("max-age-unquotable")[0]["evidence"][
        "pending_reason"] == "stop-loss"


def test_lower_urgency_pending_is_superseded_by_max_age(cfg, monkeypatch):
    """A half-size leader-exit pending ranks below a full max-age close:
    while it is younger than unquotable_after_h the sweep re-offers the
    whole stack and the pending becomes max-age's own (its clock restarts
    here)."""
    t = _trader(cfg)
    t.positions[_mint(1)] = _position(_mint(1), 25)
    calls = []
    _quote_stub(t, {_mint(1): "unknown"}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)
    t.positions[_mint(1)].evidence["paper_exit_pending"] = {
        "reason": "leader-exit", "fraction": 0.5, "trigger_price": 0.1,
        "trigger_src": "", "outcome": "unknown", "detail": "client_error",
        "attempts": 12, "first_at": time.time() - 3 * 3600,
        "last_at": time.time(), "retry_at": time.time() + 600,
        "retry_exhausted": False, "last_alert_at": 0.0}

    _refresh(t)

    assert calls == [_mint(1)]
    pend = _pending(t, _mint(1))
    assert pend["reason"] == "max-age" and pend["fraction"] == 1.0
    assert pend["attempts"] == 1
    assert time.time() - pend["first_at"] < 60


def test_old_lower_urgency_pending_is_retired_directly(cfg, monkeypatch):
    """The live MeToo case: a half-size leader-exit pending on
    client_error for 200h (369 attempts). The record already proves the
    mint has not been priceable for longer than the knob, so it is
    retired at once — no further quote is spent on a fresh max-age
    offer that could only produce the same answer."""
    t = _trader(cfg, unquotable_after_h=24)
    t.positions[_mint(1)] = _position(_mint(1), 25, qty=10.0, entry=1.5)
    calls = []
    _quote_stub(t, {_mint(1): "unknown"}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)
    t.positions[_mint(1)].evidence["paper_exit_pending"] = {
        "reason": "leader-exit", "fraction": 0.5, "trigger_price": 0.1,
        "trigger_src": "", "outcome": "unknown", "detail": "client_error",
        "attempts": 369, "first_at": time.time() - 200 * 3600,
        "last_at": time.time(), "retry_at": time.time() + 600,
        "retry_exhausted": False, "last_alert_at": 0.0}

    _refresh(t)

    assert calls == [] and _mint(1) not in t.positions
    rows = _closes(t, "max-age-unquotable")
    assert len(rows) == 1 and rows[0]["pnl_usd_exact"] == pytest.approx(-15.0)
    assert rows[0]["exit_quote"]["pending_reason"] == "leader-exit"
    assert rows[0]["exit_quote"]["pending_attempts"] == 369


def test_hold_is_ignored_and_audited(cfg, monkeypatch):
    """Decision: max-age IGNORES operator HOLD (the owner's rule is about
    dead seats, and 0 positions are held today). The override is written
    down: one audit row per overridden close."""
    t = _trader(cfg)
    t.positions[_mint(1)] = _position(_mint(1), 25)
    t.positions[_mint(1)].hold = True
    _quote_stub(t, {}, [])
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    assert _mint(1) not in t.positions
    assert len(_closes(t, "max-age")) == 1
    rows = t.audit.named("max-age-hold-overridden")
    assert len(rows) == 1 and rows[0]["mint"] == _mint(1)
    assert rows[0]["evidence"]["hold"] is True


def test_soft_deadline_skips_the_phase_by_name(cfg, monkeypatch):
    """Past the epoch soft deadline the sweep is next-epoch work: the
    phase is named in phases_skipped, the eligible count is reported as
    deferred, nothing is quoted."""
    t = _trader(cfg)
    for i in range(3):
        t.positions[_mint(i)] = _position(_mint(i), 25)
    calls = []
    _quote_stub(t, {}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)
    t.maintenance_soft_deadline_mono = time.monotonic() - 1.0

    _refresh(t)

    assert calls == [] and len(t.positions) == 3
    remainder = t.last_maintenance_remainder
    assert "max-age" in remainder["phases_skipped"]
    assert remainder["age_served"] == 0
    assert remainder["age_deferred"] == 3


# ------------------------------------------------------------------ bags

def test_bag_past_cap_routable_closes_at_price(cfg, monkeypatch):
    t = _trader(cfg, max_age_days=0, bag_max_age_days=20)
    t.micro_bags[_mint(1)] = _bag(_mint(1), 25, qty=1000.0, entry=0.01)
    calls = []
    _quote_stub(t, {_mint(1): "quote"}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)
    total0 = t.bag_realized_total

    _refresh(t)

    assert _mint(1) not in t.micro_bags
    assert calls == [_mint(1)]
    rows = _closes(t, "micro-bag-max-age")
    assert len(rows) == 1
    assert rows[0]["price"] == 0.5
    assert rows[0]["price_src"] == "jupiter-exact-quote"
    assert rows[0]["pnl_usd_exact"] == pytest.approx((0.5 - 0.01) * 1000.0)
    assert t.bag_realized_total - total0 == pytest.approx((0.5 - 0.01) * 1000)
    assert t.last_maintenance_remainder["age_served"] == 1


def test_bag_past_cap_no_route_books_expired_at_zero(cfg, monkeypatch):
    """The 24h dead clock is bypassed: route still marked alive and never
    verified dead, yet a verified no-route at max age books the bag at
    $0 as micro-bag-expired right now."""
    t = _trader(cfg, max_age_days=0, bag_max_age_days=20)
    t.micro_bags[_mint(1)] = _bag(_mint(1), 25, qty=1000.0, entry=0.01,
                                  route="alive")
    _quote_stub(t, {_mint(1): "no_route"}, [])
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    assert _mint(1) not in t.micro_bags
    rows = _closes(t, "micro-bag-expired")
    assert len(rows) == 1
    assert rows[0]["price"] == 0.0
    assert rows[0]["price_src"] == "jupiter-verified-no-route"
    assert rows[0]["pnl_usd_exact"] == pytest.approx(-10.0)
    assert _closes(t, "micro-bag-dead") == []


def test_bag_under_cap_is_untouched(cfg, monkeypatch):
    t = _trader(cfg, max_age_days=0, bag_max_age_days=20)
    t.micro_bags[_mint(1)] = _bag(_mint(1), 19)
    calls = []
    _quote_stub(t, {}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    assert _mint(1) in t.micro_bags and calls == []


def test_bag_unknown_pending_retires_after_unquotable_h(cfg, monkeypatch):
    t = _trader(cfg, max_age_days=0, bag_max_age_days=20,
                unquotable_after_h=24)
    t.micro_bags[_mint(1)] = _bag(_mint(1), 25, qty=1000.0, entry=0.02)
    calls = []
    _quote_stub(t, {_mint(1): "unknown"}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)
    pend = t.micro_bags[_mint(1)]["paper_exit_pending"]
    assert pend["reason"] == "micro-bag-max-age"
    pend["first_at"] = time.time() - 25 * 3600
    pend["retry_at"] = time.time() + 600
    calls.clear()

    _refresh(t)

    assert _mint(1) not in t.micro_bags and calls == []
    rows = _closes(t, "micro-bag-unquotable")
    assert len(rows) == 1
    assert rows[0]["price"] == 0.0
    assert rows[0]["price_src"] == "unquotable"
    assert rows[0]["pnl_usd_exact"] == pytest.approx(-20.0)
    assert t.last_maintenance_remainder["age_unquotable"] == 1


def test_bound_is_shared_positions_first_then_bags(cfg, monkeypatch):
    t = _trader(cfg, max_age_days=20, bag_max_age_days=20, per_epoch=3)
    for i in range(2):
        t.positions[_mint(i)] = _position(_mint(i), 22 + i)
    for i in range(2, 5):
        t.micro_bags[_mint(i)] = _bag(_mint(i), 30 + i)
    calls = []
    _quote_stub(t, {}, calls)
    _control_stub(monkeypatch, True)
    _quiet_pass(t, monkeypatch)

    _refresh(t)

    assert calls == [_mint(1), _mint(0), _mint(4)]
    assert t.last_maintenance_remainder["age_served"] == 3
    assert t.last_maintenance_remainder["age_deferred"] == 2


# ------------------------------------------------------------- http typed

def test_cannot_compute_other_amount_threshold_is_typed_no_route():
    """Measured 2026-09-03 (events stage='api', 72h): 12 mints answered
    CANNOT_COMPUTE_OTHER_AMOUNT_THRESHOLD (917 rows) and NONE of the 12
    ever returned an ok quote afterwards. It is Jupiter deciding the
    sale returns nothing, so it is a no-route answer, not blindness."""
    from memehound.http import Http, NO_ROUTE_ERROR_CODES

    class _R:
        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    assert "CANNOT_COMPUTE_OTHER_AMOUNT_THRESHOLD" in NO_ROUTE_ERROR_CODES
    ec, kind = Http._classify_client_error(
        _R({"errorCode": "CANNOT_COMPUTE_OTHER_AMOUNT_THRESHOLD"}))
    assert (ec, kind) == ("CANNOT_COMPUTE_OTHER_AMOUNT_THRESHOLD",
                          "no_route")
    ec, kind = Http._classify_client_error(_R({"errorCode": "SOMETHING_NEW"}))
    assert kind == "client_error"          # unknown codes still defer
