"""Trader database: tiers from chain-proven stats, tape inflow, the lane."""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader
from memehound.traderdb import TraderDB


def graded_row(closed, wins, net, passed=False):
    wr = wins / closed if closed else 0.0
    return {"closed_trades": closed, "wins": wins, "net_sol": net,
            "win_rate": wr, "passed": passed, "at": time.time()}


def db():
    return TraderDB({
        "PASSER": graded_row(5, 4, 2.0, passed=True),
        "PROVEN": graded_row(6, 4, 1.2),          # meets bar though not flagged
        "PROMISING": graded_row(3, 2, 0.4),
        "LOSER": graded_row(5, 1, -2.0),
        "NOISE": graded_row(1, 0, -0.01),
        "BOT": graded_row(0, 0, 0.0),
    })


def test_tiers_from_stats():
    d = db()
    assert d.tier("PASSER") == "proven"
    assert d.tier("PROVEN") == "proven"
    assert d.tier("PROMISING") == "promising"
    assert d.tier("LOSER") == "loser"
    assert d.tier("NOISE") is None and d.tier("BOT") is None
    c = d.counts()
    assert (c["proven"], c["promising"], c["loser"], c["graded"]) == (2, 1, 1, 6)


def test_inflow_crosses_tape_with_db():
    trades = [
        {"wallet": "PASSER", "side": "buy", "usd": 120.0},
        {"wallet": "PASSER", "side": "buy", "usd": 80.0},
        {"wallet": "PROVEN", "side": "buy", "usd": 50.0},
        {"wallet": "PROVEN", "side": "sell", "usd": 999.0},   # sells don't count
        {"wallet": "PROMISING", "side": "buy", "usd": 10.0},
        {"wallet": "LOSER", "side": "buy", "usd": 30.0},
        {"wallet": "RANDO", "side": "buy", "usd": 500.0},
    ]
    f = db().inflow(trades)
    assert f["proven"] == {"PASSER": 200.0, "PROVEN": 50.0}
    assert f["usd"] == 250.0 and f["promising"] == 1 and f["dumb"] == 1


def inflow_tok(proven=2, dumb=0, **kw):
    t = Token(mint="M", symbol="X", price_usd=0.001, liquidity_usd=60_000,
              vol_m5=8000, score=80.0, safety=80, momentum=70, verdict="🟢",
              roundtrip_pct=98.0, decimals=6,
              inflow_proven={f"W{i}": 50.0 for i in range(proven)},
              inflow_dumb=dumb, **kw)
    return t


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_smart_inflow_lane_enters_paper(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_smart_inflow(inflow_tok(), 80.0))
    assert "M" in t.positions
    assert t.positions["M"].reason.startswith("inflow:")
    assert any(m["kind"] == "smart-inflow" for m in t.shadow.marks)


def test_smart_inflow_needs_quorum_and_safety(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_smart_inflow(inflow_tok(proven=1), 80.0))
    assert not t.positions                          # 1 wallet is an opinion
    bad = inflow_tok()
    bad.verdict, bad.safety = "🔴", 10.0
    run(t.maybe_smart_inflow(bad, 80.0))
    assert not t.positions                          # gated, but…
    assert any(m["kind"] == "smart-inflow" for m in t.shadow.marks)  # …measured


def test_dumb_inflow_penalizes_momentum(cfg):
    from memehound import safety
    crowded = inflow_tok(proven=0, dumb=4, mint_renounced=True,
                         freeze_renounced=True, rug_score=0.0)
    clean = inflow_tok(proven=0, dumb=0, mint_renounced=True,
                       freeze_renounced=True, rug_score=0.0)
    safety.score(crowded, cfg)
    safety.score(clean, cfg)
    assert crowded.momentum < clean.momentum
