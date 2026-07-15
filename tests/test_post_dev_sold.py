"""2026-07-14 post-exit bounce recorder for dev-dumps.

Endpoint checks said 20/21 dev-dumped coins flat-lined at our exit price —
but endpoints can't see a bounce that faded in between. Every dev-sold
close now drops a 'post-dev-sold' shadow mark at the booked exit price, so
the existing scorer fills the 15m/1h/4h path and the bounce question gets
answered with data. p0 IS our exit: p240/p0 > 1 means we sold a recovery.
"""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="DUMP", **over):
    fields = dict(mint=mint, symbol="DUMP", price_usd=1.0,
                  liquidity_usd=60_000, score=80.0, safety=80, momentum=70,
                  verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - 300) * 1000))
    fields.update(over)
    return Token(**fields)


def test_dev_sold_close_drops_a_path_mark(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok_(), 0.1, "launch", "", 80.0))
    run(t.close("DUMP", 0.4, "dev-sold", 80.0))
    marks = [m for m in t.shadow.marks if m["kind"] == "post-dev-sold"]
    assert len(marks) == 1
    booked = t.closed[-1].exit_price
    assert marks[0]["p0"] == booked                # p0 = our booked exit
    assert marks[0]["f"]["exit_pnl_usd"] < 0
    assert marks[0]["p240"] is None                # scorer fills the path


def test_other_exit_reasons_do_not_mark(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(tok_(mint="STOP"), 0.1, "launch", "", 80.0))
    run(t.close("STOP", 0.4, "stop-loss", 80.0))
    assert not [m for m in t.shadow.marks if m["kind"] == "post-dev-sold"]


def test_mark_price_dedupes_and_skips_zero(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.shadow.mark_price("post-dev-sold", "M", "M", 1.0)
    t.shadow.mark_price("post-dev-sold", "M", "M", 2.0)   # same mint+kind: no dupe
    t.shadow.mark_price("post-dev-sold", "Z", "Z", 0.0)   # no price: no mark
    ms = [m for m in t.shadow.marks if m["kind"] == "post-dev-sold"]
    assert len(ms) == 1 and ms[0]["p0"] == 1.0
