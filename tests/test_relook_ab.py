"""Re-look lane exits — the exit A/B GRADUATED (2026-08-12).

The re-look exit A/B (armed 2026-08-04) reached its verdict, read
2026-08-11 READABLE-WITH-CAVEATS: arm A (tight book stop) took 40
stop-outs for -$51.67; arm B closed +$4.30 net with its wide-stop leg
the winner — B-A ~ +$43 on the lane. Graduation: exits.relook_stop_pct
(applied as -abs) is now the stop for EVERY re-look and second-look
entry — exactly the lane the A/B stamped — arm stamp or not. The
experiment is closed: relook_ab is inert (parseable, read by nothing),
no new arm stamps are dealt, no clock file is written, and the arm-B 4h
time-box is dead (6 fires, all second-look, net -$0.85). Historical
relook_arm stamps remain the record and still ride the close rows of
in-flight stamped positions.
"""
import asyncio
import json
import os
import time

from memehound.models import Token
from memehound.trader import Trader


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


def trader_(cfg, **exits) -> Trader:
    cfg._d["exits"]["conviction"] = False    # isolate the stop from judgment
    for k, v in exits.items():
        cfg._d["exits"][k] = v
    return Trader(cfg, cfg.data_dir)


# ------------------------------------------------- the lane-wide -40 stop

def test_re_look_survives_the_book_stop_dies_at_the_lane_stop(cfg):
    t = trader_(cfg)
    tok = tok_(mint="RLWIDE")
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions["RLWIDE"]
    pos.opened = time.time() - 60            # inside fade grace
    # -37%: past the book stop (-35 default), inside the lane's -40 —
    # the exact zone the graduated stop exists to survive
    run(t._exit_ladder("RLWIDE", pos, tok, pos.entry_price * 0.63,
                       80.0, time.time()))
    assert "RLWIDE" in t.positions           # lane stop held
    run(t._exit_ladder("RLWIDE", pos, tok, pos.entry_price * 0.55,
                       80.0, time.time()))
    assert "RLWIDE" not in t.positions       # -45%: past the lane stop
    assert t.closed[-1].exit_reason == "stop-loss"


def test_second_look_rides_the_same_lane_stop(cfg):
    t = trader_(cfg)
    tok = tok_(mint="SECLW")
    run(t.open(tok, 0.05, "second-look", "W1", 80.0))
    pos = t.positions["SECLW"]
    pos.opened = time.time() - 60
    run(t._exit_ladder("SECLW", pos, tok, pos.entry_price * 0.63,
                       80.0, time.time()))
    assert "SECLW" in t.positions            # revival family: same contract
    run(t._exit_ladder("SECLW", pos, tok, pos.entry_price * 0.55,
                       80.0, time.time()))
    assert "SECLW" not in t.positions
    assert t.closed[-1].exit_reason == "stop-loss"


def test_every_other_lane_keeps_the_book_stop(cfg):
    t = trader_(cfg)
    tok = tok_(mint="COPYX")
    run(t.open(tok, 0.06, "copy:W1", "W1", 80.0))
    pos = t.positions["COPYX"]
    pos.opened = time.time() - 60
    run(t._exit_ladder("COPYX", pos, tok, pos.entry_price * 0.63,
                       80.0, time.time()))
    assert "COPYX" not in t.positions        # -37% stops as today
    assert t.closed[-1].exit_reason == "stop-loss"


def test_the_knob_moves_the_lane_stop(cfg):
    t = trader_(cfg, relook_stop_pct=60)
    tok = tok_(mint="RLKNOB")
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions["RLKNOB"]
    pos.opened = time.time() - 60
    run(t._exit_ladder("RLKNOB", pos, tok, pos.entry_price * 0.45,
                       80.0, time.time()))
    assert "RLKNOB" in t.positions           # -55% inside a -60 stop
    run(t._exit_ladder("RLKNOB", pos, tok, pos.entry_price * 0.35,
                       80.0, time.time()))
    assert "RLKNOB" not in t.positions
    assert t.closed[-1].exit_reason == "stop-loss"


# ---------------------------------------------------- the experiment ended

def test_no_new_arm_stamps_even_with_the_old_flag_on(cfg):
    t = trader_(cfg, relook_ab=True)         # inert: parseable, read by nothing
    run(t.open(tok_(mint="NOSTAMP"), 0.06, "re-look:stack", "", 80.0))
    assert t.positions["NOSTAMP"].relook_arm == ""
    assert not os.path.exists(
        os.path.join(cfg.data_dir, "relook-ab-started.json"))  # clock dead
    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "ledger.jsonl"))]
    opens = [r for r in rows if r["kind"] == "open"
             and r["mint"] == "NOSTAMP"]
    assert opens and "relook_arm" not in opens[-1]


def test_time_box_is_dead_even_for_an_old_arm_b_stamp(cfg):
    t = trader_(cfg, relook_ab=True, max_hold_min=360)
    tok = tok_(mint="RLBOX")
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions["RLBOX"]
    assert pos.relook_arm == ""              # the A/B deals no arms anymore
    pos.relook_arm = "b"                     # in-flight from before deploy
    pos.opened = time.time() - 4.1 * 3600    # past the dead 4h box,
    run(t._exit_ladder("RLBOX", pos, tok,   # under the book clock
                       pos.entry_price * 1.01, 80.0, time.time()))
    assert "RLBOX" in t.positions            # leaves on evidence, not boxes


def test_in_flight_stamp_still_rides_the_close_row(cfg):
    t = trader_(cfg)
    tok = tok_(mint="RLREC")
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions["RLREC"]
    pos.relook_arm = "b"                     # opened under the experiment
    pos.opened = time.time() - 60
    run(t._exit_ladder("RLREC", pos, tok, pos.entry_price * 0.45,
                       80.0, time.time()))
    assert "RLREC" not in t.positions
    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "ledger.jsonl"))]
    closes = [r for r in rows if r["kind"] == "close"
              and r["mint"] == "RLREC"]
    assert closes and closes[-1]["relook_arm"] == "b"  # the record survives


# --------------------------------------------------- rug reflexes untouched

def test_rug_exit_keeps_authority_over_the_wide_stop(cfg):
    t = trader_(cfg)
    tok = tok_(mint="RLRUG")
    run(t.open(tok, 0.06, "re-look:stack", "", 80.0))
    pos = t.positions["RLRUG"]
    pos.opened = time.time() - 60
    drained = tok_(mint="RLRUG", liquidity_usd=1_000)   # pool gone
    run(t._exit_ladder("RLRUG", pos, drained, pos.entry_price * 0.90,
                       80.0, time.time()))
    assert "RLRUG" not in t.positions
    assert t.closed[-1].exit_reason == "liquidity-rug"
