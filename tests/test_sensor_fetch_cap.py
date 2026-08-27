"""Sensor-tier tx-fetch cap (2026-07-28). The claimed "blind second
getTransaction" in process_sig turned out to be a CONDITIONAL
confirmed-commitment-lag retry (fires only when the first fetch returns
None; the WS path carries only signatures, so the fetch itself is
required) — it stays. The real trim is this cap: watch-only wallets
(priority >= 50: own-ws sensors + the 500-strong watch tier) drive ~7.5k
audited getTransaction/day; copy tiers (priority < 50) are never capped.
Hourly pro-rata ration, day spend survives restarts."""
import asyncio
import calendar
import json
import time

from memehound.tracker import Tracker


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


class Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


class NoneRpc:
    """Always returns None (fetch miss) — enough to count fetch attempts."""
    def __init__(self):
        self.calls = 0

    async def transaction(self, sig):
        self.calls += 1
        return None


def utc(h, m=0):
    g = time.gmtime()
    return calendar.timegm((g.tm_year, g.tm_mon, g.tm_mday, h, m, 0, 0, 0, 0))


def make(cfg, per_day=0):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    cfg.tracker._d["sensor_tx_per_day"] = per_day
    a = Audit()
    t = Tracker(cfg, rpc=NoneRpc(), audit=a)
    return t, a


def test_allowance_is_hourly_pro_rata(cfg):
    t, _ = make(cfg, per_day=2400)               # 100/h
    assert t._sensor_allowance(utc(0, 0)) == 100.0
    assert t._sensor_allowance(utc(11, 0)) == 1200.0
    assert t._sensor_allowance(utc(23, 0)) == 2400.0


def test_copy_tier_never_capped(cfg):
    t, _ = make(cfg, per_day=1)
    t.track("ROSTER", "graded", priority=0)
    t.track("SLOW", "slow", priority=10)
    for _ in range(50):
        assert t._sensor_fetch_ok("ROSTER", now=utc(0))
        assert t._sensor_fetch_ok("SLOW", now=utc(0))
    assert t._sensor_count == 0                  # copy tiers never charged


def test_unknown_wallet_fails_open(cfg):
    t, _ = make(cfg, per_day=1)
    assert t._sensor_fetch_ok("NEVER-TRACKED", now=utc(0))
    assert t._sensor_count == 0


def test_sensor_tier_capped_at_ration(cfg):
    t, _ = make(cfg, per_day=48)                 # 2/h -> allowance 2 at 00:xx
    t.track("SENSOR", "v2:own-ws", priority=50)
    assert t._sensor_fetch_ok("SENSOR", now=utc(0))
    assert t._sensor_fetch_ok("SENSOR", now=utc(0))
    assert not t._sensor_fetch_ok("SENSOR", now=utc(0))   # 3rd this hour: no
    assert t._sensor_fetch_ok("SENSOR", now=utc(12))      # ration re-accrued


def test_zero_config_is_uncapped_legacy(cfg):
    t, _ = make(cfg, per_day=0)
    t.track("WATCH", "watch", priority=80)
    for _ in range(100):
        assert t._sensor_fetch_ok("WATCH", now=utc(0))
    assert t._sensor_count == 0


def test_capped_sig_dropped_with_audit_row_and_no_fetch(cfg):
    t, a = make(cfg, per_day=24)
    t._sensor_allowance = lambda now=None: 1.0   # process_sig reads NOW —
    t.track("WATCH", "watch", priority=80)       # pin the ration for the test
    run(t.process_sig("WATCH", "SIG-A"))         # charged (fetch attempted)
    fetches = t.rpc.calls
    run(t.process_sig("WATCH", "SIG-B"))         # over ration: dropped
    assert t.rpc.calls == fetches                # no getTransaction spent
    rows = [r for r in a.rows if r.get("reason") == "sensor-fetch-cap"]
    assert rows and rows[-1]["wallet"] == "WATCH"
    assert ("WATCH", "SIG-B") in t.seen          # poll sweep won't re-spend it


def test_day_spend_survives_restart(cfg, tmp_path):
    t, _ = make(cfg, per_day=240)                # allowance 10 in hour 0
    t.track("SENSOR", "v2:own-ws", priority=50)
    t._sensor_persisted = -1e9                   # persist on first charge
    for _ in range(5):
        assert t._sensor_fetch_ok("SENSOR", now=utc(0))
    row = json.load(open(t._sensor_spent_path))
    assert row["day"] == time.gmtime().tm_yday and row["calls"] >= 1
    # force a final persist of the full count
    t._sensor_persisted = -1e9
    assert t._sensor_fetch_ok("SENSOR", now=utc(0))
    row = json.load(open(t._sensor_spent_path))
    assert row["calls"] == 6
    # "restart": fresh tracker, same data dir — count carries, not refunded
    t2, _ = make(cfg, per_day=240)
    t2.track("SENSOR", "v2:own-ws", priority=50)
    for _ in range(4):
        assert t2._sensor_fetch_ok("SENSOR", now=utc(0))
    assert not t2._sensor_fetch_ok("SENSOR", now=utc(0))  # 6+4=10 = allowance
