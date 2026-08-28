"""Micro-bag (real book) + stage-scaled ghost ladder (hybrid A/B),
backtested 2026-07-24, user-approved."""
import asyncio
import json
import os
import time

import pytest

from memehound.models import Token
from memehound.maintenance import LatestMaintenanceWorker, MaintenanceSnapshot
from memehound.trader import BAG_PROBE_FRACS, Trader

MINT = "BAGMINT1111111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def micro_tok(mint=MINT, liq=12_000):
    return Token(mint=mint, symbol="BAGGY", price_usd=1.0,
                 liquidity_usd=liq, vol_m5=5_000, score=80, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def arm(cfg):
    cfg._d["exits"]["micro_bag_liq_max"] = 25_000
    return cfg


def test_micro_full_exit_keeps_trailed_bag(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    qty0 = t.positions[MINT].qty
    entry = t.positions[MINT].entry_price
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    assert MINT not in t.positions
    bag = t.micro_bags[MINT]
    assert abs(bag["qty"] - qty0 * 0.12) < 1e-9
    # sold only 88%: realized is 88% of a full sale
    closed = t.closed[-1]
    full = (2.0 * (1 - t.cfg.copy.sim_haircut_pct / 100) - entry) * qty0
    assert abs(closed.realized_usd - full * 0.88) < 0.01

    # bag rides up, then falls 40% off its peak -> trail close books pnl
    run(t._sweep_micro_bags({MINT: 5.0}, 80.0))
    assert MINT in t.micro_bags and t.micro_bags[MINT]["peak"] == 5.0
    day0 = t.day_realized_usd
    run(t._sweep_micro_bags({MINT: 2.9}, 80.0))     # 42% off peak
    assert MINT not in t.micro_bags
    assert t.day_realized_usd > day0                # bag banked green


def test_no_bag_on_rug_exits_or_big_pools(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    # EVERY rug-class reason keeps nothing — the audit found warden-rug and
    # rug-risk exits trailing 12% bags of rugging coins
    from memehound.trader import RUG_EXIT_REASONS
    assert {"dev-sold", "liquidity-rug", "dead-token",
            "warden-rug", "rug-risk"} <= set(RUG_EXIT_REASONS)
    for i, why in enumerate(sorted(RUG_EXIT_REASONS)):
        m = f"R{i}" + MINT[2:]
        run(t.open(micro_tok(mint=m), 0.1, "copy:LEAD", "LEAD", 80.0))
        run(t.close(m, 0.5, why, 80.0, force=True))
        assert m not in t.micro_bags, why           # rug reflex keeps nothing

    m2 = "M2" + MINT[2:]
    run(t.open(micro_tok(mint=m2, liq=80_000), 0.1, "copy:LEAD", "L", 80.0))
    run(t.close(m2, 2.0, "trailing-stop", 80.0))
    assert m2 not in t.micro_bags                   # big pool: old behavior


def test_verified_no_route_for_24h_books_dead_at_zero(cfg):
    """A bag whose SELL ROUTE has been verifiably gone for 24h is dead:
    book at 0 (reaper semantics), never at the last print — a rugged
    coin's stale pre-rug price must not become its exit fill."""
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    bag = t.micro_bags[MINT]
    now = time.time()
    bag["last_px_t"] = now - 25 * 3600              # priceless for 25h
    bag["route"] = "dead"                           # and the ROUTER agrees:
    bag["no_route_since"] = now - 25 * 3600         # no route that whole time
    bag["probe_t"] = now - 60                       # verdict checked a min ago
    day0 = t.day_realized_usd
    run(t._sweep_micro_bags({}, 80.0))              # no print this pass either
    assert MINT not in t.micro_bags
    booked = t.day_realized_usd - day0
    # full loss of the bag's basis: fill 0, realized = -entry * qty
    assert abs(booked - (-bag["entry_price"] * bag["qty"])) < 1e-9
    # ledger row carries the dead reason at a zero fill
    rows = [r for r in t.recent_close_rows() if r.get("reason") ==
            "micro-bag-dead"]
    assert rows and rows[-1]["price"] == 0.0


def test_closed_bag_cannot_resurrect_or_double_book_after_restart(cfg):
    """_close_micro_bag saves immediately: a restart between the bag close
    and the next periodic save used to reload the bag from disk and book
    its pnl a second time on the next sweep."""
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    assert MINT in t.micro_bags
    run(t._sweep_micro_bags({MINT: 5.0}, 80.0))
    run(t._sweep_micro_bags({MINT: 2.9}, 80.0))     # 42% off peak: close
    assert MINT not in t.micro_bags
    day_after_close = t.day_realized_usd
    # restart straight off disk (no save() call here — the close itself
    # must have persisted)
    t2 = Trader(arm(cfg), cfg.data_dir)
    assert MINT not in t2.micro_bags                # bag did not resurrect
    assert abs(t2.day_realized_usd - day_after_close) < 1e-9
    run(t2._sweep_micro_bags({MINT: 2.9}, 80.0))    # nothing left to book
    assert abs(t2.day_realized_usd - day_after_close) < 1e-9


def test_bags_survive_restart(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(MINT, 2.0, "max-hold", 80.0))
    t.save()
    t2 = Trader(arm(cfg), cfg.data_dir)
    assert MINT in t2.micro_bags


def test_bag_pnl_visible_without_ledger_and_survives_restart(cfg):
    """Closed bags live in neither positions nor closed — bag_realized_total
    keeps their money visible in pnl_summary's retained fallback (no ledger
    read) and it persists across restarts."""
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    run(t._sweep_micro_bags({MINT: 5.0}, 80.0))
    t._ledger_realized_totals = lambda: None        # retained fallback only
    base = t.pnl_summary({})["realized_usd"]
    run(t._sweep_micro_bags({MINT: 2.9}, 80.0))     # bag closes green
    bag_pnl = t.bag_realized_total
    assert bag_pnl > 0
    assert abs(t.pnl_summary({})["realized_usd"]
               - round(base + bag_pnl, 2)) < 0.05
    # accumulator survives a restart
    t2 = Trader(arm(cfg), cfg.data_dir)
    assert abs(t2.bag_realized_total - bag_pnl) < 1e-9


def _ghost(cfg, tmp_path):
    cfg._d.setdefault("ghost", {})["enabled"] = True
    cfg._d["ghost"]["stage_ladder"] = True
    from memehound.ghost import Ghost
    return Ghost(cfg, cfg.data_dir)


def test_ghost_stage_policy_micro_only(cfg, tmp_path):
    g = _ghost(cfg, tmp_path)
    g.on_open("MICRO1", "MIC", 1.0, 10.0, entry_liq=10_000)
    g.on_open("BIGGY1", "BIG", 1.0, 10.0, entry_liq=90_000)
    assert g.pos["MICRO1"]["policy"] == "stage"
    assert g.pos["BIGGY1"]["policy"] != "stage"


def test_ghost_stage_cycle_writes_exactly_one_final_row(cfg, tmp_path):
    """The cumulative pnl trail (stage-trail-close -> stage-bag-close)
    double-counts if summed naively; final=True marks exactly the one
    terminal row per position lifetime."""
    import json as _json
    import os as _os

    _os.makedirs(cfg.data_dir, exist_ok=True)
    g = _ghost(cfg, tmp_path)
    g.on_open("F1", "F", 1.0, 10.0, entry_liq=10_000)
    g.on_price("F1", 2.6)                           # bank1
    g.on_price("F1", 4.1)                           # bank2
    g.on_price("F1", 2.0)                           # trail -> moonbag
    g.on_price("F1", 5.0)                           # bag peak
    g.on_price("F1", 2.9)                           # bag close (terminal)
    assert g.pos["F1"]["state"] == "closed"
    rows = [_json.loads(ln) for ln in
            open(_os.path.join(cfg.data_dir, "ghost-ledger.jsonl"))]
    rows = [r for r in rows if r["mint"] == "F1"]
    finals = [r for r in rows if r.get("final")]
    assert len(finals) == 1
    assert finals[0]["ev"] == "stage-bag-close"
    # the non-final cumulative trail row still exists, pnl untouched
    assert any(r["ev"] == "stage-trail-close" and not r.get("final")
               for r in rows)


def test_ghost_stage_stop_and_rungs(cfg, tmp_path):
    g = _ghost(cfg, tmp_path)
    g.on_open("S1", "S", 1.0, 10.0, entry_liq=10_000)
    g.on_price("S1", 0.79)                          # -21%: stage stop
    assert g.pos["S1"]["state"] == "closed"
    assert abs(g.pos["S1"]["banked"] - 7.9) < 0.01

    g.on_open("S2", "S", 1.0, 10.0, entry_liq=10_000)
    g.on_price("S2", 2.6)                           # +160%: bank quarter
    p = g.pos["S2"]
    assert p["sb1"] and abs(p["banked"] - 10 * 0.25 * 2.6) < 0.01
    g.on_price("S2", 4.1)                           # +310%: bank half of rest
    assert p["sb2"]
    g.on_price("S2", 2.0)                           # 51% off peak: trail
    assert p["state"] == "moonbag"
    assert p["tokens"] > 0                          # the 12% bag rides
    g.on_price("S2", 5.0)                           # bag peak up
    g.on_price("S2", 2.9)                           # 42% off bag peak
    assert p["state"] == "closed"
    assert p["banked"] > 10.0                       # whole ride was green


# ------------------------------------------------- bag route-probe (money)
# The 2026-08-05 money-path bug: Jupiter's batch `/price/v3` does not index
# most micro-caps, so bags went dark and the 24h rule booked LIVE, sellable
# coins at ZERO. Measured on the book that day: price/v3 returned nothing
# for all 26 dark bags ($242 of $433 at mark) while jup_quote routed a sell
# for every one. 50 of 89 already-zeroed bags still routed a sell.

SOL = 80.0


def _lamports(usd_px: float, raw: int, dec: int = 6) -> str:
    """What a router would quote for `raw` units of a token worth usd_px."""
    return str(int(usd_px * (raw / 10 ** dec) / SOL * 1e9))


class _Quotes:
    """Stand-in Jupiter router: mint -> USD price, or absent for no route."""

    def __init__(self, table, control=True):
        self.table, self.control, self.calls = table, control, []

    async def __call__(self, in_mint, out_mint, raw, slippage_bps=250,
                       *, outcome=None):
        if in_mint.startswith("So1111"):            # the control probe
            if outcome is not None:
                outcome["kind"] = "ok" if self.control else "server_error"
            return {"outAmount": "1"} if self.control else None
        self.calls.append((in_mint, raw))
        px = self.table.get(in_mint)
        # absence models a GENUINE no-route (Jupiter answered), not a failure
        if outcome is not None:
            outcome["kind"] = "ok" if px else "no_route"
        return {"outAmount": _lamports(px, raw)} if px else None


def _routed(monkeypatch, table, control=True):
    q = _Quotes(table, control)
    monkeypatch.setattr("memehound.trader.S.jup_quote", q)
    return q


def _bagged(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    return t


async def _bagged_async(cfg):
    t = Trader(arm(cfg), cfg.data_dir)
    await t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0)
    await t.close(MINT, 2.0, "trailing-stop", 80.0)
    return t


def test_every_bag_the_feeds_missed_gets_a_price_attempt(cfg, monkeypatch):
    """The whole bug in one line: the batch price API skipped these mints,
    so nobody ever asked whether the coin was alive."""
    t = _bagged(cfg)
    mints = [MINT]
    for i in range(4):                              # five bags, none priced
        m = f"Q{i}" + MINT[2:]
        run(t.open(micro_tok(mint=m), 0.1, "copy:LEAD", "LEAD", 80.0))
        run(t.close(m, 2.0, "trailing-stop", 80.0))
        mints.append(m)
    q = _routed(monkeypatch, {m: 2.0 for m in mints})
    out = run(t._fill_bag_prices({}, SOL))
    assert set(out) == set(mints)                   # every bag got a price
    assert all(out[m] > 0 for m in mints)
    assert {m for m, _raw in q.calls} == set(mints)


def test_a_bag_the_router_still_quotes_is_never_zeroed(cfg, monkeypatch):
    """AFAO on the live book: $77 at mark, 21h without a price print, and
    Jupiter routed a sell the whole time. The old rule was 3h from booking
    it at -100%."""
    t = _bagged(cfg)
    bag = t.micro_bags[MINT]
    now = time.time()
    bag["last_px_t"] = now - 30 * 3600              # silent for 30h
    _routed(monkeypatch, {MINT: 2.0})               # but the route is fine
    run(t.refresh({}, {}, SOL))
    assert MINT in t.micro_bags                     # not written off
    assert t.micro_bags[MINT]["route"] == "alive"
    assert t.micro_bags[MINT]["last_px_t"] >= now   # and freshly marked
    assert "no_route_since" not in t.micro_bags[MINT]


def test_a_price_absent_bag_needs_a_verified_no_route_before_the_clock_runs(
        cfg, monkeypatch):
    t = _bagged(cfg)
    t.micro_bags[MINT]["last_px_t"] = time.time() - 40 * 3600
    _routed(monkeypatch, {})                        # no route, Jupiter up
    run(t.refresh({}, {}, SOL))
    bag = t.micro_bags[MINT]
    assert MINT in t.micro_bags                     # clock STARTS, not fires
    assert bag["route"] == "dead" and bag["no_route_since"] > 0
    # 24h of verified no-route later, it books at zero
    bag["no_route_since"] -= 25 * 3600
    day0 = t.day_realized_usd
    run(t._sweep_micro_bags({}, SOL))
    assert MINT not in t.micro_bags
    assert t.day_realized_usd < day0                # booked the full basis


def test_a_jupiter_outage_never_advances_the_write_off_clock(
        cfg, monkeypatch):
    """"unknown" is not "dead". A feed outage must never book -100%."""
    t = _bagged(cfg)
    now = time.time()
    t.micro_bags[MINT].update(route="dead", no_route_since=now - 40 * 3600,
                              probe_t=0.0)
    _routed(monkeypatch, {}, control=False)         # Jupiter itself is down
    run(t.refresh({}, {}, SOL))
    assert MINT in t.micro_bags
    assert t.micro_bags[MINT]["route"] == "unknown"
    assert "no_route_since" not in t.micro_bags[MINT]   # clock reset, honest


def test_a_stale_no_route_verdict_cannot_zero_a_bag_by_itself(cfg):
    """The verdict must be FRESH as well as old: a `dead` stamp from before
    a long outage is not evidence about today."""
    t = _bagged(cfg)
    now = time.time()
    t.micro_bags[MINT].update(route="dead", no_route_since=now - 40 * 3600,
                              probe_t=now - 10 * 3600)   # checked 10h ago
    run(t._sweep_micro_bags({}, SOL))
    assert MINT in t.micro_bags


def test_the_probe_steps_down_until_a_thin_pool_can_answer(cfg, monkeypatch):
    """A pool too thin to eat the whole bag is not a dead coin. The probe
    walks down the stack instead of taking the first "no" as a verdict."""
    t = _bagged(cfg)
    bag = t.micro_bags[MINT]
    full = int(bag["qty"] * 10 ** 6)
    calls = []

    async def thin(in_mint, out_mint, raw, slippage_bps=250, *, outcome=None):
        if in_mint.startswith("So1111"):
            if outcome is not None:
                outcome["kind"] = "ok"
            return {"outAmount": "1"}
        calls.append(raw)
        if raw >= full:                             # the pool cannot take it
            if outcome is not None:
                outcome["kind"] = "no_route"
            return None
        if outcome is not None:
            outcome["kind"] = "ok"
        return {"outAmount": _lamports(2.0, raw)}

    monkeypatch.setattr("memehound.trader.S.jup_quote", thin)
    verdict, px = run(t._bag_route_price(bag, SOL))
    assert verdict == "alive" and 1.9 < px < 2.1
    assert calls[0] == full and calls[-1] < full    # tried full first


def test_the_probe_takes_the_largest_size_that_routes(cfg, monkeypatch):
    """The first rung that answers wins, so the mark is the biggest fill
    the pool will really give — not a dust-slice price that overstates."""
    t = _bagged(cfg)
    q = _routed(monkeypatch, {MINT: 2.0})
    verdict, px = run(t._bag_route_price(t.micro_bags[MINT], SOL))
    assert verdict == "alive" and 1.9 < px < 2.1
    assert len(q.calls) == 1                        # full stack answered


def test_the_probe_never_sizes_itself_by_the_stale_price_it_replaces(
        cfg, monkeypatch):
    """The 2026-08-05 near-miss: sizing the slice by `last_px` turned a
    99%-collapsed coin's probe into dust, and 20 live coins came back
    `no-route` — the probe leaning on the very number it exists to
    replace. Rungs are fractions of the STACK; a wildly stale last_px
    must not change a single quote."""
    t = _bagged(cfg)
    bag = t.micro_bags[MINT]
    q = _routed(monkeypatch, {MINT: 0.001})         # coin collapsed 99.9%
    bag["last_px"] = 5_000.0                        # mark is absurdly stale
    run(t._bag_route_price(bag, SOL))
    sized_by_stale = [raw for _m, raw in q.calls]
    q.calls.clear()
    bag["last_px"] = 0.0                            # no mark at all
    run(t._bag_route_price(bag, SOL))
    assert [raw for _m, raw in q.calls] == sized_by_stale
    assert sized_by_stale[0] == int(bag["qty"] * 10 ** 6)


def test_the_probe_is_rationed_and_rotates_so_no_bag_starves(
        cfg, monkeypatch):
    t = Trader(arm(cfg), cfg.data_dir)
    mints = []
    for i in range(6):
        m = f"S{i}" + MINT[2:]
        run(t.open(micro_tok(mint=m), 0.1, "copy:LEAD", "LEAD", 80.0))
        run(t.close(m, 2.0, "trailing-stop", 80.0))
        mints.append(m)
    cfg._d["exits"]["bag_probe_max_per_scan"] = 2
    q = _routed(monkeypatch, {m: 2.0 for m in mints})
    seen = set()
    for _ in range(3):                              # three cycles, 2 each
        run(t._fill_bag_prices({}, SOL))
        seen |= {m for m, _raw in q.calls}
    assert seen == set(mints)                       # everyone got a turn
    # and a bag just probed is not re-probed inside the interval
    n = len(q.calls)
    run(t._fill_bag_prices({}, SOL))
    assert len(q.calls) == n


def test_bag_probe_checkpoints_each_complete_verdict_before_next_probe(
        cfg, monkeypatch):
    t = _bagged(cfg)
    second = "NEXT" + MINT[4:]
    run(t.open(micro_tok(mint=second), 0.1, "copy:LEAD", "LEAD", SOL))
    run(t.close(second, 2.0, "trailing-stop", SOL))
    events = []

    async def route_price(bag, _sol_price):
        events.append(("probe", bag["mint"]))
        return "dead", 0.0

    def record_verdict(bag, _verdict, _price):
        events.append(("verdict", bag["mint"]))

    def save_state():
        events.append(("save", None))

    monkeypatch.setattr(t, "_bag_route_price", route_price)
    monkeypatch.setattr(t, "_record_route_verdict", record_verdict)
    monkeypatch.setattr(t, "_save_state", save_state)

    run(t._fill_bag_prices({}, SOL))

    assert events == [
        ("probe", MINT), ("verdict", MINT), ("save", None),
        ("probe", second), ("verdict", second), ("save", None),
    ]


def test_bag_probe_save_failure_retries_same_bag_before_later_bag(
        cfg, monkeypatch):
    t = _bagged(cfg)
    second = "NEXT" + MINT[4:]
    run(t.open(micro_tok(mint=second), 0.1, "copy:LEAD", "LEAD", SOL))
    run(t.close(second, 2.0, "trailing-stop", SOL))
    first = t.micro_bags[MINT]
    first.pop("probe_t", None)
    first["route"] = "dead"
    first["no_route_since"] = 2.0
    first["last_px"] = 1.5
    first.pop("last_px_t", None)
    before = dict(first)
    t.save()
    probes = []

    async def route_price(bag, _sol_price):
        probes.append(bag["mint"])
        return "alive", 3.0

    real_replace = os.replace
    failed = False

    def fail_first_replace(src, dst):
        nonlocal failed
        if not failed and dst.endswith("trader_state.json"):
            failed = True
            raise OSError("injected atomic-save failure")
        return real_replace(src, dst)

    monkeypatch.setattr(t, "_bag_route_price", route_price)
    monkeypatch.setattr("memehound.trader.os.replace", fail_first_replace)

    with pytest.raises(OSError, match="injected atomic-save failure"):
        run(t._fill_bag_prices({}, SOL))

    assert first == before
    with open(os.path.join(cfg.data_dir, "trader_state.json"),
              encoding="utf-8") as f:
        assert json.load(f)["micro_bags"][MINT] == before

    run(t._fill_bag_prices({}, SOL))

    assert probes == [MINT, MINT, second]


def test_bag_probe_cancellation_preserves_prior_verdict_state(cfg, monkeypatch):
    t = _bagged(cfg)
    bag = t.micro_bags[MINT]
    bag.update(probe_t=1.0, route="dead", no_route_since=2.0)

    async def cancelled(_bag, _sol_price):
        raise asyncio.CancelledError

    monkeypatch.setattr(t, "_bag_route_price", cancelled)

    with pytest.raises(asyncio.CancelledError):
        run(t._fill_bag_prices({}, SOL))

    assert bag["probe_t"] == 1.0
    assert bag["route"] == "dead"
    assert bag["no_route_since"] == 2.0


@pytest.mark.parametrize("cancelled_rung", range(len(BAG_PROBE_FRACS)))
def test_worker_timeout_at_each_bag_ladder_await_preserves_verdict_and_runs_latest(
        cfg, monkeypatch, cancelled_rung):
    async def scenario():
        t = await _bagged_async(cfg)
        bag = t.micro_bags[MINT]
        bag.update(probe_t=1.0, route="dead", no_route_since=2.0)
        before = dict(bag)
        entered = asyncio.Event()
        latest_started = asyncio.Event()
        quote_calls = 0

        async def quote(in_mint, _out_mint, _raw, _slippage_bps=250,
                        *, outcome=None, **_kwargs):
            nonlocal quote_calls
            if in_mint.startswith("So1111"):
                return {"outAmount": "1"}
            rung = quote_calls
            quote_calls += 1
            if rung == cancelled_rung:
                entered.set()
                await asyncio.Event().wait()
            if outcome is not None:
                outcome["kind"] = "no_route"
            return None

        monkeypatch.setattr("memehound.trader.S.jup_quote", quote)

        async def run_one(item):
            if item.epoch == 1:
                await t._fill_bag_prices({}, SOL)
            else:
                latest_started.set()

        worker = LatestMaintenanceWorker(run_one, timeout_s=0.03)
        stop = asyncio.Event()
        worker_task = asyncio.create_task(worker.run(stop))
        worker.offer(_maintenance_epoch(1))
        await asyncio.wait_for(entered.wait(), timeout=1)
        worker.offer(_maintenance_epoch(2))
        await asyncio.wait_for(latest_started.wait(), timeout=1)
        await asyncio.sleep(0)

        assert bag == before
        assert worker.timeouts == 1
        assert worker.active_epoch is None
        assert worker.pending_epoch is None
        assert worker.max_active == 1

        stop.set()
        await worker_task

    asyncio.run(scenario())


def test_worker_timeout_during_position_exit_quote_keeps_position_and_runs_latest(
        cfg, monkeypatch):
    async def scenario():
        t = Trader(cfg, cfg.data_dir)
        tok = micro_tok(liq=80_000)
        assert await t.open(tok, 0.1, "copy:LEAD", "LEAD", SOL)
        t.cfg._d["exits"]["route_stop"] = False
        t.cfg._d["exits"]["conviction"] = False
        position_before = t.positions[MINT]
        close_rows_before = len(t.recent_close_rows())
        entered = asyncio.Event()
        latest_started = asyncio.Event()

        async def blocked_exit(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(t, "_paper_exit_quote", blocked_exit)

        async def run_one(item):
            if item.epoch == 1:
                await t.refresh({MINT: 0.5}, {MINT: tok}, SOL)
            else:
                latest_started.set()

        worker = LatestMaintenanceWorker(run_one, timeout_s=0.03)
        stop = asyncio.Event()
        worker_task = asyncio.create_task(worker.run(stop))
        worker.offer(_maintenance_epoch(1))
        await asyncio.wait_for(entered.wait(), timeout=1)
        worker.offer(_maintenance_epoch(2))
        await asyncio.wait_for(latest_started.wait(), timeout=1)
        await asyncio.sleep(0)

        assert t.positions[MINT] is position_before
        assert len(t.recent_close_rows()) == close_rows_before
        assert worker.timeouts == 1
        assert worker.active_epoch is None
        assert worker.pending_epoch is None

        stop.set()
        await worker_task

    asyncio.run(scenario())


def test_worker_save_error_rolls_back_bag_checkpoint_and_runs_latest(
        cfg, monkeypatch):
    async def scenario():
        t = await _bagged_async(cfg)
        bag = t.micro_bags[MINT]
        bag.update(probe_t=1.0, route="dead", no_route_since=2.0)
        before = dict(bag)
        route_entered = asyncio.Event()
        release_route = asyncio.Event()
        latest_started = asyncio.Event()
        fail_save = True

        async def route_price(_bag, _sol_price):
            route_entered.set()
            await release_route.wait()
            return "alive", 3.0

        real_save_state = t._save_state

        def save_state():
            nonlocal fail_save
            if fail_save:
                fail_save = False
                raise OSError("injected save boundary")
            real_save_state()

        monkeypatch.setattr(t, "_bag_route_price", route_price)
        monkeypatch.setattr(t, "_save_state", save_state)

        async def run_one(item):
            if item.epoch == 1:
                await t._fill_bag_prices({}, SOL)
            else:
                assert bag == before
                latest_started.set()

        worker = LatestMaintenanceWorker(run_one, timeout_s=1)
        stop = asyncio.Event()
        worker_task = asyncio.create_task(worker.run(stop))
        worker.offer(_maintenance_epoch(1))
        await route_entered.wait()
        worker.offer(_maintenance_epoch(2))
        release_route.set()
        await asyncio.wait_for(latest_started.wait(), timeout=1)
        await asyncio.sleep(0)

        assert bag == before
        assert worker.errors == 1
        assert worker.active_epoch is None
        assert worker.pending_epoch is None

        stop.set()
        await worker_task

    asyncio.run(scenario())


def test_bag_checkpoint_does_not_call_unrelated_sidecar_save(
        cfg, monkeypatch):
    async def scenario():
        t = await _bagged_async(cfg)
        bag = t.micro_bags[MINT]
        bag.update(probe_t=1.0, route="dead", no_route_since=2.0)
        before = dict(bag)
        t.save()
        route_entered = asyncio.Event()
        release_route = asyncio.Event()
        latest_started = asyncio.Event()
        sidecar_calls = 0

        async def route_price(_bag, _sol_price):
            route_entered.set()
            await release_route.wait()
            return "alive", 3.0

        def sidecar_save():
            nonlocal sidecar_calls
            sidecar_calls += 1
            raise OSError("unrelated sidecar unavailable")

        monkeypatch.setattr(t, "_bag_route_price", route_price)
        monkeypatch.setattr(t.insiderflow, "save", sidecar_save)

        async def run_one(item):
            if item.epoch == 1:
                await t._fill_bag_prices({}, SOL)
            else:
                latest_started.set()

        worker = LatestMaintenanceWorker(run_one, timeout_s=1)
        stop = asyncio.Event()
        worker_task = asyncio.create_task(worker.run(stop))
        worker.offer(_maintenance_epoch(1))
        await route_entered.wait()
        worker.offer(_maintenance_epoch(2))
        release_route.set()
        await asyncio.wait_for(latest_started.wait(), timeout=1)
        await asyncio.sleep(0)

        with open(os.path.join(cfg.data_dir, "trader_state.json"),
                  encoding="utf-8") as state_file:
            disk_bag = json.load(state_file)["micro_bags"][MINT]
        assert bag["route"] == "alive"
        assert "no_route_since" not in bag
        assert disk_bag == bag
        restarted = Trader(cfg, cfg.data_dir)
        assert restarted.micro_bags[MINT] == bag
        assert sidecar_calls == 0
        assert worker.errors == 0

        stop.set()
        await worker_task

    asyncio.run(scenario())


def _maintenance_epoch(epoch):
    return MaintenanceSnapshot.build(
        epoch=epoch, created_at=float(epoch), sol_price=SOL,
        prices={}, tokens={})


def test_the_probe_skips_bags_the_feeds_already_priced(cfg, monkeypatch):
    """No new API cost where a batch price already exists."""
    t = _bagged(cfg)
    q = _routed(monkeypatch, {MINT: 2.0})
    out = run(t._fill_bag_prices({MINT: 3.0}, SOL))
    assert q.calls == [] and out[MINT] == 3.0


def test_a_routed_price_still_rides_the_trail(cfg, monkeypatch):
    """The recovered price is a real mark: it feeds the trail rule, so a
    bag that fell 40% off its peak while dark gets SOLD, not held blind."""
    t = _bagged(cfg)
    t.micro_bags[MINT]["peak"] = 10.0               # rode up, then went dark
    _routed(monkeypatch, {MINT: 2.0})               # 80% off peak
    day0 = t.day_realized_usd
    run(t.refresh({}, {}, SOL))
    assert MINT not in t.micro_bags                 # trail-closed on the mark
    rows = [r for r in t.recent_close_rows()
            if r.get("reason") == "micro-bag-trail"]
    assert rows and rows[-1]["price"] > 0           # banked, not zeroed
    assert t.day_realized_usd != day0


def test_bag_prices_reach_the_file_the_viewer_polls(cfg, monkeypatch):
    """Plumbing: the viewer's bags page reads trader_state.json (see
    app._PassiveTraderCache._FILES). The daemon's sweep writes the routed
    mark onto the bag and saves, so no extra file or fetch is needed."""
    import json
    import os

    t = _bagged(cfg)
    t.micro_bags[MINT]["last_px_t"] = time.time() - 30 * 3600
    _routed(monkeypatch, {MINT: 2.0})
    run(t.refresh({}, {}, SOL))
    t.save()
    with open(os.path.join(cfg.data_dir, "trader_state.json"),
              encoding="utf-8") as f:
        bag = json.load(f)["micro_bags"][MINT]
    assert bag["last_px"] > 0
    assert time.time() - bag["last_px_t"] < 60      # a LIVE mark, not stale
    assert bag["route"] == "alive"


# ---- creation OFF (owner 2026-08-14, TEST 5 08-13: 1,200 bag closes net
# -$310.15, close win rate +6.9pts without them). micro_bag_liq_max 0 stops
# NEW bags only; every pre-existing bag keeps its trail/dead management. ----

def _sweep(t, prices, sol_price):
    """Version-agnostic sweep: sync today, tolerant of an async refactor."""
    r = t._sweep_micro_bags(prices, sol_price)
    if asyncio.iscoroutine(r):
        run(r)


def test_liq_max_zero_keeps_no_new_bag_and_books_the_full_close(cfg):
    # pure defaults: micro_bag_liq_max 0 == the deployed value since 08-14
    t = Trader(cfg, cfg.data_dir)                   # no arm()
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    qty0 = t.positions[MINT].qty
    entry = t.positions[MINT].entry_price
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    assert MINT not in t.positions
    assert MINT not in t.micro_bags                 # nothing withheld
    closed = t.closed[-1]
    full = (2.0 * (1 - t.cfg.copy.sim_haircut_pct / 100) - entry) * qty0
    assert abs(closed.realized_usd - full) < 0.01   # 100% of the close booked


def test_existing_bags_still_managed_after_creation_turned_off(cfg):
    # a bag born while the knob was on...
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    t.save()
    assert MINT in t.micro_bags
    # ...survives the restart that turns creation off (the 08-14 deploy)
    cfg._d["exits"]["micro_bag_liq_max"] = 0
    t2 = Trader(cfg, cfg.data_dir)
    assert MINT in t2.micro_bags        # not orphaned, not force-closed
    # the sweep still trails it to its natural close
    _sweep(t2, {MINT: 5.0}, 80.0)
    assert t2.micro_bags[MINT]["peak"] == 5.0
    day0 = t2.day_realized_usd
    _sweep(t2, {MINT: 2.9}, 80.0)                   # 42% off peak
    assert MINT not in t2.micro_bags
    assert t2.day_realized_usd > day0               # banked, not dropped
    # ...while a NEW micro-cap full close on the same book keeps nothing
    m2 = "N2" + MINT[2:]
    run(t2.open(micro_tok(mint=m2), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t2.close(m2, 2.0, "trailing-stop", 80.0))
    assert m2 not in t2.micro_bags
