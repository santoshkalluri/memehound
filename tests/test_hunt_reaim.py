"""C3 HUNT RE-AIM (plan-grader-overhaul-2026-08-11 §5, gate PASSED —
research/hunt-band-backtest-2026-08-12.md): behind scout.hunt_reaim the
winner channel samples the 100-500% gain band (6.4% pass rate) instead of
the +1,830-2,000% dead zone (3.2%; >2,000% graded 0-for-42), smallest
gain first. The 2,000% cap stays a hard wall; the approved starvation
fallback is the hunt_band_max_pct knob (500 -> 1000)."""
from memehound import scout
from memehound.models import Token


def tok(mint, symbol, liq=50000, vol_h1=9000, chg_h1=0.0, chg_h24=0.0,
        pair="P"):
    return Token(mint=mint, symbol=symbol, pair_address=pair,
                 liquidity_usd=liq, vol_h1=vol_h1,
                 chg_h1=chg_h1, chg_h24=chg_h24)


def test_flag_defaults_off_and_legacy_ranking_untouched(cfg):
    assert cfg.scout.hunt_reaim is False
    assert cfg.scout.hunt_band_min_pct == 100
    assert cfg.scout.hunt_band_max_pct == 500
    tokens = {
        "fresh": tok("fresh", "FRESH", chg_h1=60, chg_h24=10),
        "stale": tok("stale", "STALE", chg_h1=2, chg_h24=150),
        "dead": tok("dead", "DEAD", chg_h1=50, chg_h24=1900),
    }
    w = scout.pick_winners(tokens, cfg.scout)
    # legacy: biggest fresh pump first — the 1,900% top-of-book coin not
    # only QUALIFIES, it outranks everything (the dead zone the re-aim
    # exists to leave)
    assert [t.symbol for t in w] == ["DEAD", "FRESH", "STALE"]


def test_reaim_samples_the_band_smallest_gain_first(cfg):
    cfg._d["scout"]["hunt_reaim"] = True
    cfg._d["scout"]["winners_to_sample"] = 6
    tokens = {
        "small": tok("small", "SMALL", chg_h1=2, chg_h24=150),
        "mid": tok("mid", "MID", chg_h1=3, chg_h24=420),
        "under": tok("under", "UNDER", chg_h1=40, chg_h24=90),   # below 100
        "dead": tok("dead", "DEAD", chg_h1=50, chg_h24=1900),    # dead zone
        "over": tok("over", "OVER", chg_h1=100, chg_h24=2400),   # > cap
        "fresh": tok("fresh", "FRESH", chg_h1=180, chg_h24=20),  # live pump
        "thin": tok("thin", "THIN", liq=2000, chg_h1=200, chg_h24=0),
        "quiet": tok("quiet", "QUIET", vol_h1=100, chg_h1=200, chg_h24=0),
    }
    w = scout.pick_winners(tokens, cfg.scout)
    # only the 100-500 band; fresh h1 pumps first, then SMALLEST gain first
    # (the backtest gradient: 100-300% graded 9.5%, 300-500% 4.9%)
    assert [t.symbol for t in w] == ["FRESH", "SMALL", "MID"]


def test_reaim_band_bounds_are_inclusive(cfg):
    cfg._d["scout"]["hunt_reaim"] = True
    tokens = {"lo": tok("lo", "LO", chg_h24=100.0),
              "hi": tok("hi", "HI", chg_h24=500.0),
              "out": tok("out", "OUT", chg_h24=500.1)}
    got = {t.symbol for t in scout.pick_winners(tokens, cfg.scout)}
    assert got == {"LO", "HI"}


def test_fallback_knob_widens_to_1000(cfg):
    cfg._d["scout"]["hunt_reaim"] = True
    cfg._d["scout"]["hunt_band_max_pct"] = 1000     # approved starvation
    tokens = {"w": tok("w", "WIDE", chg_h24=800)}   # fallback, knob-only
    assert [t.symbol for t in scout.pick_winners(tokens, cfg.scout)] \
        == ["WIDE"]


def test_the_2000_pct_cap_is_a_hard_wall_over_any_knob(cfg):
    cfg._d["scout"]["hunt_reaim"] = True
    cfg._d["scout"]["hunt_band_max_pct"] = 999_999  # cap must still clamp
    tokens = {"x": tok("x", "X", chg_h24=2300),
              "ok": tok("ok", "OK", chg_h24=1500)}
    assert [t.symbol for t in scout.pick_winners(tokens, cfg.scout)] \
        == ["OK"]
