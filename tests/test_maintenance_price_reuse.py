"""Maintenance queue relief (2026-09-01): mark reuse + phase round-robin.

Measured 2026-09-01 15:15-21:15 (data/watch.log + memehound.db): 219
maintenance epochs, start->done p50 95s / p90 108s / max 118.6s against
the 120s axe; soft_deadline_hit on 216/219; bag-pairs, pool-subs and
prune shed on 216/219 (prune NEVER ran); exit sweep served p50 5 of ~37
positions. The price-fill batch re-asks Jupiter for held mints whose
mark the 1Hz priority loop merged into `self.prices` seconds earlier.

Two knobs, both dark by default:

* `maintenance_price_reuse_s` (0 = off): a held mint whose shared mark
  (`self.prices` + `_price_observed_at`, the stamp `_merge_price`
  writes for the 1Hz loop and pool ticks) is at most this old is fed
  to `trader.refresh` from that mark and left OUT of the network batch.
  A mint the loop flagged stale/unknown never gets its stamp advanced,
  so it ages out of the window and goes to the network as today.
* `maintenance_phase_round_robin` (False = off): under soft-deadline
  pressure ONE skippable phase per epoch (mark-sweep, bag-pairs,
  pool-subs, prune — rotating) still runs on its turn, bounded by the
  hard-axe guard; the position-exit sweep is never in the rotation and
  never skipped.

RED-first: every behavioural test here fails at HEAD 17d243f.
"""
import asyncio
import time
from types import SimpleNamespace

from memehound import app as app_mod
from memehound import config
from memehound.app import App
from memehound.audit import NullAudit
from memehound.maintenance import (
    MaintenancePhase,
    MaintenanceSnapshot,
    PriceObservation,
)
from memehound.models import Position, Token
from memehound.sources import PriceMark
from memehound.trader import Trader

import memehound.maintenance as maint_mod
import memehound.trader as trader_mod


RR_PHASES = ("mark-sweep", "bag-pairs", "pool-subs", "prune")


def _snapshot(prices=None, tokens=None) -> MaintenanceSnapshot:
    return MaintenanceSnapshot.build(
        epoch=1, created_at=time.time(), sol_price=100.0,
        prices=prices or {}, tokens=tokens or {})


def _bare_app(cfg):
    app = App.__new__(App)
    app.cfg = cfg
    app.audit = NullAudit()
    app.scanner = SimpleNamespace(tokens={}, scans=1)
    app.ranked = []
    app.prices = {}
    app._price_observed_at = {}
    app._maintenance_phase = MaintenancePhase()
    app._publish_radar = lambda: None
    app._sync_pool_subs = lambda: None
    app._prune_prices = lambda: None

    async def no_pairs():
        return None

    app._resolve_bag_pairs = no_pairs
    return app


# ---------------------------------------------------------------------------
# Knob 1: maintenance_price_reuse_s
# ---------------------------------------------------------------------------

def _reuse_app(cfg, monkeypatch, *, reuse_s, positions, bags=(),
               marks=None, fetch_hook=None):
    """App whose trader records the prices refresh receives and whose
    fill fetch records the exact mint list it was asked for."""
    calls = []
    cfg._d["maintenance_price_reuse_s"] = reuse_s

    class FakeTrader:
        persist = False
        micro_bags = {m: {} for m in bags}
        shadow = SimpleNamespace(marks=[])
        last_maintenance_remainder = {}

        def __init__(self):
            self.positions = {m: object() for m in positions}

        async def refresh(self, prices, tokens, solp):
            calls.append(("refresh", dict(prices)))

        def save(self):
            calls.append("save")

    app = _bare_app(cfg)
    app.trader = FakeTrader()
    now = time.time()
    for mint, (price, age) in (marks or {}).items():
        app.prices[mint] = price
        app._price_observed_at[mint] = now - age

    async def fetch(mints):
        calls.append(("fetch", list(mints)))
        if fetch_hook is not None:
            fetch_hook(app)
        return {m: 7.0 for m in mints}

    monkeypatch.setattr(app, "_fetch_existing_fill_prices", fetch,
                        raising=False)
    return app, calls


def test_shipped_defaults_are_dark(tmp_path):
    c = config.load(str(tmp_path / "nonexistent.yaml"))
    assert c.maintenance_price_reuse_s == 0
    assert c.maintenance_phase_round_robin is False


def test_fresh_mark_is_reused_zero_network_and_fed_to_refresh(
        cfg, monkeypatch):
    app, calls = _reuse_app(cfg, monkeypatch, reuse_s=5.0,
                            positions=("P", "Q"),
                            marks={"P": (2.5, 2.0)})     # 2s-old mark
    stamp_before = app._price_observed_at["P"]

    asyncio.run(app._maintenance_cycle(_snapshot()))

    # P never reaches the network; only the unmarked Q does
    assert calls[0] == ("fetch", ["Q"])
    # refresh sees the reused mark in the SAME dict as the fetched one
    assert calls[1] == ("refresh", {"P": 2.5, "Q": 7.0})
    # the mark keeps its true stamp — reuse never re-stamps it as new
    assert app._price_observed_at["P"] == stamp_before
    assert app.prices["P"] == 2.5
    assert app._maintenance_remainder["price_fill_reused"] == 1


def test_mark_older_than_knob_goes_to_network(cfg, monkeypatch):
    app, calls = _reuse_app(cfg, monkeypatch, reuse_s=5.0,
                            positions=("P", "Q"),
                            marks={"P": (2.5, 6.0)})     # 6s-old mark

    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls[0] == ("fetch", ["P", "Q"])
    assert calls[1] == ("refresh", {"P": 7.0, "Q": 7.0})
    assert app._maintenance_remainder["price_fill_reused"] == 0


def test_ten_minute_old_mark_is_never_reused(cfg, monkeypatch):
    """Fault-injection target: dropping the age check would reuse this."""
    app, calls = _reuse_app(cfg, monkeypatch, reuse_s=5.0,
                            positions=("P",),
                            marks={"P": (2.5, 600.0)})

    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls[0] == ("fetch", ["P"])
    assert calls[1] == ("refresh", {"P": 7.0})


def test_knob_zero_fetch_list_is_byte_identical_to_head(cfg, monkeypatch):
    """Default knob: a 1s-old mark changes nothing — the fetch list is
    exactly HEAD's (positions then bags, all not in prices) and no new
    telemetry key appears."""
    app, calls = _reuse_app(cfg, monkeypatch, reuse_s=0,
                            positions=("P", "Q"), bags=("B",),
                            marks={"P": (2.5, 1.0)})
    head_list = ([m for m in app.trader.positions]
                 + [m for m in app.trader.micro_bags])

    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls[0] == ("fetch", head_list) == ("fetch", ["P", "Q", "B"])
    assert calls[1] == ("refresh", {"P": 7.0, "Q": 7.0, "B": 7.0})
    assert "price_fill_reused" not in app._maintenance_remainder
    assert "phases_served_rr" not in app._maintenance_remainder
    assert "phases_served_rr" not in app._maintenance_evidence(1)


def test_late_fill_reuses_fresh_mark_same_rule(cfg, monkeypatch):
    """A position that opens while the first batch is suspended gets
    the same rule: fresh mark -> reused, no mark -> late network batch."""
    def open_two(app):
        if len(app.trader.positions) == 1:
            now = time.time()
            app.trader.positions["L"] = object()
            app.trader.positions["N"] = object()
            app.prices["L"] = 4.0
            app._price_observed_at["L"] = now - 1.0

    app, calls = _reuse_app(cfg, monkeypatch, reuse_s=5.0,
                            positions=("P",), fetch_hook=open_two)

    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls[0] == ("fetch", ["P"])
    assert calls[1] == ("fetch", ["N"])          # L served from its mark
    assert calls[2] == ("refresh", {"P": 7.0, "L": 4.0, "N": 7.0})
    assert app._maintenance_remainder["price_fill_reused"] == 1


def test_stale_or_unknown_1hz_marks_are_never_reused(cfg, monkeypatch):
    """The reuse reads the stamp the 1Hz loop writes: a mark the loop
    returned with fresh=False (stale) or did not return at all
    (unknown) leaves the stamp old, so both mints go to the network;
    only the fresh=True mint is reused."""
    async def scenario():
        cfg._d["maintenance_price_reuse_s"] = 5.0
        cfg._d["jupiter"]["quotes_per_second"] = 0
        stale, unknown, fresh = "STALE1", "UNKNOWN1", "FRESH1"
        calls = []

        def position(mint):
            return Position(mint=mint, symbol=mint[:4], entry_price=1.0,
                            qty=1.0, sol_in=0.1, usd_in=8.0, opened=1.0,
                            reason="copy:W")

        class TraderStub:
            persist = False
            positions = {stale: position(stale),
                         unknown: position(unknown),
                         fresh: position(fresh)}
            micro_bags = {}
            shadow = SimpleNamespace(marks=[])
            last_maintenance_remainder = {}

            async def refresh(self, prices, tokens, solp):
                calls.append(("refresh", dict(prices)))

            def save(self):
                pass

            def prime_route_quote(self, *_args):
                pass

            async def tick(self, *_args, **_kwargs):
                pass

        app = _bare_app(cfg)
        app.trader = TraderStub()
        app.sol = 80.0
        app._jupiter_quote_at = {}
        app._jupiter_quote_attempt_at = {}
        app._jupiter_quote_in_flight = set()
        app._jupiter_tick_in_flight = set()
        app._jupiter_dust_at = {}
        app._jupiter_status_at = time.time()
        app._jupiter_tasks = set()
        app._jupiter_background_tasks = {}
        app._jupiter_hot_task = None
        app._pool_last = {}
        now = time.time()
        # both had a valid mark a minute ago
        app.prices = {stale: 1.0, unknown: 1.0}
        app._price_observed_at = {stale: now - 60.0, unknown: now - 60.0}

        async def position_marks(mints):
            return {
                stale: PriceMark(2.0, "jupiter-price-v3", now - 60.0,
                                 False),                # stale, not merged
                fresh: PriceMark(3.0, "jupiter-price-v3", time.time(),
                                 True),
            }

        async def fetch(mints):
            calls.append(("fetch", list(mints)))
            return {m: 9.0 for m in mints}

        monkeypatch.setattr(app_mod.S, "jup_position_marks",
                            position_marks)
        monkeypatch.setattr(
            app_mod.S, "jupiter_lane_configured", lambda _lane: False)
        monkeypatch.setattr(app, "_fetch_existing_fill_prices", fetch,
                            raising=False)

        await app._jupiter_priority_cycle()
        if app._jupiter_tasks:
            await asyncio.gather(*app._jupiter_tasks)
        assert app.prices[fresh] == 3.0
        assert app.prices[stale] == 1.0          # loop preserved as-is

        await app._maintenance_cycle(_snapshot())

        assert calls[0] == ("fetch", [stale, unknown])
        assert calls[1] == ("refresh", {stale: 9.0, unknown: 9.0,
                                        fresh: 3.0})
        assert app._maintenance_remainder["price_fill_reused"] == 1

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Knob 2: maintenance_phase_round_robin — app side
# ---------------------------------------------------------------------------

def _rr_app(cfg, monkeypatch, *, rr: bool, soft_s: float,
            timeout_s: float = 120.0):
    """Pressured app (soft deadline already past when soft_s < 0). The
    fake trader honours the mark-sweep seam the way the real refresh
    does: on its turn it runs the sweep and reports it served."""
    calls = []
    cfg._d["maintenance_phase_round_robin"] = rr
    cfg._d["maintenance_timeout_s"] = timeout_s

    class FakeTrader:
        positions = {}
        micro_bags = {}
        last_maintenance_remainder = {}
        armed = []          # per refresh: did the app arm the rr seam?

        async def refresh(self, prices, tokens, solp):
            calls.append("refresh")
            self.armed.append("maintenance_rr_phase" in self.__dict__)
            phase = getattr(self, "maintenance_rr_phase", None)
            until = getattr(self, "maintenance_rr_until_mono", None)
            self.maintenance_rr_phase = None
            self.maintenance_rr_until_mono = None
            over = time.monotonic() >= self.maintenance_soft_deadline_mono
            self.maintenance_soft_deadline_mono = None
            skipped = ["decimals-batch", "bag-probes"] if over else []
            served = []
            if not over:
                calls.append("mark-sweep")           # ran normally
            elif (phase == "mark-sweep" and until is not None
                    and time.monotonic() < until):
                calls.append("mark-sweep")           # ran on its turn
                served.append("mark-sweep")
            else:
                skipped.append("mark-sweep")
            self.last_maintenance_remainder = {
                "phases_skipped": skipped, "soft_deadline_hit": over,
                "exit_served": 1, "exit_deferred": 0,
                **({"phases_served_rr": served} if phase is not None
                   else {}),
            }

        def save(self):
            calls.append("save")

    app = _bare_app(cfg)
    app.trader = FakeTrader()
    app._publish_radar = lambda: calls.append("radar")
    app._sync_pool_subs = lambda: calls.append("pool-subs")
    app._prune_prices = lambda: calls.append("prune")

    async def pairs():
        calls.append("bag-pairs")

    app._resolve_bag_pairs = pairs
    monkeypatch.setattr(app, "_maintenance_soft_deadline_s",
                        lambda: soft_s, raising=False)
    return app, calls


def test_round_robin_serves_every_skippable_phase_within_4_pressured_epochs(
        cfg, monkeypatch):
    app, calls = _rr_app(cfg, monkeypatch, rr=True, soft_s=-1.0)
    served_per_epoch = []
    for epoch in range(5):
        del calls[:]
        asyncio.run(app._maintenance_cycle(_snapshot()))
        remainder = app._maintenance_remainder
        served = list(remainder["phases_served_rr"])
        served_per_epoch.append(served)
        assert len(served) == 1, (epoch, served)
        phase = served[0]
        # the turn-holder RAN (it is in the call log) and is NOT skipped;
        # the other three skippable phases are skipped as before
        assert phase in calls, (epoch, calls)
        assert phase not in remainder["phases_skipped"]
        assert set(RR_PHASES) - {phase} <= set(remainder["phases_skipped"])
        assert remainder["soft_deadline_hit"] is True
        # the save path is untouched: refresh, save, radar every epoch
        spine = [c for c in calls if c != "mark-sweep"]
        assert spine[:3] == ["refresh", "save", "radar"]
        evidence = app._maintenance_evidence(epoch)
        assert evidence["phases_served_rr"] == served
        assert evidence["phases_skipped"] == remainder["phases_skipped"]
    # each phase exactly once in the first 4 pressured epochs, then wrap
    assert [s[0] for s in served_per_epoch[:4]] == list(RR_PHASES)
    assert served_per_epoch[4] == [RR_PHASES[0]]
    assert app._maintenance_rr_index == 5


def test_round_robin_off_is_byte_identical(cfg, monkeypatch):
    app, calls = _rr_app(cfg, monkeypatch, rr=False, soft_s=-1.0)

    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls == ["refresh", "save", "radar"]
    remainder = app._maintenance_remainder
    assert remainder["phases_skipped"] == [
        "decimals-batch", "bag-probes", "mark-sweep",
        "bag-pairs", "pool-subs", "prune"]
    assert "phases_served_rr" not in remainder
    assert "phases_served_rr" not in app._maintenance_evidence(1)
    assert "_maintenance_rr_index" not in app.__dict__
    assert app.trader.armed == [False]      # seam never armed when off


def test_round_robin_turn_is_consumed_by_a_normal_run_too(cfg, monkeypatch):
    """A healthy epoch runs everything; the turn still advances so a
    phase that always runs normally (mark-sweep) cannot hog the turn."""
    app, calls = _rr_app(cfg, monkeypatch, rr=True, soft_s=100.0)

    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls == ["refresh", "mark-sweep", "save", "radar",
                     "bag-pairs", "pool-subs", "prune"]
    remainder = app._maintenance_remainder
    assert remainder["phases_served_rr"] == []
    assert app._maintenance_rr_index == 1


def test_round_robin_hard_axe_guard_skips_and_keeps_the_turn(
        cfg, monkeypatch):
    """No room before the hard axe (timeout - admission - margin already
    past): the turn phase is shed like today and the turn is kept."""
    cfg._d["maintenance_admission_timeout_s"] = 10.0
    app, calls = _rr_app(cfg, monkeypatch, rr=True, soft_s=-1.0,
                         timeout_s=10.0)
    app._maintenance_rr_index = 1              # bag-pairs' turn

    asyncio.run(app._maintenance_cycle(_snapshot()))

    assert calls == ["refresh", "save", "radar"]
    remainder = app._maintenance_remainder
    assert remainder["phases_served_rr"] == []
    assert "bag-pairs" in remainder["phases_skipped"]
    assert app._maintenance_rr_index == 1


# ---------------------------------------------------------------------------
# Knob 2 — trader side: the mark-sweep turn, and the sweep's guarantee
# ---------------------------------------------------------------------------

class _FakeTime:
    def __init__(self, start: float = 1000.0):
        self.now_mono = start

    def __getattr__(self, name):
        return getattr(time, name)

    def monotonic(self) -> float:
        return self.now_mono

    def advance(self, dt: float) -> None:
        self.now_mono += dt


def _position(mint: str, i: int) -> Position:
    return Position(
        mint=mint, symbol=f"P{i}", qty=10.0, entry_price=1.0,
        opened=time.time(), pair_address=f"PAIR{i}", sol_in=0.1,
        usd_in=10.0, reason="test")


def _pressured_trader(cfg, monkeypatch, *, rr_phase, rr_room: float):
    """Real Trader, fake clock, soft deadline already past, 4 positions,
    one bag; every pre-sweep phase instrumented."""
    trader = Trader(cfg, cfg.data_dir)
    for i in range(4):
        trader.positions[f"POS{i:02d}"] = _position(f"POS{i:02d}", i)
    clock = _FakeTime()
    ran = {"decimals": 0, "probe": 0, "mark": 0, "passes": []}
    trader.micro_bags = {
        "BAGA": {"mint": "BAGA", "symbol": "BAG", "qty": 1.0,
                 "qty_raw": 1_000_000, "entry_price": 1.0, "keep_px": 1.0,
                 "peak": 1.0, "last_px": 1.0, "last_px_t": 1.0,
                 "probe_t": 0.0, "route": "alive", "t": 1.0,
                 "kind": "micro"},
    }

    async def batch(_mints):
        ran["decimals"] += 1
        return []

    trader.batch_accounts = batch

    async def route(_bag, _sol_price):
        ran["probe"] += 1
        return "alive", 2.0

    monkeypatch.setattr(trader, "_bag_route_price", route)

    async def mark_sweep(_prices, _sol_price):
        ran["mark"] += 1
        clock.advance(1.0)

    monkeypatch.setattr(trader, "_sweep_micro_bags", mark_sweep)

    async def fast_pass(mint, *_a, **_k):
        ran["passes"].append(mint)
        clock.advance(0.05)

    monkeypatch.setattr(trader, "_refresh_position_pass", fast_pass)
    monkeypatch.setattr(trader, "_exit_sweep_budget", lambda: 10.0,
                        raising=False)
    monkeypatch.setattr(trader_mod, "time", clock)
    trader.maintenance_soft_deadline_mono = clock.now_mono - 1.0
    trader.maintenance_rr_phase = rr_phase
    trader.maintenance_rr_until_mono = clock.now_mono + rr_room
    return trader, ran


def test_trader_mark_sweep_turn_runs_under_pressure_and_never_the_exits(
        cfg, monkeypatch):
    assert "position-exits" not in RR_PHASES
    assert "position-exits" not in maint_mod.RR_PHASES
    for phase in RR_PHASES:
        trader, ran = _pressured_trader(cfg, monkeypatch, rr_phase=phase,
                                        rr_room=100.0)
        asyncio.run(trader.refresh({}, {}, 100.0))
        remainder = trader.last_maintenance_remainder
        # the exit sweep ALWAYS runs: every position served on the floor
        assert ran["passes"] == ["POS00", "POS01", "POS02", "POS03"], phase
        assert remainder["exit_served"] == 4, phase
        assert "position-exits" not in remainder["phases_skipped"], phase
        assert remainder["soft_deadline_hit"] is True
        if phase == "mark-sweep":
            assert ran["mark"] == 1
            assert remainder["phases_served_rr"] == ["mark-sweep"]
            assert remainder["phases_skipped"] == [
                "decimals-batch", "bag-probes"]
        else:
            assert ran["mark"] == 0
            assert remainder["phases_served_rr"] == []
            assert remainder["phases_skipped"] == [
                "decimals-batch", "bag-probes", "mark-sweep"]
        # the seam is one-shot
        assert trader.maintenance_rr_phase is None
        assert trader.maintenance_rr_until_mono is None


def test_trader_mark_sweep_turn_respects_the_axe_guard(cfg, monkeypatch):
    trader, ran = _pressured_trader(cfg, monkeypatch, rr_phase="mark-sweep",
                                    rr_room=-1.0)
    asyncio.run(trader.refresh({}, {}, 100.0))
    remainder = trader.last_maintenance_remainder
    assert ran["mark"] == 0
    assert remainder["phases_served_rr"] == []
    assert "mark-sweep" in remainder["phases_skipped"]
    assert remainder["exit_served"] == 4


def test_trader_unarmed_refresh_has_no_rr_key(cfg, monkeypatch):
    trader, ran = _pressured_trader(cfg, monkeypatch, rr_phase=None,
                                    rr_room=100.0)
    trader.maintenance_rr_until_mono = None
    asyncio.run(trader.refresh({}, {}, 100.0))
    remainder = trader.last_maintenance_remainder
    assert "phases_served_rr" not in remainder
    assert remainder["phases_skipped"] == [
        "decimals-batch", "bag-probes", "mark-sweep"]
    assert remainder["exit_served"] == 4
