"""War-game the Conviction Engine's graduated exit ladder."""
import time
from types import SimpleNamespace as NS

from memehound.conviction import ConvictionEngine
from memehound.models import Token

NOW = time.time()


def pos(**kw):
    d = dict(mint="M", leader="LEAD", entry_liq=50_000.0, entry_score=70.0,
             peak_price=1.0, conv_trim=False, conv_half=False)
    d.update(kw)
    return NS(**d)


def tok(**kw):
    t = Token(mint="M", score=70.0, liquidity_usd=50_000.0,
              buys_m5=30, sells_m5=20)
    for k, v in kw.items():
        setattr(t, k, v)
    return t


def test_healthy_holds():
    v = ConvictionEngine(None).evaluate(pos(), tok(), price=0.95, now=NOW)
    assert v.action == "hold" and v.score >= 60


def test_liquidity_rug_reflex():
    v = ConvictionEngine(None).evaluate(pos(), tok(liquidity_usd=19_000),
                                        price=0.95, now=NOW)
    assert v.action == "rug-exit"


def test_smart_exodus_exits_or_halves():
    eng = ConvictionEngine(None)
    eng.note_event("M", "LEAD", "SELL", 0.5, NOW - 60)
    eng.note_event("M", "w2", "SELL", 0.4, NOW - 30)
    v = eng.evaluate(pos(), tok(buys_m5=8, sells_m5=32), price=0.7, now=NOW)
    assert v.action in ("exit", "half")
    assert "incl. leader" in v.why


def test_mild_decay_trims_once_then_hysteresis():
    eng = ConvictionEngine(None)
    eng.note_event("M", "w8", "SELL", 0.15, NOW - 90)
    decayed = tok(score=61.0, liquidity_usd=44_000, buys_m5=14, sells_m5=17)
    v = eng.evaluate(pos(), decayed, price=0.78, now=NOW)
    assert v.action == "trim" and 40 <= v.score < 55
    v2 = eng.evaluate(pos(conv_trim=True), decayed, price=0.78, now=NOW)
    assert v2.action == "hold"


def test_deeper_decay_escalates_past_trim():
    eng = ConvictionEngine(None)
    eng.note_event("M", "w8", "SELL", 0.15, NOW - 90)
    eng.note_event("M", "w9", "SELL", 0.4, NOW - 120)
    v = eng.evaluate(pos(conv_trim=True),
                     tok(score=45.0, liquidity_usd=34_000,
                         buys_m5=6, sells_m5=26), price=0.55, now=NOW)
    assert v.action in ("half", "exit")


def test_stale_flow_ages_out():
    eng = ConvictionEngine(None)
    eng.note_event("M", "w1", "SELL", 2.0, NOW - 20 * 60)
    v = eng.evaluate(pos(), tok(), price=0.95, now=NOW)
    assert v.action == "hold" and v.score >= 60


def test_no_flow_info_is_neutral_not_fatal():
    v = ConvictionEngine(None).evaluate(
        pos(entry_liq=0.0, entry_score=0.0), Token(mint="M"), price=0.0,
        now=NOW)
    assert v.action in ("hold", "trim")   # unknowns never force an exit alone
