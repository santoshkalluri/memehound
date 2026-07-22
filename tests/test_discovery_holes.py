"""Discovery fixes 2026-07-21: old-but-alive age waiver, launch recheck
hand-back, x-wave nominations."""
import time

from memehound import config
from memehound.audit import radar_gate
from memehound.kolbook import KolBook
from memehound.models import Token


def cfg_with(**radar_over):
    c = config.load("/nonexistent.yaml")
    for k, v in radar_over.items():
        c._d["radar"][k] = v
    return c


def old_tok(liq=50_000, vol5=5_000):
    tok = Token(mint="OLD1", symbol="OLD", price_usd=1.0,
                liquidity_usd=liq, vol_m5=vol5)
    tok.pair_created_ms = (time.time() - 3 * 86400) * 1000   # 3 days old
    tok.seen_at = time.time()
    return tok


def test_age_gate_stands_down_for_old_but_alive_coins():
    cfg = cfg_with(old_alive_min_liq_usd=25_000, old_alive_min_vol5_usd=2_000)
    ok, reasons = radar_gate(old_tok(), cfg)
    assert ok and "too-old" not in reasons

    # thin old coin: still rejected (stale pair, not a market)
    ok, reasons = radar_gate(old_tok(liq=5_000, vol5=100), cfg)
    assert "too-old" in reasons

    # deep pool but no live volume: rejected
    ok, reasons = radar_gate(old_tok(liq=100_000, vol5=100), cfg)
    assert "too-old" in reasons


def test_age_waiver_off_by_default():
    cfg = cfg_with()          # code default old_alive_min_liq_usd = 0
    ok, reasons = radar_gate(old_tok(), cfg)
    assert "too-old" in reasons


def test_x_wave_nominates_on_two_distinct_handles():
    kb = KolBook("/nonexistent.db", "/tmp")
    now = time.time()
    kb._note_wave("MINTX", "alpha", now)
    assert kb.wave_mints() == []                      # one voice: no
    kb._note_wave("MINTX", "alpha", now + 1)          # same handle again: no
    assert kb.wave_mints() == []
    kb._note_wave("MINTX", "beta", now + 2)           # second voice: yes
    assert kb.wave_mints() == ["MINTX"]
    kb._note_wave("MINTX", "gamma", now + 3)          # 6h dedupe: no repeat
    assert kb.wave_mints() == []


def test_x_wave_window_expires_old_voices():
    kb = KolBook("/nonexistent.db", "/tmp")
    now = time.time()
    kb._note_wave("MINTY", "alpha", now - 40 * 60)    # outside 30min window
    kb._note_wave("MINTY", "beta", now)
    assert kb.wave_mints() == []                      # alpha expired


def test_launch_recheck_due_drains_once(cfg):
    from memehound.launch import LaunchLane
    from memehound.rpc import Rpc

    class T:
        positions = {}

    lane = LaunchLane.__new__(LaunchLane)
    lane._recheck = {"M1": time.time() - 1, "M2": time.time() + 999}
    assert lane.recheck_due() == ["M1"]
    assert lane.recheck_due() == []                   # drained
    assert "M2" in lane._recheck                      # not due yet
