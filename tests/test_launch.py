"""The pump.fun launch lane: curve decoding, gating, firehose filtering."""
import base64
import struct
import time

from memehound.launch import (Launch, LaunchLane, curve_address, parse_curve,
                              qualifies)


def pack_curve(v_tok, v_sol, r_tok, r_sol, supply, complete):
    return base64.b64encode(
        b"\x00" * 8 + struct.pack("<QQQQQ?", v_tok, v_sol, r_tok, r_sol,
                                  supply, complete)).decode()


def test_parse_curve_price_and_progress():
    # 1B virtual tokens (6 dec), 30 virtual SOL, 12 SOL actually raised
    data = pack_curve(1_000_000_000 * 10**6, 30 * 10**9,
                      800_000_000 * 10**6, 12 * 10**9,
                      1_000_000_000 * 10**6, False)
    st = parse_curve(data)
    assert st and not st["complete"]
    assert abs(st["sol_raised"] - 12.0) < 1e-9
    assert abs(st["price_sol"] - 3e-8) < 1e-12    # 30/1e9 SOL per token


def test_parse_curve_garbage_safe():
    assert parse_curve("!!!!") is None
    assert parse_curve(base64.b64encode(b"\x00" * 4).decode()) is None


def test_curve_address_derivation():
    addr = curve_address("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
    assert isinstance(addr, str) and 32 <= len(addr) <= 44


def make_launch(**kw):
    d = dict(mint="M", creator="C", curve="X", t0=time.time() - 180,
             dev_buy_sol=1.0, sol_raised=6.0)
    d.update(kw)
    return Launch(**d)


def test_qualifies_matrix(cfg):
    lcfg = cfg.launch
    assert qualifies(make_launch(), lcfg)                        # healthy
    assert not qualifies(make_launch(dev_buy_sol=0.0), lcfg)     # no skin
    assert not qualifies(make_launch(dev_buy_sol=9.0), lcfg)     # dev = exit
    assert not qualifies(make_launch(sol_raised=0.5), lcfg)      # nobody came
    assert not qualifies(make_launch(t0=time.time() - 10), lcfg) # too fresh
    assert not qualifies(make_launch(t0=time.time() - 3600), lcfg)  # too old
    assert not qualifies(make_launch(complete=True), lcfg)       # graduated
    slow = make_launch(t0=time.time() - 9 * 60, sol_raised=3.5)
    assert not qualifies(slow, lcfg)                             # ~0.4 SOL/min


def test_firehose_filters_creates_only(cfg):
    class T:                                   # minimal trader stand-in
        executor = None
        positions = {}
    lane = LaunchLane(cfg, rpc=None, trader=T(), log=lambda *_: None)
    lane.on_program_log("p", "sig1", ["Program log: Instruction: Buy"])
    assert lane.createq.qsize() == 0 and lane.seen_creates == 0
    lane.on_program_log("p", "sig2", ["Program log: Instruction: Create",
                                      "Program log: ..."])
    assert lane.createq.qsize() == 1 and lane.seen_creates == 1
