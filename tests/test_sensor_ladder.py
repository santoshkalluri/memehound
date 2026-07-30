"""Sensor-tier overflow ladder (2026-07-29). The paid ration
(tracker.sensor_tx_per_day 6k) meets a measured 70-110k/day demand;
overflow now rides idle free keys (tracker.sensor_ladder) instead of
dropping, each rung behind its own restart-proof day governor, with a
per-wallet fairness cap (tracker.sensor_wallet_tx_per_day) so the
top-20 bot wallets (57% of demand) can't drink the ladder. Roster/copy
tiers (priority < 50) never touch the ladder."""
import asyncio
import calendar
import json
import time

from memehound.sensorladder import LadderRung, SensorLadder
from memehound.tracker import Tracker


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def utc(h, m=0):
    g = time.gmtime()
    return calendar.timegm((g.tm_year, g.tm_mon, g.tm_mday, h, m, 0, 0, 0, 0))


class Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


class FakeRpc:
    """Counts getTransaction fetches; returns a parseable-but-empty tx
    (or None when dead) so process_sig completes without network."""
    def __init__(self, dead=False):
        self.calls = 0
        self.dead = dead

    async def transaction(self, sig):
        self.calls += 1
        if self.dead:
            return None
        return {"meta": {"err": None},
                "transaction": {"message": {"accountKeys": []}}}

    def unavailable(self, method):
        return False


LADDER2 = [
    {"name": "a", "rpc_url": "https://x.test/a", "tx_per_day": 240000},
    {"name": "b", "rpc_url": "https://x.test/b", "tx_per_day": 240000},
]


def make(cfg, per_day=1, ladder=None, wallet_cap=0, monkeypatch=None):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    cfg.tracker._d["sensor_tx_per_day"] = per_day
    cfg.tracker._d["sensor_ladder"] = ladder or []
    cfg.tracker._d["sensor_wallet_tx_per_day"] = wallet_cap
    a = Audit()
    t = Tracker(cfg, rpc=FakeRpc(), audit=a)
    for rung in t.ladder.rungs:          # tests never do network
        rung.rpc = FakeRpc()
    if monkeypatch is not None:          # fetch-success path reads SOL price
        async def price():
            return 150.0
        monkeypatch.setattr("memehound.tracker.S.sol_price", price)
    return t, a


def spend_scare(t):
    """Force the paid ration spent regardless of wall clock."""
    t._sensor_allowance = lambda now=None: 0.0


# ------------------------------------------------------------- rung governor

def test_rung_governor_is_hourly_pro_rata_and_restart_proof(cfg, tmp_path):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    r = LadderRung("x", "https://x.test/x", 2400, cfg.data_dir)
    assert r.allowance(utc(0, 0)) == 100.0
    assert r.allowance(utc(23, 0)) == 2400.0
    assert r.ready(utc(0))
    for _ in range(99):
        r.charge(utc(0))
    r._persisted = -1e9                   # force the final persist
    r.charge(utc(0))
    assert not r.ready(utc(0))            # 100 = hour-0 allowance
    assert r.ready(utc(12))               # ration re-accrued
    row = json.load(open(r.spent_path))
    assert row["calls"] == 100 and row["day"] == time.gmtime(utc(0)).tm_yday
    # "restart": fresh rung, same file — spend carries, never refunded
    r2 = LadderRung("x", "https://x.test/x", 2400, cfg.data_dir)
    assert not r2.ready(utc(0))
    r2._roll_day(utc(0))
    assert r2.count == 100


def test_rung_off_at_zero_budget(cfg):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    r = LadderRung("x", "https://x.test/x", 0, cfg.data_dir)
    assert not r.ready(utc(12))


def test_failover_order_first_ready_rung_wins(cfg):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    cfg.tracker._d["sensor_ladder"] = [
        {"name": "a", "rpc_url": "https://x.test/a", "tx_per_day": 24},
        {"name": "b", "rpc_url": "https://x.test/b", "tx_per_day": 2400},
    ]
    lad = SensorLadder(cfg)
    assert [r.name for r in lad.rungs] == ["a", "b"]
    assert lad.pick(utc(0)).name == "a"       # a: allowance 1 in hour 0
    assert lad.pick(utc(0)).name == "b"       # a spent -> next rung
    assert lad.pick(utc(0)).name == "b"


def test_dead_rung_benched_after_three_misses(cfg):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    cfg.tracker._d["sensor_ladder"] = LADDER2
    lad = SensorLadder(cfg)
    a, b = lad.rungs
    for _ in range(3):
        a.note_result(False)          # qn-style: errors the Rpc breaker
    # the bench window is REAL-clock (note_result uses time.time()); picking
    # at a fabricated noon made this assertion time-of-day dependent — before
    # 12:00 UTC the fake "now" landed past the bench expiry and rung "a"
    # leaked back in. Assert bench state at the same clock it was set with.
    assert lad.pick(time.time()).name == "b"  # never sees (-32003)
    a._down_until = 0.0               # bench expires -> probation again
    a.note_result(True)
    assert lad.pick(time.time()).name == "a"


# --------------------------------------------------------------- routing

def test_overflow_rides_ladder_not_dropped(cfg, monkeypatch):
    t, a = make(cfg, per_day=1, ladder=LADDER2, monkeypatch=monkeypatch)
    spend_scare(t)
    t.track("WATCH", "watch", priority=80)
    run(t.process_sig("WATCH", "SIG-A"))
    assert t.rpc.calls == 0                       # paid key untouched
    assert t.ladder.rungs[0].rpc.calls == 1       # rode rung "a"
    assert t.ladder.rungs[0].count == 1           # and was charged
    assert not [r for r in a.rows if r.get("reason") == "sensor-fetch-cap"]


def test_roster_never_routed_to_spares(cfg, monkeypatch):
    t, _ = make(cfg, per_day=1, ladder=LADDER2, monkeypatch=monkeypatch)
    spend_scare(t)
    t.track("ROSTER", "graded", priority=0)
    run(t.process_sig("ROSTER", "SIG-R"))
    assert t.rpc.calls == 1                       # main paid path
    assert all(r.rpc.calls == 0 and r.count == 0 for r in t.ladder.rungs)


def test_ladder_exhausted_falls_back_to_legacy_drop(cfg, monkeypatch):
    t, a = make(cfg, per_day=1, ladder=[
        {"name": "a", "rpc_url": "https://x.test/a", "tx_per_day": 1},
    ], monkeypatch=monkeypatch)
    spend_scare(t)
    t.ladder.rungs[0].rpc = FakeRpc()
    t.ladder.rungs[0]._day = time.gmtime().tm_yday
    t.ladder.rungs[0].count = 1                   # rung spent
    t.track("WATCH", "watch", priority=80)
    run(t.process_sig("WATCH", "SIG-B"))
    rows = [r for r in a.rows if r.get("reason") == "sensor-fetch-cap"]
    assert rows and rows[-1]["evidence"]["ladder"] == "spent"
    assert t.rpc.calls == 0
    assert t.ladder.rungs[0].rpc.calls == 0
    assert "SIG-B" in t.seen                      # poll sweep won't re-spend


def test_knob_off_is_legacy_drop(cfg, monkeypatch):
    t, a = make(cfg, per_day=1, ladder=[], monkeypatch=monkeypatch)
    spend_scare(t)
    t.track("WATCH", "watch", priority=80)
    run(t.process_sig("WATCH", "SIG-C"))
    rows = [r for r in a.rows if r.get("reason") == "sensor-fetch-cap"]
    assert rows and rows[-1]["evidence"]["ladder"] == "off"
    assert t.rpc.calls == 0


def test_dead_rung_result_feedback_from_process_sig(cfg, monkeypatch):
    t, _ = make(cfg, per_day=1, ladder=LADDER2, monkeypatch=monkeypatch)
    spend_scare(t)
    t.ladder.rungs[0].rpc = FakeRpc(dead=True)
    t.track("WATCH", "watch", priority=80)
    for i in range(3):                 # 3 misses (each retried once inside)
        run(t.process_sig("WATCH", f"SIG-D{i}"))
    assert time.time() < t.ladder.rungs[0]._down_until    # benched
    run(t.process_sig("WATCH", "SIG-D3"))
    assert t.ladder.rungs[1].rpc.calls == 1               # next rung serves


# ----------------------------------------------------------- wallet fairness

def test_wallet_cap_drops_glutton_before_any_budget(cfg, monkeypatch):
    t, a = make(cfg, per_day=1000, ladder=LADDER2, wallet_cap=2,
                monkeypatch=monkeypatch)
    t.track("BOT", "watch", priority=80)
    t.track("CALM", "watch", priority=80)
    run(t.process_sig("BOT", "SIG-1"))
    run(t.process_sig("BOT", "SIG-2"))
    calls = t.rpc.calls
    run(t.process_sig("BOT", "SIG-3"))            # over the personal cap
    assert t.rpc.calls == calls                   # nothing spent on it
    assert all(r.rpc.calls == 0 for r in t.ladder.rungs)
    rows = [r for r in a.rows if r.get("reason") == "sensor-wallet-cap"]
    assert rows and rows[-1]["wallet"] == "BOT"
    run(t.process_sig("CALM", "SIG-4"))           # others unaffected
    assert t.rpc.calls == calls + 1


def test_wallet_cap_ignores_copy_tier_and_off_knob(cfg, monkeypatch):
    t, _ = make(cfg, per_day=0, wallet_cap=1, monkeypatch=monkeypatch)
    t.track("ROSTER", "graded", priority=0)
    for _ in range(5):
        assert t._sensor_wallet_ok("ROSTER")
    assert t._wallet_counts == {}                 # copy tier never counted
    t2, _ = make(cfg, per_day=0, wallet_cap=0, monkeypatch=monkeypatch)
    t2.track("WATCH", "watch", priority=80)
    for _ in range(5):
        assert t2._sensor_wallet_ok("WATCH")      # 0 = off legacy
    assert t2._wallet_counts == {}


def test_wallet_cap_survives_restart(cfg, monkeypatch):
    t, _ = make(cfg, per_day=1000, wallet_cap=3, monkeypatch=monkeypatch)
    t.track("BOT", "watch", priority=80)
    for _ in range(2):
        assert t._sensor_wallet_ok("BOT", now=utc(1))
    t._wallet_persisted = -1e9                    # persist on the 3rd charge
    assert t._sensor_wallet_ok("BOT", now=utc(1))
    assert not t._sensor_wallet_ok("BOT", now=utc(1))
    row = json.load(open(t._wallet_spent_path))
    assert row["wallets"]["BOT"] == 3
    t2, _ = make(cfg, per_day=1000, wallet_cap=3, monkeypatch=monkeypatch)
    t2.track("BOT", "watch", priority=80)
    assert not t2._sensor_wallet_ok("BOT", now=utc(1))    # carried, not refunded
