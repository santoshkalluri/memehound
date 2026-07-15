"""2026-07-15 re-examine: a drive-by-rejected mint that MOVED gets a fresh look.

MEMEDb was radar-rejected pre-enrichment at 07:22 (low-m5-volume on a
3-second-old snapshot) and never re-examined — then it did +31,582% unseen.
A big day-move now forces one full enrichment per TTL so the stale reject
isn't inherited forever; small movers stay rejected.
"""
import asyncio
import json
import os
import time

from memehound.models import Token
from memehound.scanner import REEXAMINE_FILE, Scanner


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def rejected_tok(mint="MEMEDb", chg_h24=0.0, **over):
    # fails radar_gate on low m5 volume (the drive-by reject shape)
    fields = dict(mint=mint, symbol="MEMEDb", price_usd=1.0,
                  liquidity_usd=60_000.0, vol_m5=0.0, chg_h24=chg_h24,
                  score=10.0, safety=10, verdict="🔴")
    fields.update(over)
    return Token(**fields)


def _sc(cfg, pct=500, ttl_h=6):
    cfg.radar._d["re_examine_day_pct"] = pct
    cfg.radar._d["re_examine_ttl_h"] = ttl_h
    sc = Scanner(cfg, rpc=object())
    return sc


def test_big_day_move_forces_reexamine(cfg):
    sc = _sc(cfg)
    tok = rejected_tok(chg_h24=31_582.0)
    sc.tokens[tok.mint] = tok
    assert not sc._radar_ok(tok)                 # genuinely rejected
    picked = sc._reexamine_candidates(time.time())
    assert tok in picked                          # forced back for a look


def test_small_mover_stays_rejected(cfg):
    sc = _sc(cfg)
    tok = rejected_tok(chg_h24=120.0)             # below the 500% bar
    sc.tokens[tok.mint] = tok
    assert sc._reexamine_candidates(time.time()) == []


def test_ttl_prevents_thrash(cfg):
    sc = _sc(cfg, ttl_h=6)
    tok = rejected_tok(chg_h24=9_000.0)
    sc.tokens[tok.mint] = tok
    now = time.time()
    assert sc._reexamine_candidates(now)          # first look fires
    assert sc._reexamine_candidates(now + 60) == []   # within TTL: silent
    assert sc._reexamine_candidates(now + 7 * 3600)   # past TTL: again


def test_passing_token_never_reexamined(cfg):
    sc = _sc(cfg)
    ok = rejected_tok(mint="GOOD", chg_h24=9_000.0, vol_m5=50_000.0,
                      safety=80, momentum=70, verdict="🟢", score=80.0,
                      seen_at=time.time(),
                      pair_created_ms=int((time.time() - 600) * 1000))
    sc.tokens[ok.mint] = ok
    assert sc._radar_ok(ok)                        # already a candidate
    assert sc._reexamine_candidates(time.time()) == []


def test_reexamine_state_persists(cfg):
    sc = _sc(cfg)
    tok = rejected_tok(chg_h24=9_000.0)
    sc.tokens[tok.mint] = tok
    sc._reexamine_candidates(time.time())
    sc._save_reexamine()
    assert os.path.exists(os.path.join(cfg.data_dir, REEXAMINE_FILE))
    sc2 = _sc(cfg)
    assert tok.mint in sc2._reexamined            # reloaded across "restart"
    # and the TTL is honored on the reloaded state
    sc2.tokens[tok.mint] = tok
    assert sc2._reexamine_candidates(time.time()) == []


def test_disabled_when_pct_zero(cfg):
    sc = _sc(cfg, pct=0)
    tok = rejected_tok(chg_h24=99_999.0)
    sc.tokens[tok.mint] = tok
    assert sc._reexamine_candidates(time.time()) == []
