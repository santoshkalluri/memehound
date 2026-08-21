"""Tier-1 signals: shakeout, meta radar, whale, graduation progress."""
from memehound.models import Token
from memehound.scanner import MetaRadar, shakeout_state


def test_shakeout_states():
    assert shakeout_state([1, 2, 3]) == "unknown"            # too thin
    assert shakeout_state([1.0, 1.5, 2.0, 2.2]) == "pre"     # first leg
    # spike to 2.0, retrace 45% to 1.1, still near the lows
    assert shakeout_state([1.0, 2.0, 1.4, 1.1, 1.15]) == "dipping"
    # same retrace, then reclaims 15%+ off the trough -> the entry
    assert shakeout_state([1.0, 2.0, 1.4, 1.1, 1.35]) == "reclaiming"
    assert shakeout_state([0, 0, 0]) == "unknown"            # garbage safe


def test_meta_radar_heats_running_narrative():
    m = MetaRadar()
    for i in range(4):                       # four dog-named winners today
        m.note_winner(Token(mint=f"w{i}", symbol="DOGWIF", name="dog wif hat"))
    hot = Token(mint="x", symbol="SUPERDOG", name="super dog")
    cold = Token(mint="y", symbol="CATFROG", name="frog cat")
    assert m.heat(hot) >= 1
    assert m.heat(cold) == 0
    # stopwords never count as narrative
    stop = Token(mint="z", symbol="COIN", name="the official token")
    assert m.heat(stop) == 0


def test_launch_progress_in_intel():
    import time
    from memehound.launch import Launch, launch_intel
    l = Launch(mint="M", creator="D", curve="C", t0=time.time(),
               sol_raised=42.5)
    intel = launch_intel(l)
    assert abs(intel["progress"] - 0.5) < 0.01
    l.sol_raised = 200.0
    assert launch_intel(l)["progress"] == 1.0


def test_fresh_green_skips_the_falling_knife(cfg):
    import asyncio
    import time
    from memehound.trader import Trader
    tok = Token(mint="M", symbol="X", price_usd=0.001, liquidity_usd=60_000,
                vol_m5=8000, score=80.0, safety=80, momentum=70, verdict="🟢",
                roundtrip_pct=98.0, decimals=6, shakeout="dipping",
                pair_created_ms=int((time.time() - 300) * 1000))
    t = Trader(cfg, cfg.data_dir)
    now = time.time()
    for i in range(cfg.copy.min_regime_samples):
        mark = t.shadow.mark_price(
            "fresh-green", f"regime{i}", "s", 1.0)
        t.shadow.force_outcome(mark, "p60", price=2.0,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=2.0,
                               observed_at=now + 14400)
    run = asyncio.get_event_loop_policy().new_event_loop().run_until_complete
    run(t.maybe_fresh_green(tok, 80.0))
    assert not t.positions                    # dipping = no entry
    tok.shakeout = "reclaiming"
    run(t.maybe_fresh_green(tok, 80.0))
    assert "M" in t.positions                 # the reclaim is the entry
