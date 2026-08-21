"""The B-key (2026-08-05): the second whale-contract promotion condition.

Basis: b-key-design study — the mooner >=4 key has a structural score-3
ceiling on the $1M+ runner class (band anti-big, xfirst 0% there; Doom,
CATE and 旺旺 never armed). B lights during a hold at mcap >= $150k when
the live tape shows whale net-buying (whale_net_sol >= whale_b_min AND
large_buyers >= 2) OR holder growth (>= +25% AND >= +100 holders over the
trailing 1.5-3h). Measured: lights on 20/44 traded class runners (45%) at
median 2.58x still ahead; control false-positives 5/45 (11%). Same
contract, same A/B arms, same demotion discipline; the key that opened
the door stamps positions, close rows, bag rows and marks ("a"|"b").
"""
import asyncio
import json
import os
import time

from memehound.models import WalletEvent
from memehound.trader import Trader

from test_whale_contract import (tok_, hi_tok, lo_tok, mint_for_arm,
                                 ledger_rows, sell_ev)


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def b_trader(cfg, **exits) -> Trader:
    cfg._d["exits"]["whale_contract"] = True
    cfg._d["exits"]["whale_b_key"] = True
    cfg._d["exits"]["conviction"] = False
    cfg._d["exits"].update(exits)
    return Trader(cfg, cfg.data_dir)


def b_tok(mint, **over):
    """A mid-run token the B whale-leg lights on and the A score does NOT:
    mcap $500k (band 0), no confluence, unknown phase — mooner FULL reads
    far below 4 — but the tape shows 10 net SOL from 3 large buyers."""
    fields = dict(market_cap_usd=500_000.0, fdv=500_000.0,
                  whale_net_sol=10.0, large_buyers=3, phase="unknown",
                  confluence=0)
    fields.update(over)
    return tok_(mint=mint, **fields)


def quiet_tok(mint, **over):
    """Same mid-run coin with the tape gone quiet: B reads a definite
    fade (mcap still mid-cap, whale flow 0, no holder growth)."""
    return b_tok(mint, whale_net_sol=0.0, large_buyers=0, **over)


def tick(t, m, tok, mult):
    pos = t.positions[m]
    run(t._exit_ladder(m, pos, tok, pos.entry_price * mult, 80.0,
                       time.time()))
    return t.positions.get(m)


def b_promote(t, m):
    assert run(t.open(b_tok(m), 0.1, "copy:LDR", "LDR", 80.0))
    tick(t, m, b_tok(m), 1.2)
    return t.positions[m]


# ------------------------------------------------------------- promotion

def test_b_key_off_means_a_key_only(cfg):
    cfg._d["exits"]["whale_contract"] = True
    cfg._d["exits"]["conviction"] = False
    t = Trader(cfg, cfg.data_dir)            # whale_b_key defaults False
    m = mint_for_arm("w", base="BOFF")
    assert run(t.open(b_tok(m), 0.1, "copy:LDR", "LDR", 80.0))
    tick(t, m, b_tok(m), 1.2)                # B-shaped evidence, key off
    pos = t.positions[m]
    assert pos.contract == "" and pos.whale_arm == "" and pos.whale_key == ""


def test_b_whale_leg_promotes_and_stamps_key(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BLEG")
    pos = b_promote(t, m)
    assert pos.contract == "whale"
    assert pos.whale_arm == "w" and pos.whale_key == "b"
    q = ledger_rows(cfg, "whale_qualify")[-1]
    f = ledger_rows(cfg, "whale_contract")[-1]
    assert q["key"] == "b"                   # the score did NOT open this
    assert q["score"] is None or q["score"] < 4
    assert f["to"] == "whale" and f["key"] == "b"


def test_b_needs_midcap_and_the_tape_bars(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BSMALL")
    small = b_tok(m, market_cap_usd=90_000.0, fdv=90_000.0)
    assert run(t.open(small, 0.1, "copy:LDR", "LDR", 80.0))
    tick(t, m, small, 1.2)                   # tape lit but sub-$150k: no B
    assert t.positions[m].contract == ""
    thin = b_tok(m, whale_net_sol=3.0)       # mid-cap but under the SOL bar
    tick(t, m, thin, 1.2)
    assert t.positions[m].contract == ""
    lone = b_tok(m, large_buyers=1)          # net lit but a lone buyer
    tick(t, m, lone, 1.2)
    assert t.positions[m].contract == ""
    tick(t, m, b_tok(m), 1.2)                # full bars: promoted
    assert t.positions[m].contract == "whale"


def test_b_holder_growth_leg_promotes(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BGROW")
    grown = quiet_tok(m, gmgn_holder_count=520)
    assert run(t.open(grown, 0.1, "copy:LDR", "LDR", 80.0))
    t.holder_hist[m] = [(time.time() - 7200, 400)]   # reading 2h back
    tick(t, m, grown, 1.2)                   # 520 >= 1.25*400 and +120
    pos = t.positions[m]
    assert pos.contract == "whale" and pos.whale_key == "b"
    # and the ladder recorded the fresh reading through _note_holders
    assert t.holder_hist[m][-1][1] == 520


def test_holder_growth_below_bars_stays_normal(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BFLAT")
    flat = quiet_tok(m, gmgn_holder_count=480)
    assert run(t.open(flat, 0.1, "copy:LDR", "LDR", 80.0))
    t.holder_hist[m] = [(time.time() - 7200, 400)]
    tick(t, m, flat, 1.2)                    # +80 holders: under +100 bar
    assert t.positions[m].contract == ""


def test_a_key_names_the_door_when_both_are_lit(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BOTH")
    both = hi_tok(m, whale_net_sol=10.0)     # score 4+ AND whale-shaped
    assert run(t.open(both, 0.1, "copy:LDR", "LDR", 80.0))
    tick(t, m, both, 1.2)
    pos = t.positions[m]
    assert pos.contract == "whale" and pos.whale_key == "a"
    assert ledger_rows(cfg, "whale_qualify")[-1]["key"] == "a"


def test_b_control_arm_qualifies_but_stays_normal(cfg):
    t = b_trader(cfg, follow_leader_sell="hard")
    m = mint_for_arm("c", base="BCTL")
    b_promote(t, m)
    pos = t.positions[m]
    assert pos.whale_arm == "c" and pos.whale_key == "b"
    assert pos.contract == ""                # control: today's exits
    run(t.on_wallet_event(sell_ev(m), 80.0))
    assert m not in t.positions              # leader sell = full close
    row = ledger_rows(cfg, "close")[-1]
    assert row["fraction"] == 1.0
    assert row["whale_arm"] == "c" and row["whale_key"] == "b"


# -------------------------------------------------------------- demotion

def test_b_demotion_on_fade_and_repromotion(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BFADE")
    b_promote(t, m)
    tick(t, m, quiet_tok(m), 1.1)            # tape quiet: definite B fade
    pos = t.positions[m]
    assert pos.contract == ""
    assert ledger_rows(cfg, "whale_contract")[-1]["why"] == "b-fade"
    tick(t, m, b_tok(m), 1.2)                # evidence returns: same arm
    assert pos.contract == "whale" and pos.whale_arm == "w"


def test_b_demotion_on_price_below_entry(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BDIP")
    b_promote(t, m)
    tick(t, m, b_tok(m), 0.95)               # ratchet unarmed: demote
    pos = t.positions[m]
    assert pos.contract == "" and m in t.positions
    assert ledger_rows(cfg, "whale_contract")[-1]["why"] == "price<=entry"


def test_unknown_reading_never_demotes_a_b_position(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BDARK")
    b_promote(t, m)
    tick(t, m, None, 1.1)                    # no token in hand: no reading
    assert t.positions[m].contract == "whale"


def test_a_score_drop_does_not_demote_a_b_position(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BGOV")
    b_promote(t, m)                          # score was never the door
    tick(t, m, b_tok(m), 1.3)                # score still dark, B still lit
    assert t.positions[m].contract == "whale"
    assert t.positions[m].whale_key == "b"


# --------------------------------------- the contract itself is unchanged

def test_b_position_runs_the_same_whale_contract(cfg):
    t = b_trader(cfg, follow_leader_sell="hard")
    m = mint_for_arm("w", base="BRULE")
    b_promote(t, m)
    qty0 = t.positions[m].qty                # rule (a): leader takes half
    run(t.on_wallet_event(sell_ev(m), 80.0))
    assert m in t.positions
    assert abs(t.positions[m].qty - qty0 / 2) < 1e-9
    row = ledger_rows(cfg, "close")[-1]
    assert row["fraction"] == 0.5
    assert row["contract"] == "whale" and row["whale_key"] == "b"
    pos = t.positions[m]                     # rule (b): entry floor post-2x
    pos.peak_price = pos.entry_price * 2.1
    tick(t, m, b_tok(m), 0.99)
    assert m not in t.positions
    assert t.closed[-1].exit_reason == "break-even-stop"
    assert ledger_rows(cfg, "close")[-1]["whale_key"] == "b"


def test_b_bag_rows_inherit_arm_and_key(cfg):
    t = b_trader(cfg, micro_bag_liq_max=100_000)
    m = mint_for_arm("w", base="BBAG")
    b_promote(t, m)
    pos = t.positions[m]
    pos.peak_price = pos.entry_price * 2.1
    tick(t, m, b_tok(m), 0.99)               # ratchet close keeps a bag
    assert m in t.micro_bags
    bag = t.micro_bags[m]
    assert bag["whale_arm"] == "w" and bag["whale_key"] == "b"
    bag["peak"] = 10.0
    run(t._sweep_micro_bags({m: 1.0}, 80.0))
    row = ledger_rows(cfg, "close")[-1]
    assert row["whale_arm"] == "w" and row["whale_key"] == "b"


def test_b_marks_carry_the_key(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BMARK")
    b_promote(t, m)
    stamps = t.coin_stamps(b_tok(m))
    assert stamps["whale"] == {"arm": "w", "contract": "whale", "key": "b"}


# ------------------------------------------------------------ persistence

def test_b_promotion_and_holder_ledger_survive_restart(cfg):
    t = b_trader(cfg)
    m = mint_for_arm("w", base="BPERSIST")
    grown = b_tok(m, gmgn_holder_count=520)
    assert run(t.open(grown, 0.1, "copy:LDR", "LDR", 80.0))
    t.holder_hist[m] = [(time.time() - 7200, 400)]
    tick(t, m, grown, 1.2)
    assert t.positions[m].contract == "whale"
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    p = t2.positions[m]
    assert p.contract == "whale" and p.whale_arm == "w"
    assert p.whale_key == "b"
    assert [n for _, n in t2.holder_hist[m]] == [400, 520]


def test_holder_ledger_drops_closed_mints_on_save(cfg):
    t = b_trader(cfg)
    t.holder_hist["GONE"] = [(time.time(), 100)]
    t.save()
    st = json.load(open(os.path.join(cfg.data_dir, "trader_state.json")))
    assert "GONE" not in (st.get("holder_hist") or {})
