"""Tape-unknown gate (2026-07-28): the 🟢 verdict deliberately lets
tape_organic None pass the manufactured-tape check (unknown-not-guilty is
radar doctrine) — but fresh-green GATES on tape organics, so in tape-starved
hours the lane bought blind: starved fresh-green entries measured -$72 net
at 29% wr vs fed +$9 at 50% (z=+2.0, re-derived from the ledgers + governor
event replay). score.organic_unknown_passes false = unknown is not-passed
on the LANE only; the radar verdict path is untouched."""
import asyncio
import time

from memehound.models import Token
from memehound.safety import score as safety_score
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


class Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


def green(tape_organic=None, **over):
    fields = dict(mint="FRESHG1", symbol="Fresh", price_usd=4.3e-05,
                  liquidity_usd=30_000.0, vol_m5=3_000.0, score=87.0,
                  safety=93, momentum=84, verdict="🟢", roundtrip_pct=97.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  dex="pumpswap", pair_address="POOLPAIR", seen_at=time.time(),
                  tape_organic=tape_organic,
                  pair_created_ms=int((time.time() - 13 * 60) * 1000))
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


def lane(a):
    return [r for r in a.rows if r["action"] == "fresh-green"]


def make(cfg, unknown_passes):
    cfg.score._d["organic_unknown_passes"] = unknown_passes
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    return t, a


def test_legacy_true_lets_unknown_enter(cfg):
    t, a = make(cfg, unknown_passes=True)
    run(t.maybe_fresh_green(green(tape_organic=None), 80.0))
    assert "FRESHG1" in t.positions
    assert lane(a)[-1]["decision"] == "enter"


def test_flag_false_refuses_unknown_with_audit_row(cfg):
    t, a = make(cfg, unknown_passes=False)
    run(t.maybe_fresh_green(green(tape_organic=None), 80.0))
    assert "FRESHG1" not in t.positions
    row = lane(a)[-1]
    assert row["decision"] == "skip" and row["reason"] == "tape-organic-unknown"


def test_flag_false_still_marks_the_shadow(cfg):
    t, _ = make(cfg, unknown_passes=False)
    before = len(t.shadow.marks)
    run(t.maybe_fresh_green(green(tape_organic=None), 80.0))
    marks = [m for m in t.shadow.marks[before:] if m["mint"] == "FRESHG1"]
    assert marks and marks[-1]["kind"] == "fresh-green"


def test_flag_false_known_organic_still_enters(cfg):
    t, a = make(cfg, unknown_passes=False)
    run(t.maybe_fresh_green(green(tape_organic=85.0), 80.0))
    assert "FRESHG1" in t.positions
    assert lane(a)[-1]["decision"] == "enter"


def test_radar_verdict_keeps_unknown_not_guilty(cfg):
    """The flag must NOT leak into the general radar scoring: with the lane
    flag OFF, a token scores the SAME verdict whether its tape is unknown
    or affirmatively organic."""
    cfg.score._d["organic_unknown_passes"] = False
    unknown = green(tape_organic=None, verdict="")
    known = green(tape_organic=85.0, verdict="")
    safety_score(unknown, cfg)
    safety_score(known, cfg)
    assert unknown.verdict == known.verdict
