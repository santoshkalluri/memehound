"""Re-look exit A/B (2026-08-04): the picker was fine, the exit was shit.

The buy-vs-exit study split the lane's loss: 2nd-best coin-picking in the
book, murdered by the standard stop on revival-class shakeouts (94% of the
runner money died at stop-loss). Arm B changes EXACTLY two rules — wide
stop + hard 4h time-box — and everything else stays identical. Assignment
is deterministic by mint hash so replays and restarts agree.
"""
import asyncio
import json
import os
import time

from memehound.models import Token
from memehound.trader import Trader, relook_arm_for


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="RELOOKAB", symbol="RLK", **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=80.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - 3600) * 1000))
    fields.update(over)
    return Token(**fields)


def mint_for_arm(arm: str, base: str = "MINTAB") -> str:
    """Deterministically find a mint whose hash lands on the wanted arm."""
    for i in range(64):
        m = f"{base}{i}"
        if relook_arm_for(m) == arm:
            return m
    raise AssertionError("no mint found for arm " + arm)


def ab_trader(cfg) -> Trader:
    cfg._d["exits"]["relook_ab"] = True
    cfg._d["exits"]["conviction"] = False    # isolate the two changed rules
    return Trader(cfg, cfg.data_dir)


# --------------------------------------------------------- arm assignment

def test_arm_assignment_is_deterministic_and_split():
    arms = [relook_arm_for(f"M{i}") for i in range(400)]
    assert arms == [relook_arm_for(f"M{i}") for i in range(400)]  # stable
    share_b = arms.count("b") / len(arms)
    assert 0.35 < share_b < 0.65             # a real 50/50, not a constant


def test_arm_rides_position_and_only_for_revival_lanes(cfg):
    t = ab_trader(cfg)
    m = mint_for_arm("b")
    run(t.open(tok_(mint=m), 0.06, "re-look:stack", "", 80.0))
    assert t.positions[m].relook_arm == "b"
    m2 = mint_for_arm("a", base="SECLOOK")
    run(t.open(tok_(mint=m2), 0.05, "second-look", "W1", 80.0))
    assert t.positions[m2].relook_arm == "a"       # same contract, same key
    run(t.open(tok_(mint="CONVX"), 0.1, "convergence", "", 80.0))
    assert t.positions["CONVX"].relook_arm == ""   # other lanes untouched


# ------------------------------------------------------------ arm B stop

def test_arm_b_survives_the_old_stop_dies_at_the_wide_one(cfg):
    t = ab_trader(cfg)
    m = mint_for_arm("b")
    tok = tok_(mint=m)
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions[m]
    pos.opened = time.time() - 60            # inside fade grace, under box
    # -37%: past the book stop (-35 default), inside arm B's -40 (audit
    # optimum — the exact zone the wide stop exists to survive)
    run(t._exit_ladder(m, pos, tok, pos.entry_price * 0.63, 80.0, time.time()))
    assert m in t.positions                  # wide stop held
    # -45%: past the wide stop
    run(t._exit_ladder(m, pos, tok, pos.entry_price * 0.55, 80.0, time.time()))
    assert m not in t.positions
    assert t.closed[-1].exit_reason == "stop-loss"


def test_arm_a_keeps_the_book_stop(cfg):
    t = ab_trader(cfg)
    m = mint_for_arm("a")
    tok = tok_(mint=m)
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions[m]
    pos.opened = time.time() - 60
    run(t._exit_ladder(m, pos, tok, pos.entry_price * 0.63, 80.0, time.time()))
    assert m not in t.positions              # control: -37% stops as today
    assert t.closed[-1].exit_reason == "stop-loss"


def test_second_look_arm_b_gets_the_same_contract(cfg):
    t = ab_trader(cfg)
    m = mint_for_arm("b", base="SECLB")
    tok = tok_(mint=m)
    run(t.open(tok, 0.05, "second-look", "W1", 80.0))
    pos = t.positions[m]
    pos.opened = time.time() - 60
    run(t._exit_ladder(m, pos, tok, pos.entry_price * 0.63, 80.0, time.time()))
    assert m in t.positions                  # revival family: wide stop holds


# -------------------------------------------------------- arm B time-box

def test_arm_b_time_box_fires_at_4h_even_with_leader_keep_on(cfg):
    t = ab_trader(cfg)
    cfg._d["exits"]["leader_keep"] = True
    m = mint_for_arm("b")
    tok = tok_(mint=m)
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions[m]
    pos.opened = time.time() - 4.1 * 3600    # past the box, under book 6h
    pos.leader_hands = "diamond"             # the box ignores patience
    pos.ldr_bought = 100.0
    run(t._exit_ladder(m, pos, tok, pos.entry_price * 1.01, 80.0, time.time()))
    assert m not in t.positions
    assert t.closed[-1].exit_reason == "max-hold"


def test_arm_a_keeps_the_book_clock(cfg):
    t = ab_trader(cfg)
    m = mint_for_arm("a")
    tok = tok_(mint=m)
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions[m]
    pos.opened = time.time() - 4.1 * 3600    # book clock is 6h: still held
    run(t._exit_ladder(m, pos, tok, pos.entry_price * 1.01, 80.0, time.time()))
    assert m in t.positions


# --------------------------------------------------- rug reflexes identical

def test_rug_exits_identical_in_both_arms(cfg):
    t = ab_trader(cfg)
    for arm in ("a", "b"):
        m = mint_for_arm(arm, base=f"RUG{arm.upper()}")
        tok = tok_(mint=m)
        run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
        pos = t.positions[m]
        pos.opened = time.time() - 60
        drained = tok_(mint=m, liquidity_usd=1_000)   # pool gone
        run(t._exit_ladder(m, pos, drained, pos.entry_price * 0.90,
                           80.0, time.time()))
        assert m not in t.positions
        assert t.closed[-1].exit_reason == "liquidity-rug"


# ----------------------------------------------------- knobs off = legacy

def test_knobs_off_is_bit_legacy(cfg):
    cfg._d["exits"]["conviction"] = False
    t = Trader(cfg, cfg.data_dir)            # relook_ab defaults False
    run(t.open(tok_(mint="LEGACY"), 0.06, "re-look:stack", "", 80.0))
    pos = t.positions["LEGACY"]
    assert pos.relook_arm == ""              # no arm stamped
    pos.opened = time.time() - 60
    tok = tok_(mint="LEGACY")
    run(t._exit_ladder("LEGACY", pos, tok, pos.entry_price * 0.60,
                       80.0, time.time()))
    assert "LEGACY" not in t.positions       # book stop, exactly as before
    assert not os.path.exists(
        os.path.join(cfg.data_dir, "relook-ab-started.json"))


# ------------------------------------------------- ledger + clock plumbing

def test_ledger_rows_and_clock_file_carry_the_experiment(cfg):
    t = ab_trader(cfg)
    clock = os.path.join(cfg.data_dir, "relook-ab-started.json")
    assert os.path.exists(clock)             # armed at construction
    assert json.load(open(clock))["verdict_days"] == 7
    m = mint_for_arm("b")
    tok = tok_(mint=m)
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions[m]
    pos.opened = time.time() - 60
    run(t._exit_ladder(m, pos, tok, pos.entry_price * 0.45, 80.0, time.time()))
    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "ledger.jsonl"))]
    opens = [r for r in rows if r["kind"] == "open" and r["mint"] == m]
    closes = [r for r in rows if r["kind"] == "close" and r["mint"] == m]
    assert opens and opens[-1]["relook_arm"] == "b"
    assert closes and closes[-1]["relook_arm"] == "b"
