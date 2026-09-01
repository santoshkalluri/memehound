"""Position-exit sweep budget + least-recently-served rotation.

2026-08-31 live starvation (data/decisions.jsonl 19:15-20:54): 49
maintenance-start rows, 49 maintenance-timeout rows, ZERO done rows;
every timeout breadcrumb died at phase=position-exits on the same ~8
mints. The sweep walked `self.positions` in insertion order from the
top, each pass bounded at ~10s admission, 40 positions at the book cap
— the 120s axe always fell at the same depth, positions later in the
book NEVER got a pass, and the epoch-end save was never reached.

The fix under test: a wall-clock sweep budget
(`maintenance_exit_sweep_budget_s`, clamped >= 5) that stops the sweep
cleanly with the remainder counted, and a least-recently-served order
(`_exit_pass_served`) so deferred positions rise to the front next
epoch. RED-first: the pin fails against the unbudgeted sweep.
"""
import asyncio
import math
import time

from memehound import config
from memehound.maintenance import MAINTENANCE_CONTEXT, MaintenancePhase
from memehound.models import Position
from memehound.trader import Trader

import memehound.trader as trader_mod


def _position(mint: str, i: int) -> Position:
    return Position(
        mint=mint, symbol=f"P{i}", qty=10.0, entry_price=1.0,
        opened=time.time(), pair_address=f"PAIR{i}", sol_in=0.1,
        usd_in=10.0, reason="test")


def _trader_with_positions(cfg, n: int) -> Trader:
    trader = Trader(cfg, cfg.data_dir)
    for i in range(n):
        mint = f"POS{i:02d}"
        trader.positions[mint] = _position(mint, i)
    return trader


class _FakeTime:
    """time-module proxy for trader.py: real everything, scripted
    monotonic — so 40 "slow" passes cost zero real seconds and the
    served-per-sweep arithmetic is deterministic, not jitter-bound."""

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


def test_pin_slow_sweep_is_budget_stopped_not_epoch_eating(
        cfg, monkeypatch):
    """RED pin, live shape scaled: 40 positions x 0.05s passes against a
    0.2s budget. The unbudgeted sweep grinds all 40 (~2s, the 40x10s vs
    120s starvation in miniature) and reports no remainder; the budgeted
    sweep returns within budget+slack with the unserved rest counted."""
    trader = _trader_with_positions(cfg, 40)

    async def slow_pass(*_a, **_k):
        await asyncio.sleep(0.05)

    monkeypatch.setattr(trader, "_refresh_position_pass", slow_pass)
    monkeypatch.setattr(trader, "_exit_sweep_budget", lambda: 0.2,
                        raising=False)

    started = time.monotonic()
    _refresh(trader)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0                       # budget + generous slack
    remainder = trader.last_maintenance_remainder
    assert remainder["exit_served"] >= 1
    assert remainder["exit_deferred"] >= 30
    assert remainder["exit_served"] + remainder["exit_deferred"] == 40


def _rigged_trader(cfg, monkeypatch, *, n: int, budget: dict,
                   pass_cost: float = 0.25):
    """Deterministic sweep bench: fake clock, each pass advances it by
    `pass_cost` fake seconds (0.25 is exact in binary, so
    budget/pass_cost arithmetic never drifts), budget read from the
    mutable `budget` dict."""
    trader = _trader_with_positions(cfg, n)
    clock = _FakeTime()
    calls: list[str] = []

    async def fake_pass(mint, *_a, **_k):
        calls.append(mint)
        clock.advance(pass_cost)

    monkeypatch.setattr(trader_mod, "time", clock)
    monkeypatch.setattr(trader, "_refresh_position_pass", fake_pass)
    monkeypatch.setattr(trader, "_exit_sweep_budget",
                        lambda: budget["s"], raising=False)
    return trader, calls


def test_budget_stop_serves_head_defers_tail_and_sweep_still_finishes(
        cfg, monkeypatch):
    """1.0s budget, 0.25s passes: exactly 4 served, 36 deferred, the
    existing remainder keys intact, and the post-sweep GC block still
    runs — the budget stop is a clean break, not an abort."""
    trader, calls = _rigged_trader(cfg, monkeypatch, n=40,
                                   budget={"s": 1.0})
    trader.route_strikes["GONECOIN"] = 3       # closed mint: GC food

    _refresh(trader)

    assert calls == ["POS00", "POS01", "POS02", "POS03"]
    remainder = trader.last_maintenance_remainder
    assert remainder["exit_served"] == 4
    assert remainder["exit_deferred"] == 36
    for key in ("probe_due", "decimals_missing", "admission_skips"):
        assert key in remainder                # existing keys intact
    assert "GONECOIN" not in trader.route_strikes   # post-sweep GC ran
    assert set(trader._exit_pass_served) == set(calls)


def test_rotation_serves_every_position_before_any_second_helping(
        cfg, monkeypatch):
    """The starvation core: under the same slow conditions every sweep,
    all 40 positions are served exactly once across the first 10 sweeps
    (4 per sweep), every mint's first serve lands within
    ceil(40/4)+1 sweeps, and sweep 11 re-serves the least-recently-
    served head — the tail can never be starved again."""
    trader, calls = _rigged_trader(cfg, monkeypatch, n=40,
                                   budget={"s": 1.0})
    sweeps: list[list[str]] = []
    for _ in range(11):
        calls.clear()
        _refresh(trader)
        sweeps.append(list(calls))

    coverage = [m for sweep in sweeps[:10] for m in sweep]
    assert len(coverage) == 40                     # 4 x 10, no repeats
    assert set(coverage) == set(trader.positions)  # every position served
    first_serve = {m: i + 1 for i in range(9, -1, -1)
                   for m in sweeps[i]}
    bound = math.ceil(40 / len(sweeps[0])) + 1
    assert max(first_serve.values()) <= bound
    assert sweeps[1][0] not in sweeps[0]       # deferred rise to front
    assert sweeps[10] == sweeps[0]             # oldest-served next


def test_churn_close_and_open_between_sweeps(cfg, monkeypatch):
    """Mid-run churn: closed mints (served AND deferred ones) vanish
    without a KeyError and leave the served map via the GC; unserved
    survivors and brand-new positions form the front of the next sweep
    ahead of everything already served."""
    budget = {"s": 1.0}
    trader, calls = _rigged_trader(cfg, monkeypatch, n=10, budget=budget)

    _refresh(trader)
    assert calls == ["POS00", "POS01", "POS02", "POS03"]

    del trader.positions["POS01"]              # close a served mint
    del trader.positions["POS05"]              # close a deferred mint
    for mint in ("NEW10", "NEW11"):
        trader.positions[mint] = _position(mint, 99)
    budget["s"] = 4.0                          # room for all 10 members
    calls.clear()
    _refresh(trader)

    assert calls == ["POS04", "POS06", "POS07", "POS08", "POS09",
                     "NEW10", "NEW11", "POS00", "POS02", "POS03"]
    remainder = trader.last_maintenance_remainder
    assert remainder["exit_served"] == 10
    assert remainder["exit_deferred"] == 0
    assert "POS01" not in trader._exit_pass_served   # GC'd on close
    assert "POS05" not in trader._exit_pass_served


def test_admission_skip_advances_served_ts(cfg, monkeypatch):
    """A pass that admission-skips still counts as served: the skip is a
    deliberate defer covered by the primary exit engines, so the mint
    must rotate behind never-served members instead of pinning the front
    spot and re-eating the budget every epoch."""
    cfg._d["maintenance_admission_timeout_s"] = 0.1
    trader = _trader_with_positions(cfg, 4)
    trader.maintenance_phase = MaintenancePhase()
    calls: list[str] = []

    async def hang_first(mint, *_a, **_k):
        calls.append(mint)
        if mint == "POS00":
            await asyncio.Event().wait()       # the chronically slow mint

    monkeypatch.setattr(trader, "_refresh_position_pass", hang_first)

    _refresh(trader, in_context=True)
    assert calls == ["POS00", "POS01", "POS02", "POS03"]
    served_1 = dict(trader._exit_pass_served)
    assert set(served_1) == set(calls)         # the skip was recorded
    assert served_1["POS00"] < served_1["POS01"]
    assert trader.maintenance_phase.skips.get("position-exits") == 1

    trader.positions["POS04"] = _position("POS04", 4)
    calls.clear()
    _refresh(trader, in_context=True)
    assert calls == ["POS04", "POS00", "POS01", "POS02", "POS03"]
    assert trader._exit_pass_served["POS00"] > served_1["POS00"]


def test_insane_budget_values_clamp_to_floor(cfg, monkeypatch):
    """Zero, negative, NaN and garbage knobs must never mean
    instant-stop-forever; a sane knob passes through unclamped and the
    shipped default is 60s."""
    trader = Trader(cfg, cfg.data_dir)
    for value, expected in ((0, 5.0), (-5, 5.0), (float("nan"), 5.0),
                            ("garbage", 60.0), (7.5, 7.5)):
        cfg._d["maintenance_exit_sweep_budget_s"] = value
        assert trader._exit_sweep_budget() == expected
    del cfg._d["maintenance_exit_sweep_budget_s"]
    assert trader._exit_sweep_budget() == 60.0

    cfg._d["maintenance_exit_sweep_budget_s"] = 0    # behavioral: floor
    trader = _trader_with_positions(cfg, 12)

    async def instant_pass(*_a, **_k):
        return None

    monkeypatch.setattr(trader, "_refresh_position_pass", instant_pass)
    _refresh(trader)
    assert trader.last_maintenance_remainder["exit_served"] == 12
    assert trader.last_maintenance_remainder["exit_deferred"] == 0


def test_shipped_default_is_60s(tmp_path):
    c = config.load(str(tmp_path / "nonexistent.yaml"))
    assert c.maintenance_exit_sweep_budget_s == 60.0


def test_refresh_returns_within_budget_and_reaches_post_sweep_work(
        cfg, monkeypatch):
    """Epoch-completion law, in maintenance context like the live epoch:
    with the budget active and slow passes, refresh RETURNS within
    budget+slack and raises nothing — so app._maintenance_cycle reaches
    trader.save() right after it, the exact call the 49-timeout night
    starved (05:11 state-stale restart)."""
    cfg._d["maintenance_admission_timeout_s"] = 0.1
    trader = _trader_with_positions(cfg, 40)
    trader.maintenance_phase = MaintenancePhase()
    trader.route_strikes["GONECOIN"] = 1

    async def slow_pass(*_a, **_k):
        await asyncio.sleep(0.05)

    monkeypatch.setattr(trader, "_refresh_position_pass", slow_pass)
    monkeypatch.setattr(trader, "_exit_sweep_budget", lambda: 0.2,
                        raising=False)

    started = time.monotonic()
    _refresh(trader, in_context=True)          # raises = test fails
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    remainder = trader.last_maintenance_remainder
    assert 1 <= remainder["exit_served"] <= 8
    assert remainder["exit_served"] + remainder["exit_deferred"] == 40
    assert "GONECOIN" not in trader.route_strikes   # post-sweep work ran
