"""Wallet EVENT-AGE gate (category 1C "late events", 2026-09-01).

A tracked-wallet BUY/SELL carries chain time (ev.ts = blockTime, set in
rpc.parse_swaps) but nothing between the tracker and the trader enforced a
maximum age: the Aug-24 audit booked a 7-day-old isolated BUY as a live
paper copy through the real gates. Poll sweeps (~18 min full sweep) and
gap replays are exactly where old events arrive.

Knob: tracker.max_event_age_s (default 0 = off, byte-identical legacy).
When set, the tracker marks an event older than the knob `stale=True` and
still emits it; the trader does holdings bookkeeping only and refuses to
act (no quorum, convergence, pile-in, leader-exit, solo copy, open()).
ts 0/None = unknown = NOT stale (never guessed).
"""
import asyncio
import time

import pytest

from memehound.models import WalletEvent
from memehound.tracker import Tracker
from memehound.trader import Trader
from tests.test_trader import make_tok


DAY = 86_400.0


def run(coro):
    loop = asyncio.get_event_loop_policy().new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append((stage, action, fields))

    def find(self, stage, action, reason=None):
        return [r for r in self.rows
                if r[0] == stage and r[1] == action
                and (reason is None or r[2].get("reason") == reason)]


def ev_(wallet="W1", side="BUY", mint="AGED", ts=None, **over):
    fields = dict(wallet=wallet, side=side, mint=mint, token_amount=160.0,
                  sol_amount=2.0, sig=f"sig-{wallet}-{side}",
                  ts=time.time() if ts is None else ts, symbol="T")
    fields.update(over)
    return WalletEvent(**fields)


def make_trader(cfg, mint="AGED"):
    async def resolve(_mint):
        return make_tok(mint)
    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    t.audit = Audit()
    return t


# ----------------------------------------------------------------- tracker

class StubRpc:
    """getTransaction returns a marker dict; parse_swaps is patched."""
    async def transaction(self, sig):
        return {"sig": sig}


def make_tracker(cfg, monkeypatch, max_age, swaps):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    cfg.tracker._d["max_event_age_s"] = max_age

    async def solp():
        return 80.0
    monkeypatch.setattr("memehound.tracker.S.sol_price", solp)
    monkeypatch.setattr("memehound.tracker.parse_swaps",
                        lambda tx, wallet, solp: [dict(s) for s in swaps])
    a = Audit()
    tr = Tracker(cfg, rpc=StubRpc(), audit=a)
    tr.track("W1", "manual", priority=0)
    got = []
    tr.listeners.append(got.append)
    return tr, a, got


def swap(side="BUY", ts=None, mint="AGED"):
    return {"side": side, "mint": mint, "token_amount": 160.0,
            "sol_amount": 2.0, "ts": time.time() if ts is None else ts}


def test_tracker_fresh_event_is_not_stale_with_knob_set(cfg, monkeypatch):
    tr, a, got = make_tracker(cfg, monkeypatch, 180, [swap(ts=time.time() - 5)])
    evs = run(tr.process_sig("W1", "s1"))
    assert len(evs) == 1 and got == evs
    assert evs[0].stale is False
    assert not a.find("ingest", "stale-event")


def test_tracker_old_event_is_marked_stale_and_still_emitted(cfg, monkeypatch):
    tr, a, got = make_tracker(cfg, monkeypatch, 180, [swap(ts=time.time() - 7 * DAY)])
    evs = run(tr.process_sig("W1", "s1", origin="poll"))
    assert len(evs) == 1 and got == evs          # still emitted: bookkeeping
    assert evs[0].stale is True
    rows = a.find("ingest", "stale-event")
    assert len(rows) == 1
    f = rows[0][2]
    assert f["wallet"] == "W1" and f["mint"] == "AGED" and f["side"] == "BUY"
    assert f["evidence"]["sig"] == "s1"
    assert f["evidence"]["source"] == "poll"
    assert f["evidence"]["age_s"] > 6.9 * DAY
    assert f["evidence"]["max_age_s"] == 180


def test_tracker_boundary_just_inside_knob_is_fresh(cfg, monkeypatch):
    # age 170s with knob 180: NOT stale (catches a flipped comparison)
    tr, a, got = make_tracker(cfg, monkeypatch, 180, [swap(ts=time.time() - 170)])
    evs = run(tr.process_sig("W1", "s1"))
    assert evs[0].stale is False
    assert not a.find("ingest", "stale-event")


def test_tracker_unknown_ts_is_not_stale(cfg, monkeypatch):
    tr, a, got = make_tracker(cfg, monkeypatch, 180, [swap(ts=0.0)])
    evs = run(tr.process_sig("W1", "s1"))
    assert evs[0].stale is False
    assert not a.find("ingest", "stale-event")


def test_tracker_knob_zero_never_marks_stale(cfg, monkeypatch):
    # dark default: a 10-day-old event flows exactly as today
    tr, a, got = make_tracker(cfg, monkeypatch, 0, [swap(ts=time.time() - 10 * DAY)])
    evs = run(tr.process_sig("W1", "s1"))
    assert evs[0].stale is False
    assert not a.find("ingest", "stale-event")


def test_tracker_default_knob_is_zero(cfg):
    assert cfg.tracker.max_event_age_s == 0
    tr = Tracker(cfg, rpc=StubRpc(), audit=Audit())
    assert tr.max_event_age_s == 0


def test_tracker_stale_audit_is_bounded_per_wallet(cfg, monkeypatch):
    # 34 events/wallet/minute was the measured 24h burst peak: one ingest
    # row per wallet per 60s, every event still marked
    tr, a, got = make_tracker(cfg, monkeypatch, 180, [swap(ts=time.time() - 7 * DAY)])
    evs = []
    for i in range(5):
        evs += run(tr.process_sig("W1", f"s{i}"))
    assert len(evs) == 5 and all(e.stale for e in evs)
    assert len(a.find("ingest", "stale-event")) == 1


def test_tracker_stale_audit_source_labels(cfg, monkeypatch):
    tr, a, got = make_tracker(cfg, monkeypatch, 180, [swap(ts=time.time() - 7 * DAY)])
    run(tr.process_sig("W1", "s1", origin="gap-replay"))
    assert a.find("ingest", "stale-event")[0][2]["evidence"]["source"] == "gap-replay"
    tr._stale_audit_at.clear()
    run(tr.process_sig("W1", "s2"))
    assert a.find("ingest", "stale-event")[1][2]["evidence"]["source"] == "unknown"


# ------------------------------------------------------------------ trader

def test_trader_fresh_buy_opens_as_before(cfg):
    t = make_trader(cfg)
    run(t.on_wallet_event(ev_(), 80.0, copy_allowed=True))
    assert "AGED" in t.positions
    assert not t.audit.find("copy", "skip", "stale-event")


def test_trader_stale_buy_bookkeeps_but_never_opens(cfg):
    t = make_trader(cfg)
    ev = ev_(ts=time.time() - 7 * DAY, stale=True)
    run(t.on_wallet_event(ev, 80.0, copy_allowed=True))
    assert "AGED" not in t.positions
    assert "W1" not in t.recent_buys.get("AGED", {})
    assert ("AGED", "W1") not in t._leader_buy_tokens
    # holdings stay truthful: the wallet DID buy, whenever it was
    assert t._hold_flow["AGED"]["W1"][1] == 160.0
    rows = t.audit.find("copy", "skip", "stale-event")
    assert len(rows) == 1
    f = rows[0][2]
    assert f["wallet"] == "W1" and f["mint"] == "AGED" and f["side"] == "BUY"
    assert f["evidence"]["age_s"] > 6.9 * DAY
    assert f["evidence"]["sig"] == "sig-W1-BUY"


def test_trader_stale_buy_cannot_complete_a_convergence_pair(cfg):
    t = make_trader(cfg)
    run(t.on_wallet_event(ev_(wallet="W1", ts=time.time() - 7 * DAY, stale=True),
                          80.0, copy_allowed=True))
    run(t.on_wallet_event(ev_(wallet="W2"), 80.0, copy_allowed=True))
    assert set(t.recent_buys.get("AGED", {})) == {"W2"}
    pos = t.positions.get("AGED")
    assert pos is not None and pos.reason != "convergence"


def test_trader_stale_sell_does_not_fire_leader_sold(cfg):
    cfg._d["exits"]["follow_leader_sell"] = "hard"
    t = make_trader(cfg)
    assert run(t.open(make_tok("AGED"), 0.1, "copy:W1", "W1", 80.0))
    ev = ev_(side="SELL", ts=time.time() - 7 * DAY, stale=True)
    run(t.on_wallet_event(ev, 80.0, copy_allowed=True))
    assert "AGED" in t.positions
    assert not any(p.reason == "leader-sold" for p in t.closed)
    assert t.audit.find("copy", "skip", "stale-event")


def test_trader_stale_sell_does_not_fire_leader_exit(cfg):
    cfg._d["exits"]["leader_keep"] = True
    t = make_trader(cfg)
    t.hands_lookup = lambda w: "diamond"
    t._leader_buy_tokens[("AGED", "W1")] = (1000.0, time.time())
    assert run(t.open(make_tok("AGED"), 0.1, "copy:W1", "W1", 80.0))
    pos = t.positions["AGED"]
    pos.opened = time.time() - 600
    # a post-entry sell that arrived late (WS miss, poll net): the flow is
    # recorded so leader-keep is never blind, but NO close fires here
    ev = ev_(side="SELL", token_amount=900.0, ts=time.time() - 300, stale=True)
    run(t.on_wallet_event(ev, 80.0, copy_allowed=True))
    assert "AGED" in t.positions
    assert not t.closed
    assert pos.ldr_sold == 900.0
    assert t._leader_exited(pos)          # the clock is released on the next ladder pass


def test_trader_stale_pre_entry_flow_is_not_leader_flow(cfg):
    cfg._d["exits"]["leader_keep"] = True
    t = make_trader(cfg)
    t.hands_lookup = lambda w: "diamond"
    t._leader_buy_tokens[("AGED", "W1")] = (1000.0, time.time())
    assert run(t.open(make_tok("AGED"), 0.1, "copy:W1", "W1", 80.0))
    pos = t.positions["AGED"]
    # a 7-day-old sell predates our entry: it is not "since our entry"
    ev = ev_(side="SELL", token_amount=900.0, ts=time.time() - 7 * DAY, stale=True)
    run(t.on_wallet_event(ev, 80.0, copy_allowed=True))
    assert pos.ldr_sold == 0.0 and not t._leader_exited(pos)
    assert "AGED" in t.positions and not t.closed
    # holdings map still moved (net tokens are net tokens)
    assert t._hold_flow["AGED"]["W1"][1] == -900.0


def test_trader_unknown_ts_is_not_stale_and_opens(cfg):
    t = make_trader(cfg)
    run(t.on_wallet_event(ev_(ts=0.0), 80.0, copy_allowed=True))
    assert "AGED" in t.positions
    t2 = make_trader(cfg)
    t2.positions.clear()
    ev = ev_(mint="AGED2", ts=None)
    run(t2.on_wallet_event(ev, 80.0, copy_allowed=True))


def test_trader_knob_zero_old_event_still_opens(cfg):
    # fault injection on the default: knob 0, event 10 days old, never
    # marked by the tracker -> today's path opens exactly as before
    assert cfg.tracker.max_event_age_s == 0
    t = make_trader(cfg)
    ev = ev_(ts=time.time() - 10 * DAY)
    assert ev.stale is False
    run(t.on_wallet_event(ev, 80.0, copy_allowed=True))
    assert "AGED" in t.positions
    assert not t.audit.find("copy", "skip", "stale-event")


# -------------------------------------------------- tracker -> trader wiring

def test_end_to_end_old_poll_event_is_refused(cfg, monkeypatch):
    t = make_trader(cfg)
    tr, a, got = make_tracker(cfg, monkeypatch, 180, [swap(ts=time.time() - 7 * DAY)])
    tr.listeners.append(lambda ev: t.on_wallet_event(ev, 80.0, copy_allowed=True))
    run(tr.process_sig("W1", "s1", origin="poll"))
    assert "AGED" not in t.positions
    assert a.find("ingest", "stale-event")
    assert t.audit.find("copy", "skip", "stale-event")


def test_end_to_end_knob_zero_old_poll_event_opens(cfg, monkeypatch):
    t = make_trader(cfg)
    tr, a, got = make_tracker(cfg, monkeypatch, 0, [swap(ts=time.time() - 10 * DAY)])
    tr.listeners.append(lambda ev: t.on_wallet_event(ev, 80.0, copy_allowed=True))
    run(tr.process_sig("W1", "s1", origin="poll"))
    assert "AGED" in t.positions
    assert not a.find("ingest", "stale-event")
