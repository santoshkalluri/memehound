"""Bag-probe phase budget + least-recently-probed rotation.

2026-09-01 measured (data/decisions.jsonl, last 6h, 83 done rows):
the epoch ran start->done p50 97.4s / p90 111.2s / max 119.1s against
the 120s axe, soft_deadline_hit on 82/83. The time is NOT the exit
sweep: start -> end of the bag-probe phase was p50 81.6s / p90 101.4s
(price-fill is ~0.4s), on 3.95 admission skips per epoch at 10s each
plus 429-failed rungs, for 3-8 probes served per epoch that returned
"unknown" almost every time (358 probes, 0 alive, 17 no-route). The
budgeted position-exit sweep was left the floored remainder and served
p50 4 of 37 positions (exit_deferred p50 33).

The fix under test mirrors the exit sweep's 2026-08-31 treatment
(commit b142b1c): a wall-clock budget `maintenance_bag_probe_budget_s`
(0 = off = today's exact probe list; intended deployed value ~15) that
stops the probe loop cleanly with the unserved rest counted
(`bag_served` / `bag_deferred` beside the exit counters), ordered
least-recently-probed through a RAM map (`_bag_probe_served`, a skip
under admission counts as served, GC'd when a bag closes). A deferred
bag is untouched: no verdict, no probe stamp, no clock — so a deferral
can only DELAY a 24h dead booking, never cause one. RED-first: the pin
fails against the unbudgeted loop.
"""
import asyncio
import math
import time

from memehound import config
from memehound.maintenance import MAINTENANCE_CONTEXT, MaintenancePhase
from memehound.trader import Trader

import memehound.trader as trader_mod


def _bag(mint: str, i: int, *, probe_t: float = 0.0,
         route: str = "alive") -> dict:
    now = time.time()
    return {
        "mint": mint, "symbol": f"B{i}", "qty": 1000.0,
        "qty_raw": 1000 * 10 ** 6, "decimals": 6, "keep_px": 1.0,
        "peak": 2.0, "last_px": 1.0, "last_px_t": now, "t": now,
        "entry_price": 1.0, "from": "test", "probe_t": probe_t,
        "route": route,
    }


def _trader_with_bags(cfg, n: int, *, interval_min=0, cap=100) -> Trader:
    """`n` bags, probe_t = 1..n so today's oldest-probe-first order is
    BAG00..BAG(n-1); every bag due each epoch (interval 0) unless a
    test says otherwise; the per-scan COUNT cap lifted out of the way
    so the wall-clock budget is the only thing that can stop the loop."""
    cfg.exits._d["bag_probe_interval_min"] = interval_min
    cfg.exits._d["bag_probe_max_per_scan"] = cap
    trader = Trader(cfg, cfg.data_dir)
    for i in range(n):
        mint = f"BAG{i:02d}"
        trader.micro_bags[mint] = _bag(mint, i, probe_t=float(i + 1))
    return trader


class _FakeTime:
    """time-module proxy for trader.py: real everything, scripted
    monotonic — so 40 "slow" probes cost zero real seconds and the
    served-per-epoch arithmetic is deterministic, not jitter-bound."""

    def __init__(self, start: float = 1000.0):
        self.now_mono = start

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self) -> float:
        return self.now_mono

    def advance(self, dt: float) -> None:
        self.now_mono += dt


def _refresh(trader, *, in_context: bool = False):
    async def scenario():
        token = MAINTENANCE_CONTEXT.set(True) if in_context else None
        try:
            await trader.refresh({}, {}, 100.0)
        finally:
            if token is not None:
                MAINTENANCE_CONTEXT.reset(token)

    asyncio.run(scenario())


def _no_bag_sales(trader, monkeypatch) -> list:
    """Record every bag close the mark sweep would order, sell nothing."""
    closes: list[tuple[str, float, str]] = []

    async def record(mint, px, why, _sol_price):
        closes.append((mint, px, why))
        return False

    monkeypatch.setattr(trader, "_close_micro_bag", record)
    return closes


def _rigged_trader(cfg, monkeypatch, *, n: int, budget: dict,
                   pass_cost: float = 0.25):
    """Deterministic probe bench: fake clock, each probe advances it by
    `pass_cost` fake seconds (0.25 is exact in binary), budget read from
    the mutable `budget` dict. The verdict commit is a no-op so probe_t
    never moves: the rotation under test must hold on the RAM map
    alone, exactly as it must live when a probe raises before its
    commit."""
    trader = _trader_with_bags(cfg, n)
    clock = _FakeTime()
    calls: list[str] = []

    async def fake_probe(bag, _sol_price):
        calls.append(bag["mint"])
        clock.advance(pass_cost)
        return "alive", 2.0

    monkeypatch.setattr(trader_mod, "time", clock)
    monkeypatch.setattr(trader, "_bag_route_price", fake_probe)
    monkeypatch.setattr(trader, "_commit_bag_route_verdict",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(trader, "_bag_probe_budget",
                        lambda: budget["s"], raising=False)
    _no_bag_sales(trader, monkeypatch)
    return trader, calls


# ---------------------------------------------------------------------------
# The budget holds
# ---------------------------------------------------------------------------

def test_pin_slow_probe_phase_is_budget_stopped_not_epoch_eating(
        cfg, monkeypatch):
    """RED pin, live shape scaled: 40 due bags x 0.05s probes against a
    0.2s budget. The unbudgeted loop grinds all 40 (~2s: the live 80s
    probe phase in miniature) and reports no counters; the budgeted
    loop returns within budget+slack with the unserved rest counted."""
    trader = _trader_with_bags(cfg, 40)
    _no_bag_sales(trader, monkeypatch)

    async def slow_probe(*_a, **_k):
        await asyncio.sleep(0.05)
        return "unknown", 0.0

    monkeypatch.setattr(trader, "_bag_route_price", slow_probe)
    monkeypatch.setattr(trader, "_commit_bag_route_verdict",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(trader, "_bag_probe_budget", lambda: 0.2,
                        raising=False)

    started = time.monotonic()
    _refresh(trader)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0                       # budget + generous slack
    remainder = trader.last_maintenance_remainder
    assert remainder["bag_served"] >= 1
    assert remainder["bag_deferred"] >= 30
    assert remainder["bag_served"] + remainder["bag_deferred"] == 40


def test_budget_stop_serves_head_defers_tail_and_epoch_still_finishes(
        cfg, monkeypatch):
    """1.0s budget, 0.25s probes: exactly 4 served (today's oldest-
    probe-first order on a cold map), 36 deferred, the honest probe_due
    remainder and the existing keys intact, the exit counters still
    beside the new ones — the budget stop is a clean break, not an
    abort of the epoch."""
    trader, calls = _rigged_trader(cfg, monkeypatch, n=40,
                                   budget={"s": 1.0})

    _refresh(trader)

    assert calls == ["BAG00", "BAG01", "BAG02", "BAG03"]
    remainder = trader.last_maintenance_remainder
    assert remainder["bag_served"] == 4
    assert remainder["bag_deferred"] == 36
    assert remainder["probe_due"] == 36
    for key in ("probe_due", "decimals_missing", "admission_skips",
                "exit_served", "exit_deferred"):
        assert key in remainder                # existing keys intact
    assert set(trader._bag_probe_served) == set(calls)


def test_budget_composes_with_the_epoch_soft_deadline(cfg, monkeypatch):
    """A soft deadline already past defers every due bag with zero
    network, and the counters say so: nothing served, all deferred."""
    trader, calls = _rigged_trader(cfg, monkeypatch, n=6,
                                   budget={"s": 100.0})
    trader.maintenance_deadline_s = time.time() - 1.0

    _refresh(trader)

    assert calls == []
    remainder = trader.last_maintenance_remainder
    assert remainder["bag_served"] == 0
    assert remainder["bag_deferred"] == 6
    assert remainder["probe_due"] == 6


# ---------------------------------------------------------------------------
# Rotation: every bag is reached, nobody gets seconds first
# ---------------------------------------------------------------------------

def test_rotation_serves_every_bag_before_any_second_helping(
        cfg, monkeypatch):
    """The starvation core: under the same slow conditions every epoch
    (and probe_t frozen, so only the RAM map can rotate), all 40 bags
    are probed exactly once across the first 10 epochs (4 per epoch),
    every bag's first probe lands within ceil(40/4)+1 epochs, and epoch
    11 re-probes the least-recently-probed head."""
    trader, calls = _rigged_trader(cfg, monkeypatch, n=40,
                                   budget={"s": 1.0})
    epochs: list[list[str]] = []
    for _ in range(11):
        calls.clear()
        _refresh(trader)
        epochs.append(list(calls))

    coverage = [m for epoch in epochs[:10] for m in epoch]
    assert len(coverage) == 40                     # 4 x 10, no repeats
    assert set(coverage) == set(trader.micro_bags)  # every bag probed
    first_probe = {m: i + 1 for i in range(9, -1, -1)
                   for m in epochs[i]}
    bound = math.ceil(40 / len(epochs[0])) + 1
    assert max(first_probe.values()) <= bound
    assert epochs[1][0] not in epochs[0]       # deferred rise to front
    assert epochs[10] == epochs[0]             # oldest-probed next


def test_closed_bags_leave_the_served_map(cfg, monkeypatch):
    """A bag that closes between epochs (served OR deferred) vanishes
    from the RAM map on the next probe pass — the map is GC'd with the
    book, never a leak across a multi-day run."""
    budget = {"s": 1.0}
    trader, calls = _rigged_trader(cfg, monkeypatch, n=8, budget=budget)

    _refresh(trader)
    assert calls == ["BAG00", "BAG01", "BAG02", "BAG03"]
    trader._bag_probe_served["BAG06"] = 0.5     # a stale entry for a
    del trader.micro_bags["BAG01"]              # served bag that closes
    del trader.micro_bags["BAG06"]              # and a deferred one
    budget["s"] = 10.0
    calls.clear()
    _refresh(trader)

    assert calls == ["BAG04", "BAG05", "BAG07", "BAG00", "BAG02", "BAG03"]
    assert "BAG01" not in trader._bag_probe_served
    assert "BAG06" not in trader._bag_probe_served
    assert set(trader._bag_probe_served) == set(trader.micro_bags)


def test_admission_skip_counts_as_served_and_rotates(cfg, monkeypatch):
    """A probe that times out at maintenance admission is a deliberate
    defer: it still stamps the served map, so the chronically slow bag
    rotates behind never-probed and older members instead of pinning
    the front spot and re-eating the budget every epoch. Real
    `_bag_route_price` -> `_probe_exit_route` -> `_admit` path."""
    cfg._d["maintenance_admission_timeout_s"] = 0.1
    cfg._d["maintenance_bag_probe_budget_s"] = 100.0
    trader = _trader_with_bags(cfg, 4)
    trader.maintenance_phase = MaintenancePhase()
    _no_bag_sales(trader, monkeypatch)
    calls: list[str] = []

    async def jup_quote(mint, *_a, **_k):
        calls.append(mint)
        if mint == "BAG00":
            await asyncio.Event().wait()       # the chronically slow mint
        return {"outAmount": 10 ** 9}

    monkeypatch.setattr(trader_mod.S, "jup_quote", jup_quote)

    _refresh(trader, in_context=True)
    assert calls == ["BAG00", "BAG01", "BAG02", "BAG03"]
    served_1 = dict(trader._bag_probe_served)
    assert set(served_1) == set(calls)         # the skip was recorded
    assert served_1["BAG00"] < served_1["BAG01"]
    assert trader.maintenance_phase.skips.get("bag-probes") == 1
    assert trader.micro_bags["BAG00"]["route"] == "unknown"  # no verdict
    assert trader.last_maintenance_remainder["bag_served"] == 4
    assert trader.last_maintenance_remainder["bag_deferred"] == 0

    trader.micro_bags["BAG04"] = _bag("BAG04", 4)
    calls.clear()
    _refresh(trader, in_context=True)
    assert calls == ["BAG04", "BAG00", "BAG01", "BAG02", "BAG03"]
    assert trader._bag_probe_served["BAG00"] > served_1["BAG00"]


# ---------------------------------------------------------------------------
# A deferral is untouched state: it can never book a bag dead
# ---------------------------------------------------------------------------

def test_deferred_dead_bag_is_never_booked_dead_by_the_skip(
        cfg, monkeypatch):
    """The 24h dead booking needs a VERIFIED no-route older than 24h AND
    a probe fresher than BAG_VERDICT_TTL_S. A dead bag whose verdict has
    gone stale (3h) and which the budget defers this epoch must come
    out of the epoch byte-identical — no probe stamp, no clock, no
    route change — and the mark sweep must leave it alone: the skip is
    OUR blindness, and blindness never books a total loss."""
    trader, calls = _rigged_trader(cfg, monkeypatch, n=1, budget={"s": 1.0},
                                   pass_cost=1.0)
    closes = _no_bag_sales(trader, monkeypatch)
    now = time.time()
    dead = _bag("DEADBAG", 9, probe_t=now - 3 * 3600, route="dead")
    dead["no_route_since"] = now - 25 * 3600
    dead["last_px"], dead["last_px_t"] = 0.0, now - 25 * 3600
    trader.micro_bags["DEADBAG"] = dead
    before = dict(dead)

    _refresh(trader)

    assert calls == ["BAG00"]                  # the budget deferred DEADBAG
    remainder = trader.last_maintenance_remainder
    assert remainder["bag_served"] == 1
    assert remainder["bag_deferred"] == 1
    assert closes == []                        # not booked dead
    assert trader.micro_bags["DEADBAG"] == before   # untouched state
    assert "DEADBAG" not in trader._bag_probe_served


def test_deferred_alive_bag_keeps_its_last_price(cfg, monkeypatch):
    """A bag not probed this epoch keeps last_px / peak / route exactly:
    the existing stale-bag handling (no price = no trail, no clock)
    applies, and the trail is judged again the next time it is priced."""
    trader, calls = _rigged_trader(cfg, monkeypatch, n=3, budget={"s": 1.0},
                                   pass_cost=1.0)
    before = {m: dict(b) for m, b in trader.micro_bags.items()}

    _refresh(trader)

    assert calls == ["BAG00"]
    for mint in ("BAG01", "BAG02"):
        assert trader.micro_bags[mint] == before[mint]


# ---------------------------------------------------------------------------
# Knob: 0 = off = today's exact probe list; parsing; shipped default
# ---------------------------------------------------------------------------

def _warm_reversed_map(trader) -> None:
    """A RAM map that would reverse the order if it were consulted."""
    for i, mint in enumerate(sorted(trader.micro_bags, reverse=True)):
        trader._bag_probe_served[mint] = float(i + 1)


def test_knob_off_probe_list_is_byte_identical_to_today(cfg, monkeypatch):
    """Knob 0 (the shipped default): the RAM map is NOT consulted — the
    list is today's oldest-probe-first cut at the per-scan count cap;
    no wall-clock stop; no bag_served / bag_deferred keys in the
    remainder and no budget keys in the audit row (the flag-off done
    row keeps its exact shape). Knob on: the same warm map reorders."""
    trader = _trader_with_bags(cfg, 8, interval_min=10, cap=5)
    _no_bag_sales(trader, monkeypatch)
    calls: list[str] = []
    audit_rows: list[dict] = []

    async def fake_probe(bag, _sol_price):
        calls.append(bag["mint"])
        return "alive", 2.0

    class Audit:
        def write(self, *_a, **kw):
            audit_rows.append(dict(kw))

    monkeypatch.setattr(trader, "_bag_route_price", fake_probe)
    monkeypatch.setattr(trader, "_commit_bag_route_verdict",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(trader, "audit", Audit())
    _warm_reversed_map(trader)
    assert trader._bag_probe_budget() == 0.0   # default knob

    _refresh(trader)

    assert calls == ["BAG00", "BAG01", "BAG02", "BAG03", "BAG04"]
    remainder = trader.last_maintenance_remainder
    assert "bag_served" not in remainder
    assert "bag_deferred" not in remainder
    assert remainder["probe_due"] == 3
    probe_rows = [r for r in audit_rows
                  if r.get("reason") == "feeds-missed-bags"]
    assert len(probe_rows) == 1
    assert set(probe_rows[0]["evidence"]) == {
        "bags", "due", "probed", "alive", "no_route", "budget",
        "soft_deferred", "remaining"}

    cfg._d["maintenance_bag_probe_budget_s"] = 15.0
    _warm_reversed_map(trader)
    calls.clear()
    _refresh(trader)
    assert calls == ["BAG07", "BAG06", "BAG05", "BAG04", "BAG03"]
    remainder = trader.last_maintenance_remainder
    assert remainder["bag_served"] == 5
    assert remainder["bag_deferred"] == 0
    assert "budget_s" in probe_rows[-1]["evidence"] or (
        "budget_s" in audit_rows[-1]["evidence"])


def test_knob_parsing_garbage_means_off_and_sane_passes_through(cfg):
    trader = Trader(cfg, cfg.data_dir)
    for value, expected in ((0, 0.0), (-5, 0.0), (float("nan"), 0.0),
                            (float("inf"), 0.0), ("garbage", 0.0),
                            (None, 0.0), (15, 15.0), (7.5, 7.5)):
        cfg._d["maintenance_bag_probe_budget_s"] = value
        assert trader._bag_probe_budget() == expected
    del cfg._d["maintenance_bag_probe_budget_s"]
    assert trader._bag_probe_budget() == 0.0


def test_shipped_default_is_off(tmp_path):
    c = config.load(str(tmp_path / "nonexistent.yaml"))
    assert c.maintenance_bag_probe_budget_s == 0
