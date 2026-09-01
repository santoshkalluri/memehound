"""Epoch soft-deadline governor: every maintenance epoch reaches the save.

2026-08-31 night 2 (data/decisions.jsonl): fresh maintenance-timeout
rows die at phase=position-exits with phase_age_s of only 15-45s —
epochs 192/195/199 all axed at 120s while the budgeted exit sweep was
legitimately INSIDE its own 60s budget, because the phases before it
(price-fill admissions, decimals, bag probes, mark sweep) ate 75-105s
under a saturated Jupiter queue. In bad stretches 7/7 epochs timed out,
the epoch-end trader.save() was never reached and done rows vanished.

The fix under test: `maintenance_soft_deadline_s` (None = 0.75 x
maintenance_timeout_s, clamped [30, timeout-10]). Past the deadline the
epoch SKIPS remaining skippable phases by name (price-fill batches,
decimals-batch, bag-probes, mark-sweep, and post-save bag-pairs /
pool-subs / prune) but ALWAYS executes save + _publish_radar + the
done-row path; the position-exit sweep is never skipped — it composes
down to min(own budget, time remaining, floored) so a late sweep still
serves a few least-recently-served positions. Done-row evidence gains
`soft_deadline_hit` and `phases_skipped`. RED-first: the pin fails at
HEAD with ["maintenance-start", "maintenance-timeout"] and zero saves.
"""
import asyncio
import time
from types import SimpleNamespace

from memehound import config
from memehound.app import App
from memehound.audit import NullAudit
from memehound.maintenance import (
    LatestMaintenanceWorker,
    MaintenancePhase,
    MaintenanceSnapshot,
)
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
    monotonic — the sweep/governor arithmetic runs on fake seconds so
    the file stays fast and deterministic."""

    def __init__(self, start: float = 1000.0):
        self.now_mono = start

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self) -> float:
        return self.now_mono

    def advance(self, dt: float) -> None:
        self.now_mono += dt


def _refresh(trader):
    asyncio.run(trader.refresh({}, {}, 100.0))


def _snapshot(epoch: int = 1, prices=None, tokens=None) -> MaintenanceSnapshot:
    return MaintenanceSnapshot.build(
        epoch=epoch, created_at=time.time(), sol_price=100.0,
        prices=prices or {}, tokens=tokens or {})


def _bare_app(cfg=None):
    app = App.__new__(App)
    if cfg is not None:
        app.cfg = cfg
    app.audit = NullAudit()
    app.scanner = SimpleNamespace(tokens={}, scans=1)
    app.ranked = []
    app.prices = {}
    app._price_observed_at = {}
    return app


# ---------------------------------------------------------------------------
# RED pin: the live shape, scaled. Pre-sweep work ~0.8 x timeout, sweep
# wanting 0.5 x timeout (the live 60/120 ratio) — at HEAD the worker's
# axe falls mid-sweep: timeout row, no done row, no save. Governed, the
# same load completes under the axe with the save called and the
# degradation named.
# ---------------------------------------------------------------------------

def test_pin_presweep_overrun_still_reaches_done_and_save(cfg, monkeypatch):
    timeout_s = 3.0                    # scaled 120s axe
    events: list[str] = []
    saves = []

    trader = _trader_with_positions(cfg, 40)

    async def slow_pass(*_a, **_k):
        await asyncio.sleep(0.05)

    monkeypatch.setattr(trader, "_refresh_position_pass", slow_pass)
    monkeypatch.setattr(trader, "_exit_sweep_budget", lambda: 1.5,
                        raising=False)     # 0.5 x timeout, the live ratio
    # scale the composition floor with the scenario (5s of real floor
    # cannot fit a 3s axe); at HEAD the constant doesn't exist yet
    monkeypatch.setattr(trader_mod, "EXIT_SWEEP_FLOOR_S", 0.2,
                        raising=False)
    real_save = trader.save

    def spied_save():
        saves.append(time.monotonic())
        real_save()

    monkeypatch.setattr(trader, "save", spied_save)

    app = _bare_app(cfg)
    app.trader = trader
    app._maintenance_phase = MaintenancePhase()
    trader.maintenance_phase = app._maintenance_phase
    snapshot = _snapshot()
    now = time.time()
    # every held mint has a fresh shared price, so the late fill batch
    # has nothing to do and pre-sweep time is the FIRST batch alone
    app.prices = {m: 1.0 for m in trader.positions}
    app._price_observed_at = {m: now + 5.0 for m in trader.positions}
    app._publish_radar = lambda: None
    app._sync_pool_subs = lambda: None
    app._prune_prices = lambda: None

    async def no_pairs():
        return None

    app._resolve_bag_pairs = no_pairs
    monkeypatch.setattr(app, "_price_fill_mints",
                        lambda prices, now: ["FILLME"], raising=False)

    async def saturated_fetch(_mints):
        await asyncio.sleep(2.4)       # 0.8 x timeout of pre-sweep work
        return {}

    monkeypatch.setattr(app, "_fetch_existing_fill_prices",
                        saturated_fetch, raising=False)
    monkeypatch.setattr(app, "_maintenance_soft_deadline_s",
                        lambda: 2.25, raising=False)   # 0.75 x timeout

    async def scenario():
        stop = asyncio.Event()
        worker = LatestMaintenanceWorker(
            app._maintenance_cycle, timeout_s=timeout_s,
            on_event=lambda kind, _snap: events.append(kind))
        task = asyncio.create_task(worker.run(stop))
        worker.offer(snapshot)
        for _ in range(400):
            if len(events) >= 2:
                break
            await asyncio.sleep(0.02)
        stop.set()
        await task

    asyncio.run(scenario())

    # HEAD dies here: ["maintenance-start", "maintenance-timeout"], no save
    assert events == ["maintenance-start", "maintenance-done"]
    assert len(saves) == 1
    remainder = app._maintenance_remainder
    assert remainder["soft_deadline_hit"] is True
    assert remainder["phases_skipped"] == [
        "decimals-batch", "bag-probes", "mark-sweep",
        "bag-pairs", "pool-subs", "prune"]
    # the late-starting sweep still served a floored helping
    assert 1 <= remainder["exit_served"] <= 10
    assert remainder["exit_deferred"] >= 30
    assert remainder["exit_served"] + remainder["exit_deferred"] == 40
    evidence = app._maintenance_evidence(snapshot.epoch)
    assert evidence["soft_deadline_hit"] is True
    assert evidence["phases_skipped"] == remainder["phases_skipped"]


# ---------------------------------------------------------------------------
# Composition: the sweep is never skipped — it gets
# min(own budget, time remaining at sweep start), floored.
# ---------------------------------------------------------------------------

def _armed_trader(cfg, monkeypatch, *, n: int, own_budget: float):
    trader = _trader_with_positions(cfg, n)
    clock = _FakeTime()
    calls: list[str] = []

    async def fake_pass(mint, *_a, **_k):
        calls.append(mint)
        clock.advance(0.25)

    monkeypatch.setattr(trader_mod, "time", clock)
    monkeypatch.setattr(trader, "_refresh_position_pass", fake_pass)
    monkeypatch.setattr(trader, "_exit_sweep_budget",
                        lambda: own_budget, raising=False)
    return trader, clock, calls


def test_composition_late_sweep_gets_floored_budget_serves_lrs_head(
        cfg, monkeypatch):
    """Deadline already past when the sweep starts: budget floors at 5
    (fake) seconds — 20 of 40 positions at 0.25s each — instead of the
    own 10s budget, and instead of zero."""
    trader, clock, calls = _armed_trader(cfg, monkeypatch, n=40,
                                         own_budget=10.0)
    trader.maintenance_soft_deadline_mono = clock.now_mono - 1.0

    _refresh(trader)

    assert calls == [f"POS{i:02d}" for i in range(20)]
    remainder = trader.last_maintenance_remainder
    assert remainder["exit_served"] == 20
    assert remainder["exit_deferred"] == 20
    assert remainder["soft_deadline_hit"] is True
    assert remainder["phases_skipped"] == [
        "decimals-batch", "bag-probes", "mark-sweep"]
    for key in ("probe_due", "decimals_missing", "admission_skips"):
        assert key in remainder            # existing keys intact


def test_composition_sweep_budget_trims_to_remaining_time(cfg, monkeypatch):
    """5 < remaining < own budget: the sweep gets exactly the remaining
    time (7.5 fake seconds = 30 passes), defers the rest, and reports
    no deadline hit — the epoch never actually crossed it mid-phase."""
    trader, clock, calls = _armed_trader(cfg, monkeypatch, n=40,
                                         own_budget=10.0)
    trader.maintenance_soft_deadline_mono = clock.now_mono + 7.5

    _refresh(trader)

    assert len(calls) == 30
    remainder = trader.last_maintenance_remainder
    assert remainder["exit_served"] == 30
    assert remainder["exit_deferred"] == 10
    assert remainder["phases_skipped"] == []


def test_composition_far_deadline_leaves_sweep_budget_alone(cfg, monkeypatch):
    trader, clock, calls = _armed_trader(cfg, monkeypatch, n=40,
                                         own_budget=10.0)
    trader.maintenance_soft_deadline_mono = clock.now_mono + 50.0

    _refresh(trader)

    assert len(calls) == 40                 # 10s / 0.25s covers the book
    remainder = trader.last_maintenance_remainder
    assert remainder["exit_deferred"] == 0
    assert remainder["soft_deadline_hit"] is False
    assert remainder["phases_skipped"] == []


# ---------------------------------------------------------------------------
# Healthy parity: a fast epoch is bit-identical to HEAD — same call
# sequence, nothing skipped, governor telemetry quiet.
# ---------------------------------------------------------------------------

def test_healthy_epoch_identical_call_sequence_no_skips(cfg, monkeypatch):
    async def scenario():
        calls = []

        class FakeTrader:
            positions = {"P": object()}
            micro_bags = {}

            async def refresh(self, prices, tokens, solp):
                calls.append(("refresh", dict(prices)))

            def save(self):
                calls.append("save")

        app = _bare_app(cfg)
        app.trader = FakeTrader()
        app._publish_radar = lambda: calls.append("radar")
        app._sync_pool_subs = lambda: calls.append("sync-pools")
        app._prune_prices = lambda: calls.append("prune")

        async def pairs():
            calls.append("resolve-bags")

        app._resolve_bag_pairs = pairs

        async def fetch(mints):
            calls.append(("fetch", list(mints)))
            return {"P": 2.0}

        monkeypatch.setattr(app, "_fetch_existing_fill_prices", fetch,
                            raising=False)
        await app._maintenance_cycle(_snapshot())

        assert calls == [("fetch", ["P"]), ("refresh", {"P": 2.0}),
                         "save", "radar", "resolve-bags", "sync-pools",
                         "prune"]
        remainder = app._maintenance_remainder
        assert remainder["soft_deadline_hit"] is False
        assert remainder["phases_skipped"] == []
        evidence = app._maintenance_evidence(1)
        assert evidence["soft_deadline_hit"] is False
        assert evidence["phases_skipped"] == []
        # the seam was armed for the trader with the derived 90s window
        armed = app.trader.maintenance_soft_deadline_mono
        assert isinstance(armed, float)
        assert 80.0 < armed - time.monotonic() <= 90.0

    asyncio.run(scenario())


def test_unarmed_trader_refresh_reports_no_governor_action(cfg, monkeypatch):
    """refresh called outside the governed epoch (seam is None): no
    gate fires, no phase skipped, telemetry keys present but quiet."""
    trader, clock, calls = _armed_trader(cfg, monkeypatch, n=8,
                                         own_budget=10.0)
    assert trader.maintenance_soft_deadline_mono is None

    _refresh(trader)

    assert len(calls) == 8
    remainder = trader.last_maintenance_remainder
    assert remainder["soft_deadline_hit"] is False
    assert remainder["phases_skipped"] == []


# ---------------------------------------------------------------------------
# Knob resolution: None derives 0.75 x timeout; everything clamps into
# [30, timeout - 10]; garbage falls back to the derivation.
# ---------------------------------------------------------------------------

def test_clamp_derivation_and_bounds(cfg):
    app = App.__new__(App)
    app.cfg = cfg

    for value, expected in (
            (None, 90.0),              # derive 0.75 x 120
            (5, 30.0),                 # clamp up to the 30s floor
            (115, 110.0),              # clamp down to timeout - 10
            (200, 110.0),
            (60, 60.0),                # sane knob passes through
            ("garbage", 90.0),         # unparseable -> derivation
            (float("nan"), 90.0),
    ):
        cfg._d["maintenance_soft_deadline_s"] = value
        assert app._maintenance_soft_deadline_s() == expected

    del cfg._d["maintenance_soft_deadline_s"]      # missing key -> derive
    assert app._maintenance_soft_deadline_s() == 90.0

    cfg._d["maintenance_timeout_s"] = 200
    cfg._d["maintenance_soft_deadline_s"] = None
    assert app._maintenance_soft_deadline_s() == 150.0
    cfg._d["maintenance_soft_deadline_s"] = 195
    assert app._maintenance_soft_deadline_s() == 190.0
    # degenerate tiny timeout: the deadline still lands before the axe
    cfg._d["maintenance_timeout_s"] = 20
    cfg._d["maintenance_soft_deadline_s"] = None
    assert app._maintenance_soft_deadline_s() == 10.0


def test_shipped_default_is_none_derived(tmp_path):
    c = config.load(str(tmp_path / "nonexistent.yaml"))
    assert c.maintenance_soft_deadline_s is None


# ---------------------------------------------------------------------------
# Unskippable save: deadline blown before ANY phase — the fill batch and
# every post-save phase are refused, refresh still runs (the sweep floor
# lives inside it), and save + _publish_radar + the done-row evidence
# all still execute.
# ---------------------------------------------------------------------------

def test_unskippable_save_even_with_deadline_blown_before_any_phase(
        cfg, monkeypatch):
    async def scenario():
        calls = []

        class FakeTrader:
            positions = {"P": object()}
            micro_bags = {}

            async def refresh(self, prices, tokens, solp):
                calls.append("refresh")

            def save(self):
                calls.append("save")

        app = _bare_app(cfg)
        app.trader = FakeTrader()
        app._publish_radar = lambda: calls.append("radar")
        app._sync_pool_subs = lambda: calls.append("sync-pools")
        app._prune_prices = lambda: calls.append("prune")

        async def pairs():
            calls.append("resolve-bags")

        app._resolve_bag_pairs = pairs

        async def fetch(_mints):
            calls.append("fetch")
            return {}

        monkeypatch.setattr(app, "_fetch_existing_fill_prices", fetch,
                            raising=False)
        monkeypatch.setattr(app, "_price_fill_mints",
                            lambda prices, now: ["P"], raising=False)
        monkeypatch.setattr(app, "_maintenance_soft_deadline_s",
                            lambda: 0.0, raising=False)
        await app._maintenance_cycle(_snapshot(epoch=7))

        assert calls == ["refresh", "save", "radar"]
        remainder = app._maintenance_remainder
        assert remainder["soft_deadline_hit"] is True
        assert remainder["phases_skipped"] == [
            "price-fill", "bag-pairs", "pool-subs", "prune"]
        evidence = app._maintenance_evidence(7)
        assert evidence["soft_deadline_hit"] is True
        assert evidence["phases_skipped"] == remainder["phases_skipped"]

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Skipped-phase honesty, trader side: force the deadline between each
# pair of phases — a phase appears in phases_skipped exactly when its
# network work did NOT run, never when it ran.
# ---------------------------------------------------------------------------

def _honesty_trader(cfg, monkeypatch, deadline_offset: float):
    trader = _trader_with_positions(cfg, 4)
    clock = _FakeTime()
    ran = {"decimals": 0, "probe": 0, "mark": 0}
    trader.micro_bags = {
        "BAGA": {"mint": "BAGA", "symbol": "BAG", "qty": 1.0,
                 "qty_raw": 1_000_000, "entry_price": 1.0, "keep_px": 1.0,
                 "peak": 1.0, "last_px": 1.0, "last_px_t": 1.0,
                 "probe_t": 0.0, "route": "alive", "t": 1.0,
                 "kind": "micro"},        # decimals missing on purpose
    }

    async def batch(_mints):
        ran["decimals"] += 1
        clock.advance(1.0)
        return []

    trader.batch_accounts = batch

    async def route(_bag, _sol_price):
        ran["probe"] += 1
        clock.advance(1.0)
        return "alive", 2.0

    monkeypatch.setattr(trader, "_bag_route_price", route)

    async def mark_sweep(_prices, _sol_price):
        ran["mark"] += 1
        clock.advance(1.0)

    monkeypatch.setattr(trader, "_sweep_micro_bags", mark_sweep)

    async def fast_pass(*_a, **_k):
        clock.advance(0.05)

    monkeypatch.setattr(trader, "_refresh_position_pass", fast_pass)
    monkeypatch.setattr(trader, "_exit_sweep_budget", lambda: 10.0,
                        raising=False)
    monkeypatch.setattr(trader_mod, "time", clock)
    trader.maintenance_soft_deadline_mono = clock.now_mono + deadline_offset
    return trader, ran


def test_trader_phases_skipped_exactly_when_forced(cfg, monkeypatch):
    # deadline offset -> (skipped names, phases that ran, deadline hit)
    cases = (
        (-1.0, ["decimals-batch", "bag-probes", "mark-sweep"],
         {"decimals": 0, "probe": 0, "mark": 0}, True),
        (0.5, ["bag-probes", "mark-sweep"],
         {"decimals": 1, "probe": 0, "mark": 0}, True),
        (1.5, ["mark-sweep"],
         {"decimals": 1, "probe": 1, "mark": 0}, True),
        # crossed DURING mark-sweep: nothing skippable remained, but the
        # sweep starts past the deadline -> hit is still reported
        (2.5, [],
         {"decimals": 1, "probe": 1, "mark": 1}, True),
        (100.0, [],
         {"decimals": 1, "probe": 1, "mark": 1}, False),
    )
    for offset, want_skipped, want_ran, want_hit in cases:
        trader, ran = _honesty_trader(cfg, monkeypatch, offset)
        _refresh(trader)
        remainder = trader.last_maintenance_remainder
        assert remainder["phases_skipped"] == want_skipped, offset
        assert ran == want_ran, offset
        assert remainder["soft_deadline_hit"] is want_hit, offset
        assert remainder["decimals_missing"] == 1, offset


# ---------------------------------------------------------------------------
# Skipped-phase honesty, app side: the phase that CAUSES the overrun is
# never in the list; everything governed after it is.
# ---------------------------------------------------------------------------

def _honesty_app(cfg, monkeypatch, soft_s: float):
    calls = []

    class FakeTrader:
        positions = {}
        micro_bags = {}

        async def refresh(self, prices, tokens, solp):
            calls.append("refresh")

        def save(self):
            calls.append("save")

    app = _bare_app(cfg)
    app.trader = FakeTrader()
    app._publish_radar = lambda: calls.append("radar")
    app._sync_pool_subs = lambda: calls.append("sync-pools")
    app._prune_prices = lambda: calls.append("prune")

    async def pairs():
        calls.append("resolve-bags")

    app._resolve_bag_pairs = pairs
    monkeypatch.setattr(app, "_maintenance_soft_deadline_s",
                        lambda: soft_s, raising=False)
    return app, calls


def test_app_slow_price_fill_sheds_only_later_phases(cfg, monkeypatch):
    app, calls = _honesty_app(cfg, monkeypatch, soft_s=0.25)

    async def slow_fetch(_mints):
        calls.append("fetch")
        await asyncio.sleep(0.4)
        return {}

    monkeypatch.setattr(app, "_fetch_existing_fill_prices", slow_fetch,
                        raising=False)
    monkeypatch.setattr(app, "_price_fill_mints",
                        lambda prices, now: ["X"], raising=False)
    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls == ["fetch", "refresh", "save", "radar"]
    assert app._maintenance_remainder["phases_skipped"] == [
        "bag-pairs", "pool-subs", "prune"]     # price-fill RAN: not listed


def test_app_slow_bag_pairs_sheds_only_pool_subs_and_prune(cfg, monkeypatch):
    app, calls = _honesty_app(cfg, monkeypatch, soft_s=0.25)

    async def slow_pairs():
        calls.append("resolve-bags")
        await asyncio.sleep(0.4)

    app._resolve_bag_pairs = slow_pairs
    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls == ["refresh", "save", "radar", "resolve-bags"]
    assert app._maintenance_remainder["phases_skipped"] == [
        "pool-subs", "prune"]


def test_app_slow_pool_subs_sheds_only_prune(cfg, monkeypatch):
    app, calls = _honesty_app(cfg, monkeypatch, soft_s=0.25)

    def slow_sync():
        calls.append("sync-pools")
        time.sleep(0.4)

    app._sync_pool_subs = slow_sync
    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls == ["refresh", "save", "radar", "resolve-bags",
                     "sync-pools"]
    assert app._maintenance_remainder["phases_skipped"] == ["prune"]
