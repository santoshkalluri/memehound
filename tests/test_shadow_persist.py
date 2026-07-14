"""Scored shadow marks must outlive the RAM window (SHADOW_MAX ≈ 9h live):
fully-scored marks append to shadow-scored.jsonl, overflow-evicted unscored
marks are banked too, and nothing is written twice."""
import json
import time

from memehound.models import Token
from memehound.trader import SHADOW_MAX, Shadow


def tok(mint="M1", price=1.0):
    return Token(mint=mint, symbol=mint, price_usd=price)


def read(path):
    return [json.loads(ln) for ln in open(path)]


def test_fully_scored_mark_is_banked_once(tmp_path):
    path = tmp_path / "shadow-scored.jsonl"
    sh = Shadow(str(path))
    sh.mark("green", tok())
    sh.marks[0]["t0"] = time.time() - 5 * 3600      # past the +4h checkpoint
    sh.fill({"M1": 2.0})
    rows = read(path)
    assert len(rows) == 1 and rows[0]["kind"] == "green"
    assert rows[0]["p240"] == 2.0
    sh.fill({"M1": 3.0})                             # re-fill: no second write
    assert len(read(path)) == 1


def test_dead_token_zero_score_is_banked(tmp_path):
    path = tmp_path / "shadow-scored.jsonl"
    sh = Shadow(str(path))
    sh.mark("copy-taken", tok("DEAD"))
    sh.marks[0]["t0"] = time.time() - 14400 * 1.5 - 1000   # long past +4h
    sh.fill({"OTHER": 1.0})     # feed alive, no route for DEAD -> scored 0.0
    rows = read(path)
    assert rows[0]["p240"] == 0.0


def test_overflow_evicted_unscored_mark_is_banked(tmp_path):
    path = tmp_path / "shadow-scored.jsonl"
    sh = Shadow(str(path))
    now = time.time()
    for i in range(SHADOW_MAX):                      # window full, all unscored
        sh.marks.append({"mint": f"m{i}", "symbol": "s", "kind": "launch",
                         "t0": now, "p0": 1.0,
                         "p15": None, "p60": None, "p240": None, "f": {}})
    sh.mark("green", tok("OVERFLOW"))
    rows = read(path)
    assert len(rows) == 1 and rows[0]["mint"] == "m0"
    assert rows[0]["evicted_unscored"] == 1
    assert len(sh.marks) == SHADOW_MAX


def test_no_persist_path_stays_silent(tmp_path):
    sh = Shadow()                                    # default: no file
    sh.mark("green", tok())
    sh.marks[0]["t0"] = time.time() - 5 * 3600
    sh.fill({"M1": 2.0})                             # must not raise
    assert sh.marks[0]["p240"] == 2.0


def test_monster_conditions_strict_and_veto():
    from types import SimpleNamespace
    from memehound.trader import monster_conditions
    pos = SimpleNamespace(entry_liq=10_000)
    tok = SimpleNamespace(liquidity_usd=15_000, vol_m5=500.0, tape_organic=70,
                          meta_heat=2)
    tok.buy_ratio_m5 = 0.7
    cond, veto = monster_conditions(pos, tok, "real_theme")
    assert (cond, veto) == (5, False)
    # unknown tape never counts; thinning liquidity never counts
    tok2 = SimpleNamespace(liquidity_usd=8_000, vol_m5=0.0, tape_organic=None,
                           meta_heat=0)
    tok2.buy_ratio_m5 = 0.9
    cond, veto = monster_conditions(pos, tok2, None)
    assert (cond, veto) == (0, False)
    assert monster_conditions(pos, tok, "spam")[1] is True


def test_feed_outage_defers_dead_scoring(tmp_path):
    # empty sweep = the price feed is down: pending marks must NOT be
    # written off as permanent 0.0 misses (that poisons the regime gates)
    sh = Shadow(str(tmp_path / "shadow-scored.jsonl"))
    sh.mark("fresh-green", tok())
    sh.marks[0]["t0"] = time.time() - 14400 * 1.5 - 1000   # past every deadline
    sh.fill({})                                      # outage sweep
    assert sh.marks[0]["p60"] is None and sh.marks[0]["p240"] is None
    sh.fill({"OTHER": 1.0})                          # feed back, M1 unroutable
    assert sh.marks == [] or sh.marks[0]["p240"] is not None  # scored+banked


def test_dead_token_still_scores_zero_when_feed_alive(tmp_path):
    path = tmp_path / "shadow-scored.jsonl"
    sh = Shadow(str(path))
    sh.mark("fresh-green", tok())
    sh.marks[0]["t0"] = time.time() - 14400 * 1.5 - 1000
    sh.fill({"OTHER": 1.0})                          # alive feed, no route M1
    assert read(path)[0]["p240"] == 0.0              # survivor-bias kill kept
