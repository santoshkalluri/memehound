"""Tape fleet, hourly rationing, and the launch tape-subscription gate."""
import calendar
import time
from types import SimpleNamespace

import pytest

from memehound import config
from memehound.feeds import HeliusMintTape, TapeFleet


def make_tape(name: str, mb_per_day: float = 100.0, max_subs: int = 5,
              ration: str = "daily") -> HeliusMintTape:
    t = HeliusMintTape.__new__(HeliusMintTape)
    t.name = name
    t.mb_per_day = mb_per_day
    t.ration = ration
    t.events = {}
    t.last_event = 0.0
    t.shedding = False
    t._day = None
    t._day_start_bytes = 0
    t.spent_path = None
    t._carry_mb = 0.0
    t._persisted = 0.0
    t.say = lambda *_: None
    t.on_event = lambda *_: None
    t.ws = SimpleNamespace(wanted=set(), max_subs=max_subs, bytes_in=0,
                           subscribed=set(), connected=False,
                           want=lambda m, priority=100: t.ws.wanted.add(m),
                           unwant=lambda m: t.ws.wanted.discard(m))
    return t


def test_hourly_ration_accrues_across_the_utc_day():
    t = make_tape("x", mb_per_day=2400.0, ration="hourly")
    midnight = calendar.timegm(time.strptime("2026-07-08 00:00:00",
                                              "%Y-%m-%d %H:%M:%S"))
    # one-hour headstart at midnight, pro-rata after, capped at the ration
    assert t.allowed_mb(midnight) == pytest.approx(100.0)
    assert t.allowed_mb(midnight + 11 * 3600) == pytest.approx(1200.0)
    assert t.allowed_mb(midnight + 23 * 3600) == pytest.approx(2400.0)
    t.ration = "daily"
    assert t.allowed_mb(midnight) == 2400.0


def test_hourly_shedding_re_arms_as_ration_accrues():
    t = make_tape("x", mb_per_day=2400.0, ration="hourly")
    t.spent_today_mb = lambda: 150.0          # spent past the first hour's 100
    midnight = calendar.timegm(time.strptime("2026-07-08 00:00:00",
                                              "%Y-%m-%d %H:%M:%S"))
    real_time = time.time
    try:
        time.time = lambda: midnight
        t.sync(["a", "b"], critical={"a"})
        assert t.shedding and t.ws.wanted == {"a"}
        time.time = lambda: midnight + 2 * 3600   # allowed now 300 > 150
        t.sync(["a", "b"], critical={"a"})
        assert not t.shedding and t.ws.wanted == {"a", "b"}
    finally:
        time.time = real_time


def test_fleet_shards_disjoint_and_keeps_critical_on_primary():
    a = make_tape("a", max_subs=3)
    b = make_tape("b", max_subs=3)
    fleet = TapeFleet([a, b])
    wanted = ["crit1", "m1", "m2", "m3", "m4"]
    fleet.sync(wanted, critical={"crit1"})
    assert "crit1" in a.ws.wanted                  # critical rides primary
    assert a.ws.wanted | b.ws.wanted >= set(wanted)
    assert not (a.ws.wanted - {"crit1"}) & b.ws.wanted   # disjoint shards
    # sticky: resync must not migrate mints between feeds
    before = (set(a.ws.wanted), set(b.ws.wanted))
    fleet.sync(wanted, critical={"crit1"})
    assert (set(a.ws.wanted), set(b.ws.wanted)) == before


def test_fleet_routes_around_a_shedding_feed():
    a = make_tape("a", max_subs=3)
    b = make_tape("b", max_subs=3)
    a.shedding = True
    fleet = TapeFleet([a, b])
    fleet.want("m1")
    assert "m1" in b.ws.wanted and "m1" not in a.ws.wanted
    assert not fleet.shedding                     # one live feed = fleet live
    b.shedding = True
    assert fleet.shedding


def test_one_healthy_shard_cannot_hide_a_dead_one():
    """Category 1D: fleet-level any(connected) stays (pinned interface) but
    per-shard health must expose the dead shard and every assignment it is
    silently not covering."""
    a = make_tape("a", max_subs=3)
    b = make_tape("b", max_subs=3)
    a.ws.connected = True
    b.ws.connected = False
    fleet = TapeFleet([a, b])
    fleet.sync(["crit1", "m1", "m2", "m3"], critical={"crit1"})
    on_b = [m for m, row in fleet.coverage().items() if row["shard"] == "b"]
    assert on_b                                   # sharding used both feeds
    assert fleet.connected is True                # legacy interface pinned
    rows = {row["shard"]: row for row in fleet.health()}
    assert rows["b"]["connected"] is False
    assert rows["b"]["uncovered"] == len(on_b)
    assert rows["a"]["uncovered"] == 0
    assert sorted(fleet.uncovered()) == sorted(on_b)
    stats = fleet.stats()
    assert stats["shards_down"] == 1
    assert stats["uncovered"] == len(on_b)


def test_coverage_names_the_shard_carrying_each_assignment():
    a = make_tape("a", max_subs=2)
    b = make_tape("b", max_subs=2)
    a.ws.connected = True
    fleet = TapeFleet([a, b])
    fleet.want("m1")
    coverage = fleet.coverage()
    assert coverage["m1"]["shard"] in ("a", "b")
    assert isinstance(coverage["m1"]["connected"], bool)


def test_migration_off_keeps_dead_primary_layout():
    """Pinned legacy: without recovery.tape_migration the fleet never moves
    a critical mint off a disconnected primary."""
    a = make_tape("a", max_subs=3)
    b = make_tape("b", max_subs=3)
    a.ws.connected = False
    b.ws.connected = True
    fleet = TapeFleet([a, b])
    fleet.sync(["crit1", "m1"], critical={"crit1"})
    assert "crit1" in a.ws.wanted                 # stays on the dead primary
    assert fleet.coverage()["crit1"]["connected"] is False


def test_critical_assignments_migrate_off_a_dead_shard_when_room_exists():
    a = make_tape("a", max_subs=3)
    b = make_tape("b", max_subs=3)
    a.ws.connected = False
    b.ws.connected = True
    fleet = TapeFleet([a, b])
    fleet.migrate_on_disconnect = True
    fleet.sync(["crit1", "m1"], critical={"crit1"})
    assert "crit1" in b.ws.wanted and "crit1" not in a.ws.wanted
    assert fleet.coverage()["crit1"] == {"shard": "b", "connected": True}
    # no capacity anywhere alive: the critical stays visible as uncovered
    c = make_tape("c", max_subs=2)
    d = make_tape("d", max_subs=1)
    c.ws.connected = False
    d.ws.connected = True
    starved = TapeFleet([c, d])
    starved.migrate_on_disconnect = True
    starved.sync(["critA", "critB"], critical={"critA", "critB"})
    # d's one slot went to critA; critB cannot move and shows as uncovered
    assert "critA" in d.ws.wanted
    assert "critB" in c.ws.wanted
    assert "critB" in starved.uncovered()


def test_migration_is_sticky_and_rebalances_without_duplicate_delivery():
    """Once migrated, a critical mint stays on its living shard even after
    the primary reconnects (no flap-back double subscription); it moves
    again only when its CURRENT shard dies, and every sync keeps the
    assignment on exactly one shard."""
    a = make_tape("a", max_subs=3)
    b = make_tape("b", max_subs=3)
    a.ws.connected = False
    b.ws.connected = True
    fleet = TapeFleet([a, b])
    fleet.migrate_on_disconnect = True
    wanted = ["crit1", "m1"]
    fleet.sync(wanted, critical={"crit1"})
    assert "crit1" in b.ws.wanted

    a.ws.connected = True                          # primary heals
    fleet.sync(wanted, critical={"crit1"})
    assert "crit1" in b.ws.wanted                  # sticky: no flap-back
    assert "crit1" not in a.ws.wanted              # exactly one shard

    b.ws.connected = False                         # the holder dies
    fleet.sync(wanted, critical={"crit1"})
    assert "crit1" in a.ws.wanted                  # migrates again
    assert "crit1" not in b.ws.wanted


def test_fleet_aggregates_wanted_and_stats():
    a = make_tape("a")
    b = make_tape("b")
    a.ws.wanted.add("x")
    b.ws.wanted.add("y")
    fleet = TapeFleet([a, b])
    assert fleet.wanted == {"x", "y"}
    assert fleet.max_subs == 10
    assert fleet.stats()["source"] == "tape-fleet"
    assert len(fleet.stats()["feeds"]) == 2


@pytest.fixture
def lane(tmp_path):
    from memehound.launch import LaunchLane
    c = config.load("nonexistent.yaml")
    c.as_dict()["data_dir"] = str(tmp_path)
    c.launch.as_dict()["tape_sub_gate"] = True
    c.launch.as_dict()["tape_when_parked"] = True
    trader = SimpleNamespace(positions={}, executor=None,
                             shadow=SimpleNamespace(marks=[]))
    ln = LaunchLane(c, rpc=None, trader=trader, log=lambda *_: None)
    ln.tape = make_tape("gate", max_subs=50)
    return ln


def _create(mint: str, dev_buy: float) -> dict:
    return {"kind": "create", "mint": mint, "creator": "c" * 40,
            "curve": "k" * 40, "symbol": "T", "dev_buy_sol": dev_buy}


def test_tape_sub_gate_filters_dust_launches(lane):
    lane.on_event(_create("SWEET", 0.5))     # sweet-spot dev buy
    lane.on_event(_create("DUST", 0.0))      # dust dev buy
    lane.on_event(_create("WHALE", 9.0))     # dev IS the exit liquidity
    assert "SWEET" in lane.tape.ws.wanted
    assert "DUST" not in lane.tape.ws.wanted
    assert "WHALE" not in lane.tape.ws.wanted
    # late bloomer: dust launch raises real SOL -> becomes tape-worthy
    dust = lane.launches["DUST"]
    dust.sol_raised = 2.0
    assert lane._tape_worthy(dust)
    # smart wallet aboard -> worthy regardless of dev buy
    whale = lane.launches["WHALE"]
    whale.smart_buyers["w" * 40] = "proven"
    assert lane._tape_worthy(whale)


def test_tape_sub_gate_off_subscribes_everything(tmp_path):
    from memehound.launch import LaunchLane
    c = config.load("nonexistent.yaml")
    c.as_dict()["data_dir"] = str(tmp_path)
    c.launch.as_dict()["tape_when_parked"] = True   # gate stays default OFF
    trader = SimpleNamespace(positions={}, executor=None,
                             shadow=SimpleNamespace(marks=[]))
    ln = LaunchLane(c, rpc=None, trader=trader, log=lambda *_: None)
    ln.tape = make_tape("nogate", max_subs=50)
    ln.on_event(_create("DUST", 0.0))
    assert "DUST" in ln.tape.ws.wanted
