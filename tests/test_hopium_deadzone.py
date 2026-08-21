"""HOPIUM dead-zone regression (2026-07-14): launchpad coins read liquidity
$0 during their whole bonding-curve life (false zero -> "low-liquidity"
reject), then graduate past the fresh-green 30min age gate ("age" reject).
Net effect: any coin graduating after minute 30 was structurally unbuyable.

Fixes under test: curve-phase zero liquidity = unknown (candidate kept),
same-pair-zero rug rule suspended for curve pairs, graduation observed and
stamped, fresh-green age measured from graduation, entries still demand a
real liquidity reading, marks record which age definition applied."""
import asyncio
import time

from memehound.audit import radar_gate
from memehound.models import Token
from memehound.scanner import merge_pair_fields
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_at(age_min=13.0, dex="pumpfun", liq=0.0, **over):
    fields = dict(mint="HOPIUM1", symbol="Hopium", price_usd=4.3e-05,
                  liquidity_usd=liq, vol_m5=12_000, score=87.0,
                  safety=93, momentum=84, verdict="🟢", roundtrip_pct=97.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  dex=dex, pair_address="CURVEPAIR", seen_at=time.time(),
                  pair_created_ms=int((time.time() - age_min * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def seed_regime(t, kind="fresh-green", n=8):
    now = time.time()
    for i in range(n):
        mark = t.shadow.mark_price(kind, f"SEED{i}", "S", 1.0)
        t.shadow.force_outcome(mark, "p60", price=2.0,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=2.0,
                               observed_at=now + 14400)


class Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


# ------------------------------------------------- radar: curve zero = unknown

def test_radar_keeps_curve_phase_coin_with_unknown_liquidity(cfg):
    ok, reasons = radar_gate(tok_at(age_min=13, dex="pumpfun", liq=0.0), cfg)
    assert "low-liquidity" not in reasons          # HOPIUM minute-13 case
    assert ok


def test_radar_still_rejects_graduated_coin_with_zero_liquidity(cfg):
    ok, reasons = radar_gate(tok_at(age_min=40, dex="pumpswap", liq=0.0), cfg)
    assert "low-liquidity" in reasons              # real pool, real zero


def test_radar_still_rejects_thin_graduated_liquidity(cfg):
    ok, reasons = radar_gate(tok_at(age_min=40, dex="pumpswap", liq=500.0), cfg)
    assert "low-liquidity" in reasons


# --------------------------------- merge: same-pair zero spared on the curve

def test_same_pair_zero_does_not_clobber_curve_liquidity():
    tok = tok_at(dex="pumpfun", liq=13_230.0)      # gmgn's real reading
    merge_pair_fields(tok, {"pair_address": "CURVEPAIR", "dex": "pumpfun",
                            "liquidity_usd": 0.0, "price_usd": 4.0e-05})
    assert tok.liquidity_usd == 13_230.0           # gecko's zero = no data


def test_same_pair_zero_still_rugs_a_graduated_pool():
    tok = tok_at(dex="pumpswap", liq=15_000.0, pair_address="POOLPAIR")
    merge_pair_fields(tok, {"pair_address": "POOLPAIR", "dex": "pumpswap",
                            "liquidity_usd": 0.0})
    assert tok.liquidity_usd == 0.0                # the drain signal survives


# ------------------------------------------------------- graduation stamping

def test_dex_flip_stamps_graduated_at_with_sane_pair_created():
    tok = tok_at(age_min=32, dex="pumpfun")
    grad_ms = int((time.time() - 60) * 1000)       # pool created 1min ago
    merge_pair_fields(tok, {"pair_address": "POOLPAIR", "dex": "pumpswap",
                            "liquidity_usd": 15_900.0,
                            "pair_created_ms": grad_ms},
                      protect_downgrade=False)
    assert abs(tok.graduated_at - grad_ms / 1000) < 1
    assert tok.trade_age_min is not None and tok.trade_age_min < 2
    # (pair_created_ms follows the current pair by design, so age_min now
    # reads the new pool's age — graduated_at is the durable stamp)


def test_dex_flip_without_created_stamp_falls_back_to_now():
    tok = tok_at(age_min=32, dex="pumpfun")
    before = time.time()
    merge_pair_fields(tok, {"pair_address": "POOLPAIR", "dex": "pumpswap",
                            "liquidity_usd": 15_900.0},
                      protect_downgrade=False)
    assert before <= tok.graduated_at <= time.time()


def test_coin_first_seen_graduated_keeps_birth_age():
    tok = tok_at(age_min=40, dex="pumpswap", liq=15_000.0)
    assert tok.graduated_at == 0.0
    assert abs(tok.trade_age_min - tok.age_min) < 0.01  # can only loosen for
                                                        # migrations we watched


# ------------------------------------- fresh-green: the HOPIUM path, end2end

def hopium_graduated(age_min=32.6, grad_s_ago=60):
    tok = tok_at(age_min=age_min, dex="pumpswap", liq=15_900.0,
                 pair_address="POOLPAIR")
    tok.graduated_at = time.time() - grad_s_ago
    return tok


def test_fresh_green_takes_late_graduation_in_graduation_mode(cfg):
    t = Trader(cfg, cfg.data_dir)
    seed_regime(t)
    run(t.maybe_fresh_green(hopium_graduated(), 80.0))
    assert "HOPIUM1" in t.positions                # 2.6min-late miss closed


def test_fresh_green_creation_mode_preserves_legacy_skip(cfg):
    cfg.copy._d["fresh_green_age_from"] = "creation"
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    run(t.maybe_fresh_green(hopium_graduated(), 80.0))
    assert "HOPIUM1" not in t.positions
    lane = [r for r in a.rows if r["action"] == "fresh-green"]
    assert lane[-1]["reason"] == "age"
    assert lane[-1]["evidence"]["age_src"] == "birth"


def test_fresh_green_never_buys_blind_liquidity(cfg):
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    curve = tok_at(age_min=13, dex="pumpfun", liq=0.0)   # kept by radar now
    run(t.maybe_fresh_green(curve, 80.0))
    assert not t.positions
    lane = [r for r in a.rows if r["action"] == "fresh-green"]
    assert lane[-1]["reason"] == "liquidity-unknown"


def test_parked_mark_records_age_source(cfg):
    cfg.copy._d["fresh_green_paper"] = False       # parked lane still marks
    t = Trader(cfg, cfg.data_dir)
    seed_regime(t)
    run(t.maybe_fresh_green(hopium_graduated(), 80.0))
    ours = [m for m in t.shadow.marks if m["mint"] == "HOPIUM1"]
    assert ours and ours[-1]["f"]["age_src"] == "grad"
    assert ours[-1]["f"]["trade_age"] < 2
