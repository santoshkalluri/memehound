"""The pump.fun launch lane: curve decoding, gating, firehose filtering."""
import base64
import struct
import time

from memehound.launch import (Launch, LaunchLane, curve_address, parse_curve,
                              qualifies, regime_allows)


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


def test_launch_regime_requires_minimum_samples(cfg):
    lcfg = cfg.launch
    min_n = lcfg.min_regime_samples
    assert not regime_allows(1.0, min_n - 1, lcfg, was_ok=True)
    assert regime_allows(lcfg.regime_min_hit, min_n, lcfg, was_ok=True)
    assert not regime_allows(lcfg.regime_min_hit, min_n, lcfg, was_ok=False)
    assert regime_allows(lcfg.regime_min_hit + 0.05, min_n, lcfg, was_ok=False)


def test_parked_launch_tape_keeps_only_positions(cfg, monkeypatch):
    import asyncio

    class Trader:
        executor = None
        positions = {"HELD": object()}

    class Rpc:
        async def get_accounts_b64(self, _curves):
            return []

    class Tape:
        def __init__(self):
            self.calls = []

        def sync(self, wanted, critical=frozenset()):
            self.calls.append((wanted, set(critical)))

    async def solp():
        return 80.0

    monkeypatch.setattr("memehound.launch.S.sol_price", solp)
    lane = LaunchLane(cfg, rpc=Rpc(), trader=Trader(), log=lambda *_: None)
    lane.tape = Tape()
    lane.launches["YOUNG"] = make_launch(mint="YOUNG", curve="C1")
    lane.launches["HELD"] = make_launch(mint="HELD", curve="C2")
    lane._lane_ok = False
    asyncio.run(lane._sweep())
    assert lane.tape.calls[-1] == (["HELD"], {"HELD"})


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


def test_graduation_nominates_early_buyers(cfg):
    import asyncio
    from memehound.launch import LaunchLane

    class T:
        executor = None
        positions = {}
    lane = LaunchLane(cfg, rpc=None, trader=T(), log=lambda *_: None)
    l = make_launch(complete=True, peak_sol=80.0, sol_raised=79.0)
    l.buyers = {
        "sniper": {"tok": 1.0, "sol": 2.0, "t": 0.4},    # bundle-timed: out
        "dust":   {"tok": 1.0, "sol": 0.05, "t": 30.0},  # no skin: out
        "early":  {"tok": 1.0, "sol": 0.8, "t": 5.0},
        "later":  {"tok": 1.0, "sol": 0.5, "t": 90.0},
    }
    asyncio.run(lane._finalize(l))
    assert lane.winner_buyers == ["early", "later"]      # t-ordered
    # a faded launch nominates nobody
    lane.winner_buyers.clear()
    dead = make_launch(mint="M2", peak_sol=5.0, sol_raised=1.0)
    dead.buyers = {"early": {"tok": 1.0, "sol": 0.8, "t": 5.0}}
    asyncio.run(lane._finalize(dead))
    assert lane.winner_buyers == []


def test_name_waves_track_meme_stampedes(cfg):
    from memehound.launch import LaunchLane

    class T:
        executor = None
        positions = {}
    lane = LaunchLane(cfg, rpc=None, trader=T(), log=lambda *_: None)
    for i in range(4):
        lane.on_event({"kind": "create", "mint": f"M{i}", "creator": "C",
                       "curve": "X", "symbol": "COLLECTOOR",
                       "dev_buy_sol": 1.0})
    lane.on_event({"kind": "create", "mint": "M9", "creator": "C",
                   "curve": "X", "symbol": "LONER", "dev_buy_sol": 1.0})
    assert lane.launches["M0"].name_wave == 0.0      # first of the wave
    assert lane.launches["M3"].name_wave >= 3.0      # 4th same-name launch
    assert lane.launches["M9"].name_wave == 0.0      # unrelated name


def test_finalize_writes_outcome_row(cfg):
    import asyncio
    import json
    import os
    from memehound.launch import LaunchLane

    class T:
        executor = None
        positions = {}
    lane = LaunchLane(cfg, rpc=None, trader=T(), log=lambda *_: None)
    l = make_launch(complete=True, peak_sol=80.0, sol_raised=79.0)
    l.name_wave = 4.0
    asyncio.run(lane._finalize(l))
    path = os.path.join(cfg.data_dir, "launches.jsonl")
    with open(path, encoding="utf-8") as fh:
        rows = [json.loads(ln) for ln in fh]
    assert rows[-1]["mint"] == "M" and rows[-1]["outcome"] == "graduated"
    assert rows[-1]["wave"] == 4.0 and rows[-1]["qualified"] is False
    # 2026-07-31 fix: t0 is the real creation time (Launch.t0), distinct
    # from t (outcome/finalize time) — both must be present and t0 < t.
    assert rows[-1]["t0"] == round(l.t0, 3)
    assert rows[-1]["t0"] < rows[-1]["t"]


def test_backfilled_trade_uses_block_time_for_age_math(cfg):
    """1D validator WARN-B pin: a gap-recovered dev sell / buyer print
    carries the tx blockTime — replaying it ten minutes later must record
    the age the trade actually happened at, never the recovery time. A
    tagged trade without a usable block time is refused outright."""
    from memehound.launch import LaunchLane

    class T:
        executor = None
        positions = {}
    lane = LaunchLane(cfg, rpc=None, trader=T(), log=lambda *_: None)
    t0 = time.time() - 600                      # launch born 10 min ago
    lane.launches["M"] = make_launch(mint="M", t0=t0)

    # dev sell at block-second-5, replayed NOW: age is 5s, not 600s
    lane.on_event({"kind": "trade", "mint": "M", "user": "C", "sol": 0.5,
                   "tok": 1000.0, "is_buy": False,
                   "backfill": True, "ts": t0 + 5.0})
    launch = lane.launches["M"]
    assert launch.dev_sold is True
    assert abs(launch.dev_sold_age_s - 5.0) < 1e-6

    # first-100 buyer timing honors the real block time the same way
    lane.on_event({"kind": "trade", "mint": "M", "user": "early", "sol": 0.8,
                   "tok": 500.0, "is_buy": True,
                   "backfill": True, "ts": t0 + 7.0})
    assert abs(launch.buyers["early"]["t"] - 7.0) < 1e-6

    # unplaceable tagged trade: refused, nothing recorded
    before = launch.trades_seen
    lane.on_event({"kind": "trade", "mint": "M", "user": "ghost", "sol": 1.0,
                   "tok": 100.0, "is_buy": True, "backfill": True})
    assert launch.trades_seen == before
    assert "ghost" not in launch.buyers

    # live trades keep arrival-time semantics (unchanged transport)
    lane.on_event({"kind": "trade", "mint": "M", "user": "live", "sol": 0.3,
                   "tok": 200.0, "is_buy": True})
    assert launch.buyers["live"]["t"] >= 599.0


def test_backfill_ts_zero_is_refused_by_the_launch_lane(cfg):
    """Validator W4: a tagged trade with ts<=0 cannot be placed in time
    and must be refused — never age-mathed against t0."""
    from memehound.launch import LaunchLane

    class T:
        executor = None
        positions = {}
    lane = LaunchLane(cfg, rpc=None, trader=T(), log=lambda *_: None)
    lane.launches["M"] = make_launch(mint="M", t0=time.time() - 600)
    for ts in (0, 0.0, -5.0):
        lane.on_event({"kind": "trade", "mint": "M", "user": "C",
                       "sol": 0.5, "tok": 1000.0, "is_buy": False,
                       "backfill": True, "ts": ts})
    launch = lane.launches["M"]
    assert launch.trades_seen == 0
    assert launch.dev_sold is False
