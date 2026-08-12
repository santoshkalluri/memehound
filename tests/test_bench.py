"""B1 THE BENCH (plan-grader-overhaul-2026-08-11 item 1): rejects + tier
demotions get scheduled re-tests instead of vanishing.

Cadence 3-4 days jittered per wallet, 10 straight fails -> monthly, any
pass fully re-enters; landings pass->adoption path, near->watch pool,
fail->stays; the sweep's daily ration is a restart-surviving governor and
spends only reval-pool spare keys."""
import asyncio
import json
import time

import pytest

from memehound import bench, revalpool
from memehound import scout
from memehound.models import WalletEvent, WalletGrade
from memehound.scout import Store, bench_sweep

NOW = 1_800_000_000.0
DAY = 86400.0


def _bench(tmp_path) -> bench.Bench:
    return bench.Bench(str(tmp_path / "data"))


# ------------------------------------------------------------- cadence


def test_cadence_is_jittered_per_wallet_inside_the_band():
    seen = {bench.cadence_days(f"W{i}ALLET{i * 7}") for i in range(50)}
    assert all(3.0 <= d < 4.0 for d in seen)
    assert len(seen) > 40           # spread, not clumped on one value


def test_cadence_is_deterministic():
    assert bench.cadence_days("WALLETA") == bench.cadence_days("WALLETA")


def test_add_arms_the_wallets_own_clock(tmp_path):
    b = _bench(tmp_path)
    b.add("WALLETA", "grade", now=NOW)
    row = b.wallets["WALLETA"]
    assert row["next_due"] == NOW + bench.cadence_days("WALLETA") * DAY
    assert row["fails_in_a_row"] == 0 and row["cadence"] == "normal"
    assert not b.due(now=NOW)                       # not due yet
    assert b.due(now=NOW + 5 * DAY) == ["WALLETA"]  # due after the band


def test_add_is_idempotent_and_keeps_the_strike_clock(tmp_path):
    b = _bench(tmp_path)
    b.add("WALLETA", "grade", now=NOW)
    for _ in range(3):
        b.fail("WALLETA", now=NOW)
    b.add("WALLETA", "sensors", now=NOW + DAY)      # demoted again later
    assert b.wallets["WALLETA"]["fails_in_a_row"] == 3   # not reset
    assert b.wallets["WALLETA"]["since"] == NOW


# ------------------------------------------ 10 strikes -> monthly, pass resets


def test_ten_straight_fails_drop_to_monthly_never_delete(tmp_path):
    b = _bench(tmp_path)
    b.add("WALLETA", "grade", now=NOW)
    for i in range(9):
        b.fail("WALLETA", now=NOW + i)
        assert b.wallets["WALLETA"]["cadence"] == "normal"
    b.fail("WALLETA", now=NOW + 10)
    row = b.wallets["WALLETA"]
    assert row["cadence"] == "monthly"
    assert row["next_due"] == NOW + 10 + 30 * DAY
    assert "WALLETA" in b.wallets                   # nothing is ever deleted


def test_any_pass_fully_reenters_and_resets_strikes(tmp_path):
    b = _bench(tmp_path)
    b.add("WALLETA", "grade", now=NOW)
    for i in range(11):
        b.fail("WALLETA", now=NOW + i)              # deep in monthly exile
    assert b.promote("WALLETA", "roster", now=NOW + 20)
    assert "WALLETA" not in b.wallets               # off the bench entirely
    assert b.comebacks[-1] == {"w": "WALLETA", "t": NOW + 20,
                               "to": "roster", "vet": False}
    b.add("WALLETA", "grade", now=NOW + 30)         # a LATER demotion
    assert b.wallets["WALLETA"]["fails_in_a_row"] == 0   # fresh count


def test_promote_noops_for_wallets_not_benched(tmp_path):
    b = _bench(tmp_path)
    assert not b.promote("NEVERBENCHED", "roster", now=NOW)
    assert b.comebacks == []


# ------------------------------------------------- persistence + governor


def test_bench_file_survives_restart(tmp_path):
    b = _bench(tmp_path)
    b.add("WALLETA", "roster", now=NOW)
    b.fail("WALLETA", now=NOW)
    b.save()
    b2 = _bench(tmp_path)
    assert b2.wallets["WALLETA"]["fails_in_a_row"] == 1
    assert b2.wallets["WALLETA"]["from"] == "roster"


def test_daily_ration_survives_restart(tmp_path):
    """House rule (July burn incidents): governor, not meter — the day's
    spend is read back from disk by a fresh process."""
    b = _bench(tmp_path)
    b.spend(5, now=NOW)
    b2 = _bench(tmp_path)                           # simulated restart
    assert b2.spent_today(now=NOW) == 5
    assert b2.ration_left(400, now=NOW) == 395
    assert b2.ration_left(400, now=NOW + 2 * DAY) == 400   # new day resets


# --------------------------------------------------------- store hooks


def _grade(w, net=6.0, closed=6, wins=5):
    return WalletGrade(wallet=w, closed_trades=closed, wins=wins, net_sol=net)


def test_roster_cap_eviction_lands_on_the_bench(tmp_path, cfg):
    store = Store(cfg.data_dir)
    store._bench = _bench(tmp_path)
    store.add(_grade("KEEPME", net=50.0), max_wallets=1)
    store.add(_grade("EVICTME", net=1.0), max_wallets=1)
    assert "EVICTME" in store.wallets or "EVICTME" in store._bench.wallets
    # the weaker of the two was cap-evicted and benched as a roster demotion
    benched = [w for w in ("KEEPME", "EVICTME") if w in store._bench.wallets]
    assert benched == ["EVICTME"]
    assert store._bench.wallets["EVICTME"]["from"] == "roster"


def test_sensor_cap_eviction_lands_on_the_bench(tmp_path, cfg):
    store = Store(cfg.data_dir)
    store._bench = _bench(tmp_path)
    store.add_sensor(_grade("SENSA", net=9.0), max_sensors=1)
    store.add_sensor(_grade("SENSB", net=1.0), max_sensors=1)
    assert "SENSB" not in store.sensors
    assert store._bench.wallets["SENSB"]["from"] == "sensors"


def test_slow_prune_on_save_lands_on_the_bench(tmp_path, cfg):
    store = Store(cfg.data_dir)
    store._bench = _bench(tmp_path)
    store.slow = {"SCALPER": {"net_sol": 5.0, "median_hold_min": 0.4,
                              "bags_held": 3}}
    store._slow_cap = 8
    store._slow_gate = lambda row: (row.get("median_hold_min") or 0) >= 30
    store.save()
    assert "SCALPER" not in store.slow
    assert store._bench.wallets["SCALPER"]["from"] == "slow"


def test_adoption_is_a_comeback(tmp_path, cfg):
    store = Store(cfg.data_dir)
    store._bench = _bench(tmp_path)
    store._bench.add("WALLETA", "grade", now=NOW)
    store.add(_grade("WALLETA"), max_wallets=8)
    assert "WALLETA" not in store._bench.wallets
    assert store._bench.comebacks[-1]["to"] == "roster"


def test_record_pass_and_near_pop_the_bench_row(tmp_path, cfg):
    store = Store(cfg.data_dir)
    store._bench = _bench(tmp_path)
    store._bench.add("PASSER", "grade", now=NOW)
    store._bench.add("NEARBY", "grade", now=NOW)
    store._bench.add("LOSER", "grade", now=NOW)
    store.record(_grade("PASSER"), True, "bench")
    store.record(_grade("NEARBY"), False, "bench", near=True)
    store.record(_grade("LOSER", net=-2.0, wins=0), False, "bench")
    assert "PASSER" not in store._bench.wallets
    assert "NEARBY" not in store._bench.wallets
    assert "LOSER" in store._bench.wallets          # fails stay benched
    tos = {c["w"]: c["to"] for c in store._bench.comebacks}
    assert tos == {"PASSER": "roster", "NEARBY": "watch"}


# ------------------------------------------------------------- the sweep


def _sell(w, mint, sol_in, sol_out, ts):
    return [WalletEvent(wallet=w, side="BUY", mint=mint, token_amount=1000.0,
                        sol_amount=sol_in, sig=f"b{mint}", ts=ts),
            WalletEvent(wallet=w, side="SELL", mint=mint, token_amount=1000.0,
                        # 10-min holds: a 100% win rate on sub-2-min holds
                        # would trip the looks_farmed guard, not the bar
                        sol_amount=sol_out, sig=f"s{mint}", ts=ts + 600)]


def _events_pass(w, now):
    out = []
    for i in range(5):                       # 5 closed wins, net +2.5
        out += _sell(w, f"m{i}", 1.0, 1.5, now - 3600 * (i + 1))
    return out


def _events_near(w, now):
    out = []
    for i in range(2):                       # 2 wins, 3 losses: closed+net
        out += _sell(w, f"w{i}", 1.0, 1.6, now - 3600 * (i + 1))
    for i in range(3):                       # met, win-rate missed = near
        out += _sell(w, f"l{i}", 1.0, 0.95, now - 3600 * (i + 10))
    return out


def _events_fail(w, now):
    return _sell(w, "only", 1.0, 0.4, now - 3600)   # one closed loss


class _FakePool:
    def __init__(self, dry=False):
        self.dry = dry

    def pick(self):
        return None if self.dry else object()


@pytest.fixture()
def sweep_env(cfg, monkeypatch, tmp_path):
    cfg._d["scout"]["bench_enabled"] = True
    monkeypatch.setitem(bench._instances, cfg.data_dir,
                        bench.Bench(cfg.data_dir))
    events = {}

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        return events.get(w, [])

    monkeypatch.setattr(scout, "wallet_history", fake_history)
    monkeypatch.setattr(revalpool, "for_cfg", lambda _cfg: _FakePool())
    store = Store(cfg.data_dir)
    return cfg, store, events


def test_sweep_routes_all_three_landings(sweep_env):
    cfg, store, events = sweep_env
    b = bench.for_cfg(cfg)
    now = time.time()
    for w in ("PASSER", "NEARBY", "LOSER"):
        b.add(w, "grade", now=now - 10 * DAY)       # long overdue
    events["PASSER"] = _events_pass("PASSER", now)
    events["NEARBY"] = _events_near("NEARBY", now)
    events["LOSER"] = _events_fail("LOSER", now)
    res = asyncio.run(bench_sweep(cfg, store))
    assert res == {"checked": 3, "passed": 1, "near": 1, "failed": 1}
    # pass -> adoption path: passed=True in graded.json, off the bench
    assert store.graded["PASSER"]["passed"] is True
    assert "PASSER" not in b.wallets
    # near -> the watch-tier candidate pool (the `near` mark), off the bench
    assert store.graded["NEARBY"]["near"] is True
    assert not store.graded["NEARBY"]["passed"]
    assert "NEARBY" not in b.wallets
    # fail -> stays benched with a strike
    assert b.wallets["LOSER"]["fails_in_a_row"] == 1
    # nothing was tracked/streamed by the sweep itself
    assert "PASSER" not in store.wallets and "NEARBY" not in store.sensors


def test_sweep_ration_binds_and_survives_restart(sweep_env):
    cfg, store, events = sweep_env
    cfg._d["scout"]["bench_grades_per_day"] = 2
    b = bench.for_cfg(cfg)
    now = time.time()
    for i in range(4):
        w = f"LOSER{i}"
        b.add(w, "grade", now=now - 10 * DAY)
        events[w] = _events_fail(w, now)
    assert asyncio.run(bench_sweep(cfg, store))["checked"] == 2
    # restart: a fresh Bench instance still refuses — governor, not meter
    fresh = bench.Bench(cfg.data_dir)
    assert fresh.ration_left(2) == 0
    bench._instances[cfg.data_dir] = fresh
    assert asyncio.run(bench_sweep(cfg, store))["checked"] == 0


def test_sweep_stops_when_the_spare_pool_is_dry(sweep_env, monkeypatch):
    cfg, store, events = sweep_env
    monkeypatch.setattr(revalpool, "for_cfg", lambda _cfg: _FakePool(dry=True))
    b = bench.for_cfg(cfg)
    now = time.time()
    b.add("LOSER", "grade", now=now - 10 * DAY)
    events["LOSER"] = _events_fail("LOSER", now)
    assert asyncio.run(bench_sweep(cfg, store))["checked"] == 0
    assert b.wallets["LOSER"]["fails_in_a_row"] == 0    # unjudged, no strike


def test_sweep_inert_without_the_flag(cfg, tmp_path):
    store = Store(cfg.data_dir)
    res = asyncio.run(bench_sweep(cfg, store))
    assert res == {"checked": 0, "passed": 0, "near": 0, "failed": 0}
    assert store._bench is None


def test_bench_flag_defaults_off(cfg):
    assert cfg.scout.bench_enabled is False
    assert cfg.scout.bench_grades_per_day == 400
    assert bench.for_cfg(cfg) is None


def test_brief_stats_shape(tmp_path):
    b = _bench(tmp_path)
    b.add("VET", "roster", veteran=True, now=NOW)
    b.add("PLAIN", "grade", now=NOW)
    b.promote("PLAIN", "watch", now=NOW)
    b.add("OLD", "grade", now=NOW - 40 * DAY)
    s = b.stats(now=NOW)
    assert s["benched"] == 2 and s["veterans"] == 1
    assert s["comebacks_7d"] == 1
    assert s["due_24h"] == 1                        # OLD is long overdue
