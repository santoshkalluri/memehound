"""Graduation stamps survive restarts (wave-9, 2026-07-14).

Wave-4 stamped Token.graduated_at only in the scanner's in-RAM registry, so
every deploy restart forgot which coins had just left the curve — the fresh
gate then read BIRTH age again and "age"-skipped them: the exact HOPIUM
dead-zone the stamp was built to close. Stamps now persist to
data/graduations.json (atomic tmp+rename, 48h self-prune), and a YOUNG coin
first seen already-graduated adopts its pool's created stamp (covers
"graduated while the daemon was down"). Old pools keep birth-age semantics:
a fresh parasite pool on a month-old coin must never re-arm the fresh gate.
"""
import asyncio
import json
import os
import time

from memehound.models import Token
from memehound.scanner import (GRAD_FILE, GRAD_KEEP_S, Scanner,
                               merge_pair_fields)
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


MINT = "HHm9EL3eugKZYfV1zGsQQbQD5UgXbveV3M7FFHTBpump"   # csdncijsnd


def curve_tok(birth_min=31.0, **over):
    fields = dict(mint=MINT, symbol="csdncijsnd", price_usd=9.6e-05,
                  liquidity_usd=13_000.0, vol_m5=12_000, score=96.0,
                  safety=93, momentum=90, verdict="🟢", roundtrip_pct=97.5,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  dex="pumpfun", pair_address="CURVEPAIR",
                  seen_at=time.time(),
                  pair_created_ms=int((time.time() - birth_min * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def graduate(tok, grad_s_ago=300):
    """Observe the curve→pool flip the way the scanner does."""
    merge_pair_fields(tok, {"pair_address": "POOLPAIR", "dex": "pumpswap",
                            "liquidity_usd": 23_600.0,
                            "pair_created_ms": int(
                                (time.time() - grad_s_ago) * 1000)},
                      protect_downgrade=False)
    return tok


def grad_path(cfg):
    return os.path.join(cfg.data_dir, GRAD_FILE)


# ------------------------------------------------------- store round-trip

def test_observed_flip_is_banked_and_survives_restart(cfg):
    sc = Scanner(cfg, rpc=object())
    tok = graduate(curve_tok(), grad_s_ago=300)
    assert tok.graduated_at > 0
    sc.note_graduation(tok)
    sc._save_graduations()
    assert os.path.exists(grad_path(cfg))

    # "restart": fresh scanner, fresh token object carrying only the BIRTH
    # pair stamp (the flip is unobservable now — prev_dex starts empty)
    sc2 = Scanner(cfg, rpc=object())
    tok2 = curve_tok(dex="pumpswap", pair_address="POOLPAIR")
    assert tok2.graduated_at == 0.0
    sc2.note_graduation(tok2)
    assert abs(tok2.graduated_at - tok.graduated_at) < 1.0
    assert tok2.trade_age_min is not None and tok2.trade_age_min < 6


def test_store_stamp_wins_over_first_sight_guess(cfg):
    """Restore order: a banked live observation beats the birth-aged pair
    stamp a restarted registry would otherwise adopt."""
    sc = Scanner(cfg, rpc=object())
    grad = time.time() - 120
    sc.graduations[MINT] = grad
    tok = curve_tok(dex="pumpswap", birth_min=31)   # pair stamp = birth
    sc.note_graduation(tok)
    assert tok.graduated_at == grad                 # not the 31min-old guess


# ------------------------------------------------------------------- prune

def test_load_prunes_stale_and_future_stamps(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    now = time.time()
    with open(grad_path(cfg), "w", encoding="utf-8") as f:
        json.dump({"OLD": now - GRAD_KEEP_S - 3600,
                   "YOUNG": now - 3600,
                   "FUTURE": now + 3600}, f)
    sc = Scanner(cfg, rpc=object())
    assert set(sc.graduations) == {"YOUNG"}


def test_save_prunes_old_stamps(cfg):
    sc = Scanner(cfg, rpc=object())
    sc.graduations = {"OLD": time.time() - GRAD_KEEP_S - 3600,
                      "YOUNG": time.time() - 60}
    sc._grad_dirty = True
    sc._save_graduations()
    with open(grad_path(cfg), encoding="utf-8") as f:
        assert set(json.load(f)) == {"YOUNG"}


def test_corrupt_store_starts_fresh(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(grad_path(cfg), "w", encoding="utf-8") as f:
        f.write("{half a json")
    sc = Scanner(cfg, rpc=object())
    assert sc.graduations == {}


# --------------------------------------------- first sight already graduated

def test_first_sight_young_pool_adopts_pool_created_stamp(cfg):
    sc = Scanner(cfg, rpc=object())
    tok = curve_tok(dex="pumpswap", birth_min=16)   # csdncijsnd at 19:56
    sc.note_graduation(tok)
    assert abs(tok.graduated_at - tok.pair_created_ms / 1000) < 1.0
    assert MINT in sc.graduations                   # banked for the NEXT restart


def test_first_sight_old_pool_keeps_birth_semantics(cfg):
    sc = Scanner(cfg, rpc=object())
    tok = curve_tok(dex="pumpswap", birth_min=200)  # >2h: parasite-pool guard
    sc.note_graduation(tok)
    assert tok.graduated_at == 0.0
    assert MINT not in sc.graduations


def test_first_sight_curve_coin_never_stamps(cfg):
    sc = Scanner(cfg, rpc=object())
    tok = curve_tok(dex="pumpfun", birth_min=16)    # still on the curve
    sc.note_graduation(tok)
    assert tok.graduated_at == 0.0


def test_first_sight_future_pair_created_ignored(cfg):
    sc = Scanner(cfg, rpc=object())
    tok = curve_tok(dex="pumpswap")
    tok.pair_created_ms = int((time.time() + 600) * 1000)
    sc.note_graduation(tok)
    assert tok.graduated_at == 0.0


# ------------------------------------- the lane, across a simulated restart

def seed_regime(t, kind="fresh-green", n=8):
    now = time.time()
    for i in range(n):
        mark = t.shadow.mark_price(kind, f"SEED{i}", "S", 1.0)
        t.shadow.force_outcome(mark, "p60", price=2.0,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=2.0,
                               observed_at=now + 14400)


def test_csdncijsnd_regression_lane_passes_after_restart(cfg):
    """Coin graduates at birth+26min (observed, banked), daemon restarts,
    coin is now 31min past birth / 5min past graduation: the fresh-green
    age gate must read graduation age and enter — pre-fix it read 31min
    and skipped 'age'."""
    sc = Scanner(cfg, rpc=object())
    sc.note_graduation(graduate(curve_tok(birth_min=31), grad_s_ago=300))
    sc._save_graduations()

    # restart: everything in RAM is gone
    sc2 = Scanner(cfg, rpc=object())
    tok = curve_tok(dex="pumpswap", pair_address="POOLPAIR", birth_min=31,
                    liquidity_usd=23_600.0)
    sc2.note_graduation(tok)

    t = Trader(cfg, cfg.data_dir)
    seed_regime(t)
    run(t.maybe_fresh_green(tok, 80.0))
    assert MINT in t.positions
