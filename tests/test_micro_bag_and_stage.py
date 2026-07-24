"""Micro-bag (real book) + stage-scaled ghost ladder (hybrid A/B),
backtested 2026-07-24, user-approved."""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader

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
    t._sweep_micro_bags({MINT: 5.0}, 80.0)
    assert MINT in t.micro_bags and t.micro_bags[MINT]["peak"] == 5.0
    day0 = t.day_realized_usd
    t._sweep_micro_bags({MINT: 2.9}, 80.0)          # 42% off peak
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


def test_priceless_24h_bag_books_dead_at_zero(cfg):
    """A bag with no print for 24h is a dead route: book at 0 (reaper
    semantics), never at the last print — a rugged coin's stale pre-rug
    price must not become its exit fill."""
    t = Trader(arm(cfg), cfg.data_dir)
    run(t.open(micro_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    run(t.close(MINT, 2.0, "trailing-stop", 80.0))
    bag = t.micro_bags[MINT]
    bag["last_px_t"] = time.time() - 25 * 3600      # priceless for 25h
    day0 = t.day_realized_usd
    t._sweep_micro_bags({}, 80.0)                   # no print this pass either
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
    t._sweep_micro_bags({MINT: 5.0}, 80.0)
    t._sweep_micro_bags({MINT: 2.9}, 80.0)          # 42% off peak: close
    assert MINT not in t.micro_bags
    day_after_close = t.day_realized_usd
    # restart straight off disk (no save() call here — the close itself
    # must have persisted)
    t2 = Trader(arm(cfg), cfg.data_dir)
    assert MINT not in t2.micro_bags                # bag did not resurrect
    assert abs(t2.day_realized_usd - day_after_close) < 1e-9
    t2._sweep_micro_bags({MINT: 2.9}, 80.0)         # nothing left to book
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
    t._sweep_micro_bags({MINT: 5.0}, 80.0)
    t._ledger_realized_totals = lambda: None        # retained fallback only
    base = t.pnl_summary({})["realized_usd"]
    t._sweep_micro_bags({MINT: 2.9}, 80.0)          # bag closes green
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
