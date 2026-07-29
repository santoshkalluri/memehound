"""Market-structure engine: size classes, flow ledger, phase model,
and the KOL call-book (spec 2026-07-08, recording-only phase)."""
import json
import sqlite3
import time
from types import SimpleNamespace

from memehound.kolbook import KolBook
from memehound.marketstructure import (classify_phase, flow_metrics,
                                       trade_class, wallet_class)
from memehound.models import Token, WalletEvent
from memehound.trader import Shadow

M = "M" * 40


def _trade(wallet, side, sol, ts=0.0):
    return {"wallet": wallet, "side": side, "usd": sol * 80, "amt": sol,
            "ts": ts}


def test_trade_and_wallet_classes():
    assert trade_class(0.3) == "shrimp"
    assert trade_class(2.0) == "fish"
    assert trade_class(10.0) == "dolphin"
    assert trade_class(30.0) == "whale"
    evs = [WalletEvent(wallet="w", side="BUY", mint="m", token_amount=1,
                       sol_amount=s, sig="s", ts=i)
           for i, s in enumerate([6, 7, 8, 9, 10])]
    assert wallet_class(evs) == "dolphin"
    assert wallet_class(evs[:3]) == "unknown"      # <5 buys = no identity


def test_flow_metrics_nets_by_class_and_dedups_whales():
    trades = [
        _trade("whaleA", "buy", 30.0),
        _trade("whaleB", "buy", 40.0),
        _trade("dolph1", "buy", 10.0),
        _trade("shrimp", "buy", 0.5),
        _trade("whaleA", "sell", 26.0),    # partial whale-size sell
        _trade("fish1", "sell", 2.0),
    ]
    flow = flow_metrics(trades)
    assert flow["whale_net_sol"] == 44.0           # 30+40-26
    assert flow["dolphin_net_sol"] == 10.0
    assert flow["large_net_sol"] == 54.0
    assert flow["large_buyers"] == 3
    assert flow["flow_breadth"] == 4
    # whaleA and whaleB are one entity -> one whale opinion
    same = lambda a, b: {a, b} <= {"whaleA", "whaleB"}
    assert flow_metrics(trades, same_entity=same)["large_buyers"] == 2


def test_phase_model_volume_qualified():
    accum = {"large_net_sol": 20.0, "large_buyers": 3, "flow_breadth": 6,
             "whale_net_sol": 15.0, "dolphin_net_sol": 5.0}
    # large net-buying, quiet price, quiet volume -> loading
    assert classify_phase(accum, chg_h1=5.0, vol_m5=100,
                          vol_h1=2000) == "quiet-accum"
    # same flow + volume expanding + crowd arriving -> ignition
    ignite = dict(accum, flow_breadth=20)
    assert classify_phase(ignite, chg_h1=10.0, vol_m5=1000,
                          vol_h1=2000) == "ignition"
    # price already ran with whales still net-long -> markup
    assert classify_phase(accum, chg_h1=80.0, vol_m5=1000,
                          vol_h1=2000) == "markup"
    # whales net-selling INTO strength -> distribution (phase, not alarm)
    dist = {"large_net_sol": -15.0, "large_buyers": 0, "flow_breadth": 8}
    assert classify_phase(dist, chg_h1=30.0, vol_m5=500,
                          vol_h1=2000) == "distribution"
    assert classify_phase(dist, chg_h1=-20.0, vol_m5=100,
                          vol_h1=2000) == "decline"
    # thin tape is never treated as guilty
    assert classify_phase(accum, 5.0, 100, 2000,
                          min_trades_met=False) == "unknown"
    assert classify_phase(None, 5.0, 100, 2000) == "unknown"


def test_shadow_mark_carries_phase_features():
    tok = Token(mint=M, symbol="X", price_usd=1.0)
    tok.phase = "quiet-accum"
    tok.whale_net_sol = 42.0
    tok.large_buyers = 3
    sh = Shadow()
    sh.mark("phase-quiet-accum", tok)
    f = sh.marks[-1]["f"]
    assert f["phase"] == "quiet-accum"
    assert f["whale_net"] == 42.0
    assert f["large_buyers"] == 3


# ------------------------------------------------------------- kol book

def _events_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("create table events (id integer primary key autoincrement,"
                "t real, stage text, mint text, payload_json text)")
    for t, handle, mint in rows:
        con.execute("insert into events (t, stage, mint, payload_json) "
                    "values (?, 'gmgn_x', ?, ?)",
                    (t, mint, json.dumps({"screen_name": handle,
                                          "token_address": mint})))
    con.commit()
    con.close()


def test_kolbook_marks_fresh_calls_and_dedups(tmp_path):
    now = time.time()
    db = str(tmp_path / "events.db")
    evm = "0x" + "a" * 40
    _events_db(db, [
        (now - 5, "alphakol", M),
        (now - 4, "alphakol", M),          # duplicate call: deduped
        (now - 3, "evmguy", evm),          # not our chain
        (now - 2000, "stale", M),          # too old: t0 would lie
    ])
    book = KolBook(db, str(tmp_path))
    book._cursor_t = now - 100             # look back into the fixture rows
    tok = Token(mint=M, symbol="X", price_usd=1.0)
    sh = Shadow()
    marked = book.poll({M: tok}, sh, now=now)
    assert marked == 1
    assert sh.marks[-1]["kind"] == "kol-call"
    assert sh.marks[-1]["f"]["kol"] == "alphakol"
    # unknown/unpriced tokens are skipped, never invented
    book2 = KolBook(db, str(tmp_path))
    book2._cursor_t = now - 100
    assert book2.poll({}, Shadow(), now=now) == 0


def test_kolbook_attributes_at_full_shadow_window(tmp_path):
    """At SHADOW_MAX the window evicts one mark per append, so len(marks)
    never grows — the old `len > before` guard silently skipped handle
    attribution, calls_marked, and the audit row for EVERY call once the
    window filled (live: calls_marked 0 vs calls_seen 821). The mark's
    return value is the truth, not the list length."""
    from memehound.trader import SHADOW_MAX

    now = time.time()
    db = str(tmp_path / "events.db")
    _events_db(db, [(now - 5, "alphakol", M)])
    book = KolBook(db, str(tmp_path))
    book._cursor_t = now - 100
    tok = Token(mint=M, symbol="X", price_usd=1.0)
    sh = Shadow()
    for i in range(SHADOW_MAX):            # permanently-full window (live
        sh.marks.append({"mint": f"f{i}", "symbol": "s", "kind": "launch",
                         "t0": now - 7 * 3600, "p0": 1.0, "p15": 1.0,
                         "p60": 1.0, "p240": 1.0, "f": {}})
    marked = book.poll({M: tok}, sh, now=now)
    assert marked == 1
    assert book.calls_marked == 1
    kol_marks = [m for m in sh.marks if m["kind"] == "kol-call"]
    assert kol_marks and kol_marks[-1]["f"]["kol"] == "alphakol"


def test_kolbook_ranks_free_pass_and_fade(tmp_path):
    book = KolBook(str(tmp_path / "none.db"), str(tmp_path))
    sh = Shadow()
    now = time.time()
    for i in range(6):                      # winner KOL: 5/6 up after call
        sh.marks.append({"mint": f"a{i}", "symbol": "s", "kind": "kol-call",
                         "t0": now - i, "p0": 1.0, "p15": 1.0,
                         "p60": 2.0 if i else 0.5, "p240": 1.0,
                         "f": {"kol": "goodkol"}})
    for i in range(6):                      # top-marker: 0/6
        sh.marks.append({"mint": f"b{i}", "symbol": "s", "kind": "kol-call",
                         "t0": now - i, "p0": 1.0, "p15": 1.0,
                         "p60": 0.4, "p240": 1.0, "f": {"kol": "dumpkol"}})
    sh.marks.append({"mint": "c", "symbol": "s", "kind": "kol-call",
                     "t0": now, "p0": 1.0, "p15": 1.0, "p60": 2.0,
                     "p240": 1.0, "f": {"kol": "newkol"}})   # n=1: no record
    book.export(sh, now)
    out = json.load(open(tmp_path / "kol-book-x.json"))
    assert "goodkol" in out["free_pass"]
    assert "dumpkol" in out["fade"]
    assert "newkol" not in out["free_pass"] + out["fade"]   # below MIN_CALLS
    good = next(h for h in out["handles"] if h["handle"] == "goodkol")
    assert good["n"] == 6 and good["hit60"] > 0.8
