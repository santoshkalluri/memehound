"""max-hold CLOCK removal (owner decision, 2026-08-08).

The 6h max-hold was a pure timer, not evidence — it came from the first
commit, was never reviewed, and ended only ~3% of closes. It is now DISABLED
by config (`exits.max_hold_min: 0`) rather than deleted, so it is one line to
restore. `0` (also None/absent) means "no time limit — never exit on the
clock".

The one catastrophic failure mode is getting the sense backwards: if `0` were
read as "expired at 0 minutes" the ladder would close EVERY position on the
first tick. `test_disabled_does_not_instantly_close_a_fresh_position` pins that
explicitly. The re-look arm-B 4h box died with its experiment (the A/B
graduated 2026-08-12); its test now pins the box DEAD.
"""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="MHOLD", symbol="MH", **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=80.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - 3600) * 1000))
    fields.update(over)
    return Token(**fields)


def trader_(cfg, **exits) -> Trader:
    # conviction off isolates the clock from the graduated exits; a +5% price
    # sits above the stop and break-even and below every take-profit rung, so
    # in these tests ONLY the max-hold branch can act.
    cfg._d["exits"]["conviction"] = False
    for k, v in exits.items():
        cfg._d["exits"][k] = v
    return Trader(cfg, cfg.data_dir)


# --------------------------------------------------- general clock disabled

def test_disabled_never_exits_on_time(cfg):
    """A position aged well past the old 6h stays open when nothing else fires."""
    t = trader_(cfg, max_hold_min=0)
    run(t.open(tok_(mint="AGED"), 0.06, "copy:W1", "W1", 80.0))
    pos = t.positions["AGED"]
    pos.opened = time.time() - 7 * 3600          # 7h: an hour past the old clock
    run(t._exit_ladder("AGED", pos, tok_(mint="AGED"),
                        pos.entry_price * 1.05, 80.0, time.time()))
    assert "AGED" in t.positions                 # no clock -> still riding


def test_disabled_does_not_instantly_close_a_fresh_position(cfg):
    """THE catastrophic failure mode: `0` must mean 'no limit', never
    'expired at minute 0'. A brand-new position must survive the tick."""
    t = trader_(cfg, max_hold_min=0)
    run(t.open(tok_(mint="FRESH"), 0.06, "copy:W1", "W1", 80.0))
    pos = t.positions["FRESH"]
    pos.opened = time.time()                     # age ~0
    run(t._exit_ladder("FRESH", pos, tok_(mint="FRESH"),
                        pos.entry_price * 1.05, 80.0, time.time()))
    assert "FRESH" in t.positions                # a backwards `0` would kill it


def test_disabled_via_none_never_exits(cfg):
    """None / absent is treated the same as 0 — no divide-by-zero, no exit."""
    t = trader_(cfg, max_hold_min=None)
    run(t.open(tok_(mint="NONEM"), 0.06, "copy:W1", "W1", 80.0))
    pos = t.positions["NONEM"]
    pos.opened = time.time() - 9 * 3600
    run(t._exit_ladder("NONEM", pos, tok_(mint="NONEM"),
                        pos.entry_price * 1.05, 80.0, time.time()))
    assert "NONEM" in t.positions


# ------------------------------------------------ clock still works at 360

def test_clock_still_fires_when_configured(cfg):
    """The rule is disabled, not deleted: max_hold_min=360 still exits at 6h."""
    t = trader_(cfg, max_hold_min=360, leader_keep=False)
    run(t.open(tok_(mint="OLD"), 0.06, "copy:W1", "W1", 80.0))
    pos = t.positions["OLD"]
    pos.opened = time.time() - 6.1 * 3600
    run(t._exit_ladder("OLD", pos, tok_(mint="OLD"),
                        pos.entry_price * 1.05, 80.0, time.time()))
    assert "OLD" not in t.positions
    assert t.closed[-1].exit_reason == "max-hold"


# ------------------------------ the arm-B box died with the graduation

def test_relook_box_died_with_the_ab_graduation(cfg):
    """GRADUATED 2026-08-12: the arm-B 4h box is dead (6 fires, all
    second-look, net -$0.85). Even a position still carrying an old arm-B
    stamp rides past 4h with the general clock off — revival positions
    leave on evidence (their lane stop is -40 now), never on a box."""
    t = trader_(cfg, max_hold_min=0, slow_max_hold_h=0, relook_ab=True)
    run(t.open(tok_(mint="RLBOX"), 0.06, "re-look:stack", "", 80.0))
    pos = t.positions["RLBOX"]
    assert pos.relook_arm == ""                  # the A/B deals no arms now
    pos.relook_arm = "b"                         # in-flight stamp from before
    pos.opened = time.time() - 4.1 * 3600
    run(t._exit_ladder("RLBOX", pos, tok_(mint="RLBOX"),
                        pos.entry_price * 1.01, 80.0, time.time()))
    assert "RLBOX" in t.positions                # no box — still riding
