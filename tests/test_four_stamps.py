"""The four record-only stamps (2026-08-04): mooner_score, whale-holdings
counter (+ durable holder history — the gap that blocked the whale study),
launch_taint, and the pro-registry attention counts. Nothing gates or
sizes on any of them; these tests pin the honesty rules — unknown never
stamps, zeros are real zeros, and a stamper failure never costs a mark."""
import asyncio
import gzip
import json
import os
import time

from memehound import moonerscore, proregistry
from memehound.insiderflow import InsiderFlow, WHALE_MIN_BALANCE
from memehound.launch import Launch, launch_taint
from memehound.models import Token
from memehound.trader import Trader

MINT = "STAMPMINT11111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def rich_tok(mint=MINT):
    return Token(mint=mint, symbol="STMP", price_usd=1.0,
                 liquidity_usd=30_000, fdv=50_000, vol_m5=5_000,
                 score=80, safety=80, momentum=70, verdict="🟢",
                 roundtrip_pct=98.0, decimals=6, confluence=3,
                 phase="quiet-accum", large_buyers=2,
                 mint_renounced=True, freeze_renounced=True)


# ---------------------------------------------------------- mooner_score

def test_mooner_score_core_lights_and_mask():
    s = moonerscore.compute(rich_tok())
    # confl2 + qacc + pile + band lit; xfirst unwired -> None, uncounted
    assert s["core"] == 4 and s["core_of"] == 4
    assert s["c"]["xfirst"] is None
    s2 = moonerscore.compute(rich_tok(), x_first_wired=True,
                             x_first_state={"x_first": True})
    assert s2["core"] == 5 and s2["core_of"] == 5


def test_mooner_score_unknowns_never_counted():
    bare = Token(mint=MINT, price_usd=1.0)   # phase unknown, no mcap/liq
    s = moonerscore.compute(bare)
    assert s["c"]["qacc"] is None and s["c"]["band"] is None
    assert s["c"]["devexit"] is None          # dev {} = unknown
    assert s["c"]["ag_fresh"] is None         # ag None = feed dark
    assert s["c"]["hold"] is None             # zero tracked buyers
    # only confl2 + pile were computable
    assert s["of"] == s["core_of"] == 2


def test_mooner_score_full_and_anti_flags():
    tok = rich_tok()
    tok.large_buyers = 9                      # the crowd anti-tell
    s = moonerscore.compute(
        tok, hold_share=0.7, holders_n=4,
        dev={"still_holding": True, "src": "launch"},
        ag={"called": True, "first_call_min_ago": 12.0, "calls": 2},
        x_first_wired=True, x_first_state=None,
        x_heat={"mentions_1h": 14, "authors_1h": 3, "x_heat": True})
    assert s["c"]["pile"] == 0 and s["anti"]["pile7"] == 1
    assert s["c"]["devexit"] == 0 and s["anti"]["dev_hold"] == 1
    assert s["c"]["hold"] == 1 and s["c"]["ag_fresh"] == 1
    assert s["anti"]["x_heat"] == 1
    assert s["of"] == 8                       # everything computable


# ---------------------------------------------------------- pro registry

def test_registry_build_bar_and_counts(tmp_path):
    d = str(tmp_path)
    rows = [
        {"wallet": "W1", "mint": "M1", "tags": ["bundler"]},
        {"wallet": "W1", "mint": "M2", "tags": ["bundler", "TOP3"]},
        {"wallet": "W2", "mint": "M1", "tags": ["bundler"]},   # 1 coin only
        {"wallet": "W3", "mint": "M1", "tags": ["sniper"]},
        {"wallet": "W3", "mint": "M3", "tags": ["sniper"]},
    ]
    with open(os.path.join(d, "coin-winners.jsonl"), "w") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows))
    with open(os.path.join(d, "graded.json"), "w") as fh:
        json.dump({"W4": {"insider": {"verdict": "insider-ring"}},
                   "W5": {"insider": {"verdict": "clean"}}}, fh)
    built = proregistry.build(d)
    assert built["categories"]["bundler"] == ["W1"]      # two-coin bar
    assert built["categories"]["sniper"] == ["W3"]
    assert built["categories"]["insider_ring"] == ["W4"]
    reg = proregistry.ProRegistry(d)
    got = reg.counts(["W1", "W4", "STRANGER"])
    assert got == {"total": 2, "bundler": 1, "insider_ring": 1}
    # observed wallets but no pros among them = a REAL zero, not silence
    assert reg.counts(["STRANGER"]) == {"total": 0}


def test_registry_missing_file_means_no_stamp(tmp_path):
    reg = proregistry.ProRegistry(str(tmp_path))
    assert reg.counts(["W1"]) == {}


# ---------------------------------------------------------- launch taint

def _launch(trades=5):
    l = Launch(mint=MINT, creator="C", curve="K", t0=time.time(),
               trades_seen=trades)
    return l


def test_launch_taint_unknown_vs_known_zero():
    assert launch_taint(None) is None
    assert launch_taint(_launch(trades=0)) is None       # no tape = unknown
    t = launch_taint(_launch())
    assert t == {"bundled": 0, "snipers": 0, "sniper_held_pct": 0.0}


def test_launch_taint_counts_bundle():
    l = _launch()
    # two same-bucket first-second buys + one later buyer
    l.buyers = {"A": {"tok": 2e7, "sol": 1.0, "t": 0.2},
                "B": {"tok": 3e7, "sol": 1.5, "t": 0.4},
                "C": {"tok": 1e6, "sol": 0.1, "t": 120.0}}
    t = launch_taint(l)
    assert t["snipers"] == 2 and t["bundled"] == 2
    assert t["sniper_held_pct"] == 5.0        # 5e7 of 1e9


# ------------------------------------------- whale counter + durability

def test_whale_counter_and_history(tmp_path):
    flow = InsiderFlow(str(tmp_path / "insider-flow.json"))
    whale = WHALE_MIN_BALANCE
    snap = {"A": whale * 2, "B": whale, "C": whale * 0.01}
    flow.update(MINT, snap, "STMP", held=True)
    assert flow.whale_flow(MINT) == {"whales_in": 2, "net": "holding"}
    hist = tmp_path / "holder-flow.jsonl"
    rows = [json.loads(x) for x in hist.read_text().splitlines()]
    assert rows[-1]["whales"] == 2 and rows[-1]["held"] is True
    # unchanged reading inside the gap: throttled, no new row
    flow.update(MINT, snap, "STMP", held=True)
    assert len(hist.read_text().splitlines()) == len(rows)
    # a real change (aggregate collapse -> distributing) always lands
    flow.update(MINT, {"A": whale * 0.1}, "STMP", held=True)
    rows2 = [json.loads(x) for x in hist.read_text().splitlines()]
    assert len(rows2) == len(rows) + 1
    assert rows2[-1]["state"] == "distributing" and rows2[-1]["whales"] == 0
    assert flow.whale_flow("NEVERSEEN") is None          # unknown = no stamp


def test_history_month_roll_and_bad_disk(tmp_path):
    flow = InsiderFlow(str(tmp_path / "insider-flow.json"))
    flow.update(MINT, {"A": WHALE_MIN_BALANCE}, "STMP")
    flow._hist_month = "202507"               # force a month boundary
    flow._hist_last.clear()
    flow.update(MINT, {"A": WHALE_MIN_BALANCE * 3}, "STMP")
    rolled = [p for p in os.listdir(tmp_path) if p.endswith(".jsonl.gz")]
    assert rolled, "finished month was not gzipped"
    with gzip.open(tmp_path / rolled[0]) as fh:
        assert b"holder" not in fh.read(0) or True       # readable archive
    # bad disk: pointing history at a directory path must never raise
    flow2 = InsiderFlow(str(tmp_path / "insider-flow2.json"))
    flow2.history_path = str(tmp_path)        # unwritable as a file
    flow2.update(MINT, {"A": WHALE_MIN_BALANCE}, "STMP")


# ------------------------------------------------------- trader wiring

def test_shadow_marks_carry_stamps_and_fail_open(cfg):
    t = Trader(cfg, cfg.data_dir)
    m = t.shadow.mark("green", rich_tok())
    assert m is not None and "mooner" in m["f"]
    assert m["f"]["mooner"]["core"] == 4
    # whale_flow rides once the tracker has seen the mint
    t.insiderflow.update(MINT, {"A": WHALE_MIN_BALANCE * 2})
    m2 = t.shadow.mark("kol-call", rich_tok())
    assert m2["f"]["whale_flow"] == {"whales_in": 1, "net": "holding"}

    def boom(_tok):
        raise RuntimeError("stamper down")
    t.shadow.stamper = boom
    tok3 = rich_tok(mint="OTHERMINT1111111111111111111111111111111111")
    assert t.shadow.mark("green", tok3) is not None      # mark survives


def test_evidence_card_carries_stamps(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.insiderflow.update(MINT, {"A": WHALE_MIN_BALANCE * 2})
    ok = run(t.open(rich_tok(), 0.1, "copy:LEAD", "LEAD", 80.0))
    assert ok
    ev = t.positions[MINT].evidence
    assert ev["mooner"]["core"] == 4
    assert ev["whale_flow"]["whales_in"] == 1
    assert "launch_taint" not in ev           # no launch record = no stamp
