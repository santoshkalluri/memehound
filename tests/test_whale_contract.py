"""The two-contract exit system (2026-08-05): NORMAL vs WHALE, paper A/B.

Basis: the mooner composite is a real classifier (score 4 = 36.5% >=5x,
n=9,708) but every blanket actuator failed; the third-strike backtest's
closing law demanded a strength-conditioned trigger. This is that trigger:
promotion only while the score is lit AND the price is above our booked
entry, dealt 50/50 by mint hash into whale (W) vs control (C). The whale
contract changes exactly three things — leader exits take half (diamond
leaders keep full authority), the stop floor ratchets to entry after 2x,
and the post-rungs remainder trails wide. Everything else, and both the
rug-class exits and the route stop, are bit-identical in both contracts.
"""
import asyncio
import json
import os
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader, whale_arm_for


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def tok_(mint="WHALEAB", symbol="WHL", **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=80.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - 3600) * 1000))
    fields.update(over)
    return Token(**fields)


def hi_tok(mint, **over):
    """A token whose live mooner FULL score reads 4 (confl2 + quiet-accum
    + pile + band) — at the deploy bar, from real Token fields alone."""
    return tok_(mint=mint, confluence=2, phase="quiet-accum",
                large_buyers=3, fdv=50_000, **over)


def lo_tok(mint, **over):
    """Score 1 (band only via the liq fallback): below every bar."""
    return tok_(mint=mint, **over)


def mint_for_arm(arm: str, base: str = "WMINT") -> str:
    for i in range(64):
        m = f"{base}{i}"
        if whale_arm_for(m) == arm:
            return m
    raise AssertionError("no mint found for arm " + arm)


def whale_trader(cfg, **exits) -> Trader:
    cfg._d["exits"]["whale_contract"] = True
    cfg._d["exits"]["conviction"] = False    # isolate the three deltas
    cfg._d["exits"].update(exits)
    return Trader(cfg, cfg.data_dir)


def tick(t, m, tok, mult):
    pos = t.positions[m]
    run(t._exit_ladder(m, pos, tok, pos.entry_price * mult, 80.0,
                       time.time()))
    return t.positions.get(m)


def promote(t, m, reason="copy:LDR", leader="LDR"):
    assert run(t.open(hi_tok(m), 0.1, reason, leader, 80.0))
    tick(t, m, hi_tok(m), 1.2)
    return t.positions[m]


def ledger_rows(cfg, kind=None):
    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "ledger.jsonl"))]
    return [r for r in rows if kind is None or r["kind"] == kind]


def sell_ev(m, wallet="LDR"):
    return WalletEvent(wallet=wallet, side="SELL", mint=m,
                       token_amount=1000.0, sol_amount=1.0, sig="s",
                       ts=time.time())


# --------------------------------------------------------- arm assignment

def test_arm_assignment_is_deterministic_and_split():
    arms = [whale_arm_for(f"M{i}") for i in range(400)]
    assert arms == [whale_arm_for(f"M{i}") for i in range(400)]  # stable
    share_w = arms.count("w") / len(arms)
    assert 0.35 < share_w < 0.65             # a real 50/50, not a constant


# -------------------------------------------------------------- promotion

def test_promotion_needs_both_conditions(cfg):
    t = whale_trader(cfg)
    m = mint_for_arm("w")
    assert run(t.open(hi_tok(m), 0.1, "copy:LDR", "LDR", 80.0))
    pos = t.positions[m]
    # score lit but price AT entry: no qualification, no arm
    run(t._exit_ladder(m, pos, hi_tok(m), pos.entry_price, 80.0,
                       time.time()))
    assert pos.contract == "" and pos.whale_arm == ""
    # price above entry but score dark: still nothing
    tick(t, m, lo_tok(m), 1.2)
    assert pos.contract == "" and pos.whale_arm == ""
    # both conditions: promoted, stamped
    tick(t, m, hi_tok(m), 1.2)
    assert pos.contract == "whale"
    assert pos.whale_arm == "w"
    assert pos.whale_score >= 4 and pos.whale_at > 0
    q = ledger_rows(cfg, "whale_qualify")
    f = ledger_rows(cfg, "whale_contract")
    assert q and q[-1]["whale_arm"] == "w" and q[-1]["score"] >= 4
    assert f and f[-1]["to"] == "whale" and f[-1]["why"] == "promotion"


def test_control_arm_qualifies_but_stays_normal(cfg):
    t = whale_trader(cfg, follow_leader_sell="hard")
    m = mint_for_arm("c")
    promote(t, m)
    pos = t.positions[m]
    assert pos.whale_arm == "c"              # qualified, stamped...
    assert pos.contract == ""                # ...but the contract is NORMAL
    # and its exits behave exactly like today: leader sell = full close
    run(t.on_wallet_event(sell_ev(m), 80.0))
    assert m not in t.positions
    row = ledger_rows(cfg, "close")[-1]
    assert row["reason"] == "leader-sold" and row["fraction"] == 1.0
    assert row["whale_arm"] == "c"           # the control is still stamped
    assert row["contract"] == "normal"


# --------------------------------------------------------------- demotion

def test_demotion_on_score_drop_and_on_price_below_entry(cfg):
    t = whale_trader(cfg)
    m = mint_for_arm("w")
    promote(t, m)
    # score reading falls below the bar -> instant demotion
    tick(t, m, lo_tok(m), 1.1)
    pos = t.positions[m]
    assert pos.contract == ""
    assert ledger_rows(cfg, "whale_contract")[-1]["why"] == "score-drop"
    # conditions return -> re-promoted, same arm (dealt once)
    tick(t, m, hi_tok(m), 1.2)
    assert pos.contract == "whale" and pos.whale_arm == "w"
    # price at/below entry (ratchet NOT armed: peak 1.2x) -> demotion,
    # and the book stop (-35 default) governs from here: still open at -5%
    tick(t, m, hi_tok(m), 0.95)
    assert pos.contract == ""
    assert m in t.positions
    assert ledger_rows(cfg, "whale_contract")[-1]["why"] == "price<=entry"


# ---------------------------------------------------- leader exits (rule a)

def test_scalper_leader_exit_takes_half_of_a_whale(cfg):
    t = whale_trader(cfg, follow_leader_sell="hard")
    m = mint_for_arm("w")
    promote(t, m)                            # hands_lookup default: "" scalper
    qty0 = t.positions[m].qty
    run(t.on_wallet_event(sell_ev(m), 80.0))
    assert m in t.positions                  # half survives the trigger
    assert abs(t.positions[m].qty - qty0 / 2) < 1e-9
    row = ledger_rows(cfg, "close")[-1]
    assert row["reason"] == "leader-sold" and row["fraction"] == 0.5
    assert row["whale_arm"] == "w" and row["contract"] == "whale"


def test_diamond_leader_keeps_full_authority(cfg):
    t = whale_trader(cfg, follow_leader_sell="hard")
    t.hands_lookup = lambda w: "diamond"     # graded BEFORE the open
    m = mint_for_arm("w", base="DIAM")
    promote(t, m)
    assert t.positions[m].leader_hands == "diamond"
    run(t.on_wallet_event(sell_ev(m), 80.0))
    assert m not in t.positions              # 💎 exit = full close, as today
    assert ledger_rows(cfg, "close")[-1]["fraction"] == 1.0


def test_leader_exit_trigger_also_halves(cfg):
    t = whale_trader(cfg, leader_keep=True)
    m = mint_for_arm("w", base="LKEEP")
    promote(t, m)
    pos = t.positions[m]
    pos.ldr_bought, pos.ldr_sold = 1000.0, 600.0   # >=50% out after this
    qty0 = pos.qty
    run(t.on_wallet_event(sell_ev(m), 80.0))
    assert m in t.positions
    assert abs(t.positions[m].qty - qty0 / 2) < 1e-9
    assert ledger_rows(cfg, "close")[-1]["reason"] == "leader-exit"


# ------------------------------------------------- rug exits stay absolute

def test_rug_class_exits_close_full_in_both_arms(cfg):
    t = whale_trader(cfg)
    for arm, base in (("w", "RUGW"), ("c", "RUGC")):
        m = mint_for_arm(arm, base=base)
        promote(t, m)
        drained = hi_tok(m, liquidity_usd=1_000)   # pool gone
        tick(t, m, drained, 1.1)
        assert m not in t.positions
        row = ledger_rows(cfg, "close")[-1]
        assert row["reason"] == "liquidity-rug" and row["fraction"] == 1.0


# ------------------------------------------------------- ratchet (rule b)

def test_ratchet_after_2x_stops_at_entry_not_minus20(cfg):
    t = whale_trader(cfg)
    m = mint_for_arm("w", base="RATCH")
    promote(t, m)
    pos = t.positions[m]
    pos.peak_price = pos.entry_price * 2.1   # the position has SEEN 2x
    tick(t, m, hi_tok(m), 0.99)              # a hair below entry
    assert m not in t.positions              # floor = entry, not -20%
    assert t.closed[-1].exit_reason == "break-even-stop"
    row = ledger_rows(cfg, "close")[-1]
    assert row["whale_arm"] == "w" and row["contract"] == "whale"


def test_no_ratchet_before_2x_and_none_for_control(cfg):
    t = whale_trader(cfg)
    m = mint_for_arm("w", base="NORAT")
    promote(t, m)                            # peak 1.2x: ratchet unarmed
    tick(t, m, hi_tok(m), 0.99)              # demotes (price<=entry)...
    assert m in t.positions                  # ...but no break-even close
    c = mint_for_arm("c", base="CRAT")
    promote(t, c)
    pc = t.positions[c]
    pc.peak_price = pc.entry_price * 2.1
    tick(t, c, hi_tok(c), 0.99)
    assert c in t.positions                  # control: today's rules only


# ----------------------------------------- rungs unchanged + trail (rule c)

def test_banking_rungs_unchanged_then_remainder_trails_wide(cfg):
    t = whale_trader(cfg)
    m = mint_for_arm("w", base="RUNG")
    promote(t, m)
    pos = t.positions[m]
    tick(t, m, hi_tok(m), 1.45)              # +45%: quarter banks, as today
    assert pos.took_early
    assert ledger_rows(cfg, "close")[-1]["reason"] == "take-profit-quarter"
    tick(t, m, hi_tok(m), 3.0)               # +200%: half banks, as today
    assert pos.took_profit
    assert ledger_rows(cfg, "close")[-1]["reason"] == "take-profit-half"
    # remainder: 50% off the 3x peak — the book trail (30) would close;
    # the whale remainder rides at whale_trail_pct 55
    assert tick(t, m, hi_tok(m), 1.5) is not None
    # 56% off peak: past the whale trail too — banked
    tick(t, m, hi_tok(m), 1.32)
    assert m not in t.positions
    assert t.closed[-1].exit_reason == "trailing-stop"


def test_control_remainder_keeps_the_book_trail(cfg):
    t = whale_trader(cfg)
    m = mint_for_arm("c", base="CTRAIL")
    promote(t, m)
    pos = t.positions[m]
    tick(t, m, hi_tok(m), 1.45)
    tick(t, m, hi_tok(m), 3.0)
    assert pos.took_early and pos.took_profit
    tick(t, m, hi_tok(m), 2.0)               # 33% off peak: book trail fires
    assert m not in t.positions
    assert t.closed[-1].exit_reason == "trailing-stop"


# ----------------------------------------------------- stamps + telemetry

def test_marks_carry_the_arm_and_contract(cfg):
    t = whale_trader(cfg)
    m = mint_for_arm("w", base="MARKS")
    promote(t, m)
    stamps = t.coin_stamps(hi_tok(m))
    assert stamps["whale"] == {"arm": "w", "contract": "whale", "key": "a"}
    un = t.coin_stamps(hi_tok("NEVERHELD"))
    assert "whale" not in un                 # unqualified mints stamp nothing


def test_bag_rows_inherit_the_arm(cfg):
    t = whale_trader(cfg, micro_bag_liq_max=100_000)
    m = mint_for_arm("w", base="BAGW")
    promote(t, m)
    pos = t.positions[m]
    pos.peak_price = pos.entry_price * 2.1
    tick(t, m, hi_tok(m), 0.99)              # ratchet close keeps a bag
    assert m in t.micro_bags
    assert t.micro_bags[m]["whale_arm"] == "w"
    t.micro_bags[m]["peak"] = 10.0
    run(t._sweep_micro_bags({m: 1.0}, 80.0))  # 90% off bag peak: trail-close
    assert ledger_rows(cfg, "close")[-1]["whale_arm"] == "w"


def test_clock_file_pins_the_mooner_rerun_verdict(cfg):
    whale_trader(cfg)
    clock = os.path.join(cfg.data_dir, "whale-ab-started.json")
    assert os.path.exists(clock)
    d = json.load(open(clock))
    assert d["experiment"] == "whale-ab"
    assert d["verdict_date"] == "2026-08-18"
    assert d["verdict_days"] >= 1


def test_promoted_position_survives_a_restart(cfg):
    t = whale_trader(cfg)
    m = mint_for_arm("w", base="PERSIST")
    promote(t, m)
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    p = t2.positions[m]
    assert p.contract == "whale" and p.whale_arm == "w"
    assert p.whale_score >= 4 and p.whale_at > 0


# ----------------------------------------------------- knobs off = legacy

def test_knobs_off_is_bit_legacy(cfg):
    cfg._d["exits"]["conviction"] = False
    cfg._d["exits"]["follow_leader_sell"] = "hard"
    t = Trader(cfg, cfg.data_dir)            # whale_contract defaults False
    m = "LEGACY"
    assert run(t.open(hi_tok(m), 0.1, "copy:LDR", "LDR", 80.0))
    pos = t.positions[m]
    tick(t, m, hi_tok(m), 1.2)               # would qualify — flag is off
    assert pos.contract == "" and pos.whale_arm == ""
    assert not os.path.exists(
        os.path.join(cfg.data_dir, "whale-ab-started.json"))
    pos.peak_price = pos.entry_price * 2.5   # no ratchet without the flag
    tick(t, m, hi_tok(m), 0.99)
    assert m in t.positions
    run(t.on_wallet_event(sell_ev(m), 80.0))  # leader sell: full, as always
    assert m not in t.positions
    row = ledger_rows(cfg, "close")[-1]
    assert row["fraction"] == 1.0
    assert "whale_arm" not in row and "contract" not in row
