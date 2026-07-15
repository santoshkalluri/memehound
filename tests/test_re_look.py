"""Re-look lane (the 4th trigger) + exploration probes for parked lanes.

Re-look re-enters a green coin the memory book already knows via three
branches (cleaned / survivor / stack), each with a distinct qualifier, all
behind the full safety bar and none behind a regime gate. Exploration probes
let a regime-parked lane take a couple of real samples a day so its gate can
re-arm from outcomes, not only passive marks.
"""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def green_tok(mint="RL", symbol="RUN", age_min=20.0, **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=85.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  tape_organic=60.0, confluence=2, confl="whale+wave",
                  phase="markup", market_cap_usd=200_000,
                  pair_created_ms=int((time.time() - age_min * 60) * 1000))
    fields.update(over)
    return Token(**fields)


# --------------------------------------------------------------- stack branch

def test_stack_branch_enters_on_confluence(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_re_look(green_tok(), 80.0))
    assert "RL" in t.positions
    assert t.positions["RL"].reason == "re-look:stack"


def test_stack_needs_two_families(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_re_look(green_tok(confluence=1, confl="whale"), 80.0))
    assert not t.positions


def test_stack_blocked_by_distribution_phase(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_re_look(green_tok(phase="distribution"), 80.0))
    assert not t.positions


def test_stack_blocked_by_unknown_organic(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_re_look(green_tok(tape_organic=None), 80.0))
    assert not t.positions


def test_stack_blocked_when_too_old(cfg):
    t = Trader(cfg, cfg.data_dir)
    # 10h old, past the 6h stack ceiling — this is the TripleT class
    run(t.maybe_re_look(green_tok(age_min=600.0), 80.0))
    assert not t.positions


# ------------------------------------------------------------- cleaned branch

def test_cleaned_branch_enters_after_authority_reject(cfg):
    t = Trader(cfg, cfg.data_dir)
    # not a stack (only 1 family), but we refused it earlier for authorities
    t._note_authority_reject("RL")
    tok = green_tok(confluence=1, confl="whale")
    run(t.maybe_re_look(tok, 80.0))
    assert t.positions["RL"].reason == "re-look:cleaned"


def test_cleaned_requires_authorities_now_burned(cfg):
    t = Trader(cfg, cfg.data_dir)
    t._note_authority_reject("RL")
    tok = green_tok(confluence=1, confl="whale", mint_renounced=None)
    run(t.maybe_re_look(tok, 80.0))
    assert not t.positions               # still un-renounced: no re-look


# ------------------------------------------------------------ survivor branch

def test_survivor_branch_enters_on_insider_mark(cfg):
    t = Trader(cfg, cfg.data_dir)
    tok = green_tok(confluence=0, confl="")
    t.shadow.marks.append({"mint": "RL", "symbol": "RUN",
                           "kind": "insider-survivor", "t0": time.time(),
                           "p0": 1.0, "p15": None, "p60": None,
                           "p240": None, "f": {}})
    run(t.maybe_re_look(tok, 80.0))
    assert t.positions["RL"].reason == "re-look:survivor"


# ------------------------------------------------------------- gates / caps

def test_re_look_rejects_on_safety(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_re_look(green_tok(safety=10), 80.0))
    assert not t.positions


def test_re_look_disabled_still_marks(cfg):
    cfg.as_dict()["copy"]["re_look_paper"] = False
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_re_look(green_tok(), 80.0))
    assert not t.positions
    assert any(m["kind"] == "re-look" for m in t.shadow.marks)


def test_re_look_daily_cap(cfg):
    cfg.as_dict()["copy"]["re_look_per_day"] = 2
    cfg.as_dict()["copy"]["re_look_max_open"] = 9
    t = Trader(cfg, cfg.data_dir)
    for i in range(4):
        run(t.maybe_re_look(green_tok(mint=f"RL{i}", symbol=f"S{i}"), 80.0))
    assert len([p for p in t.positions if p.startswith("RL")]) == 2
    assert t.relook_count == 2


def test_re_look_concurrency_cap(cfg):
    cfg.as_dict()["copy"]["re_look_per_day"] = 9
    cfg.as_dict()["copy"]["re_look_max_open"] = 2
    t = Trader(cfg, cfg.data_dir)
    for i in range(4):
        run(t.maybe_re_look(green_tok(mint=f"RL{i}", symbol=f"S{i}"), 80.0))
    assert t._re_look_open_count() == 2


def test_re_look_one_per_mint_per_24h(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_re_look(green_tok(), 80.0))
    run(t.close("RL", 2.0, "take-profit-half", 80.0, fraction=1.0))
    # even after the reentry cooldown, the 24h re-look guard holds
    t.recently_closed["RL"] = time.time() - 7200
    run(t.maybe_re_look(green_tok(), 80.0))
    assert "RL" not in t.positions


def test_re_look_counters_survive_restart(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_re_look(green_tok(), 80.0))
    assert t.relook_count == 1
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    assert t2.relook_count == 1
    assert "RL" in t2.relook_last


# ---------------------------------------------------------- exploration probe

def test_explore_probe_fires_and_caps(cfg):
    cfg.as_dict()["copy"]["explore_probes_per_day"] = 2
    t = Trader(cfg, cfg.data_dir)

    async def go():
        r1 = await t._maybe_explore_probe("fresh-green", green_tok(mint="E1"), 80.0)
        r2 = await t._maybe_explore_probe("fresh-green", green_tok(mint="E2"), 80.0)
        r3 = await t._maybe_explore_probe("fresh-green", green_tok(mint="E3"), 80.0)
        return r1, r2, r3
    r1, r2, r3 = run(go())
    assert r1 and r2 and not r3           # third exceeds the daily cap
    assert t.positions["E1"].reason == "fresh-green:explore"
    assert t.explore_counts["fresh-green"] == 2


def test_explore_probe_disabled_at_zero(cfg):
    cfg.as_dict()["copy"]["explore_probes_per_day"] = 0
    t = Trader(cfg, cfg.data_dir)
    took = run(t._maybe_explore_probe("slow-copy", green_tok(mint="E9"), 80.0))
    assert not took
    assert not t.positions


def test_explore_counts_survive_restart(cfg):
    cfg.as_dict()["copy"]["explore_probes_per_day"] = 2
    t = Trader(cfg, cfg.data_dir)
    run(t._maybe_explore_probe("fresh-green", green_tok(mint="E1"), 80.0))
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    assert t2.explore_counts.get("fresh-green") == 1
