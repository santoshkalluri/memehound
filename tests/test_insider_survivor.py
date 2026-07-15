"""2026-07-14 insider-survivor recorder (record-only, no trading).

HBULL (7V6Sk63y…): dev bought 26.178 SOL — binned by max_dev_buy_sol at
minute 0 — then survived, went 🟢 at 2.2h and did 2.45x. Our corpus says
25+ SOL dev buys graduate at 9x the base rate AND rug 32% of the time: a
minute-zero cap can't split them, a survivor watch can. These marks are the
evidence a future entry lane will be sized from.
"""
import time

from memehound.launch import Launch, LaunchLane
from memehound.models import Token
from memehound.trader import Trader


def make_launch(**kw):
    d = dict(mint="HBULL", creator="C", curve="X", t0=time.time() - 180,
             dev_buy_sol=26.178, sol_raised=68.61, symbol="HBULL")
    d.update(kw)
    return Launch(**d)


def lane_(cfg):
    return LaunchLane(cfg, rpc=None, trader=Trader(cfg, cfg.data_dir),
                      log=lambda *_: None)


def green_tok(mint="HBULL", age_h=2.5):
    return Token(mint=mint, symbol="HBULL", price_usd=0.00096,
                 liquidity_usd=15_000, score=85.0, safety=80, momentum=70,
                 verdict="🟢",
                 pair_created_ms=int((time.time() - age_h * 3600) * 1000))


def test_dev_buy_only_disqualification_joins_the_watch(cfg):
    lane = lane_(cfg)
    lane._insider_watch_note(make_launch(), cfg.launch)
    assert "HBULL" in lane.insider_watch
    assert lane.insider_watch["HBULL"]["dev_buy"] == 26.178


def test_other_failures_do_not_join(cfg):
    lane = lane_(cfg)
    # dev buy huge AND nobody came: not a pure dev-buy disqualification
    lane._insider_watch_note(make_launch(mint="EMPTY", sol_raised=0.5),
                             cfg.launch)
    assert "EMPTY" not in lane.insider_watch
    # sweet-spot dev buy: not this cohort at all
    lane._insider_watch_note(make_launch(mint="NORMAL", dev_buy_sol=1.0),
                             cfg.launch)
    assert "NORMAL" not in lane.insider_watch


def test_dev_sell_evicts_the_thesis(cfg):
    lane = lane_(cfg)
    l = make_launch()
    lane._insider_watch_note(l, cfg.launch)
    assert "HBULL" in lane.insider_watch
    l.dev_sold = True
    lane._insider_watch_note(l, cfg.launch)
    assert "HBULL" not in lane.insider_watch


def test_green_after_2h_records_the_survivor(cfg):
    lane = lane_(cfg)
    lane.insider_watch["HBULL"] = {"t0": time.time() - 2.2 * 3600,
                                   "dev_buy": 26.178, "raised": 68.61,
                                   "sym": "HBULL"}
    lane.insider_survivor_check(green_tok())
    marks = [m for m in lane.trader.shadow.marks
             if m["kind"] == "insider-survivor"]
    assert len(marks) == 1
    assert marks[0]["f"]["dev_buy"] == 26.178
    assert marks[0]["f"]["age_at_mark_h"] >= 2.0
    assert "HBULL" not in lane.insider_watch       # one mark per launch


def test_green_before_2h_waits(cfg):
    lane = lane_(cfg)
    lane.insider_watch["HBULL"] = {"t0": time.time() - 0.5 * 3600,
                                   "dev_buy": 26.178, "raised": 68.61,
                                   "sym": "HBULL"}
    lane.insider_survivor_check(green_tok())
    assert not [m for m in lane.trader.shadow.marks
                if m["kind"] == "insider-survivor"]
    assert "HBULL" in lane.insider_watch           # still watching


def test_watch_is_capped(cfg):
    lane = lane_(cfg)
    now = time.time()
    for i in range(55):
        lane._insider_watch_note(
            make_launch(mint=f"M{i}", t0=now - 180 - i), cfg.launch)
    assert len(lane.insider_watch) == 50
    assert "M54" not in lane.insider_watch         # oldest t0 evicted
    assert "M0" in lane.insider_watch
