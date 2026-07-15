"""insider-flow tracker: classifier, persistence, re-look veto, alerts, discord."""
import json
import os

import pytest

from memehound import insiderflow
from memehound.insiderflow import InsiderFlow, classify


# --------------------------------------------------------------- classifier
def test_accumulating():
    prev = {"a": 100, "b": 100, "c": 100}
    cur = {"a": 120, "b": 110, "c": 105}      # +11.7% aggregate
    state, _ = classify(prev, cur)
    assert state == "accumulating"


def test_holding_within_epsilon():
    prev = {"a": 100, "b": 100}
    cur = {"a": 101, "b": 99}                 # flat
    state, _ = classify(prev, cur)
    assert state == "holding"


def test_distributing():
    prev = {"a": 100, "b": 100, "c": 100}
    cur = {"a": 80, "b": 85, "c": 90}         # -15% aggregate
    state, _ = classify(prev, cur)
    assert state == "distributing"


def test_shell_exit_two_step():
    # step 1: holder A sheds ~all its bag, fresh wallet Z appears with ≈ it
    prev = {"A": 1000, "b": 200, "c": 200}
    cur = {"A": 50, "b": 200, "c": 200, "Z": 940}
    state, detail = classify(prev, cur)
    assert state == "shell-exit"
    assert detail["from"] == "A" and detail["to"] == "Z"
    # step 2: the fresh wallet now bleeds -> confirmed selling
    nxt = {"A": 50, "b": 200, "c": 200, "Z": 400}
    state2, _ = classify(cur, nxt, prev_state="shell-exit")
    assert state2 == "shell-exit-selling"


def test_no_signal_from_missing_data():
    assert classify(None, {"a": 1})[0] == "holding"
    assert classify({"a": 1}, {})[0] == "holding"
    assert classify({}, {"a": 1})[0] == "holding"


def test_noise_stays_holding():
    prev = {"a": 100, "b": 100, "c": 100}
    cur = {"a": 101, "b": 98, "c": 100}       # ±2% wobble
    assert classify(prev, cur)[0] == "holding"


# --------------------------------------------------------------- state machine
def test_update_and_state(tmp_path):
    fl = InsiderFlow(str(tmp_path / "flow.json"))
    fl.update("mint1", {"a": 100, "b": 100})
    st, _ = fl.update("mint1", {"a": 70, "b": 70})   # -30%
    assert st == "distributing"
    assert fl.state("mint1") == "distributing"


def test_transition_edge_detection(tmp_path):
    fl = InsiderFlow(str(tmp_path / "flow.json"))
    assert fl.transitioned_to_alert("m", "holding", "distributing") is True
    assert fl.transitioned_to_alert("m", "distributing", "shell-exit") is False
    assert fl.transitioned_to_alert("m", "holding", "accumulating") is False


def test_persistence_roundtrip(tmp_path):
    p = str(tmp_path / "flow.json")
    fl = InsiderFlow(p)
    fl.update("mint1", {"a": 100})
    fl.update("mint1", {"a": 60})
    fl.save()
    fl2 = InsiderFlow(p)
    assert fl2.state("mint1") == "distributing"


def test_prune_stale(tmp_path):
    p = str(tmp_path / "flow.json")
    fl = InsiderFlow(p)
    fl.mints["old"] = {"snaps": [], "state": "holding", "detail": {},
                       "t": 0.0, "symbol": "OLD"}
    fl.update("fresh", {"a": 1})
    fl.save()
    fl2 = InsiderFlow(p)
    assert "old" not in fl2.mints and "fresh" in fl2.mints


def test_history_ring_bounded(tmp_path):
    fl = InsiderFlow(str(tmp_path / "flow.json"))
    for i in range(20):
        fl.update("m", {"a": 100 + i})
    assert len(fl.mints["m"]["snaps"]) <= insiderflow.HISTORY


# --------------------------------------------------------------- re-look veto
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def _tok(mint="mintV"):
    return Token(mint=mint, symbol="X", price_usd=0.001, liquidity_usd=60_000,
                 vol_m5=10_000, score=90.0, safety=90, momentum=70,
                 verdict="🟢", roundtrip_pct=99.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True,
                 tape_organic=80.0, confluence=3, phase="markup",
                 first_seen_price=0.001,
                 pair_created_ms=int((time.time() - 30 * 60) * 1000))


def test_re_look_veto_on_distributing(cfg):
    tr = Trader(cfg, cfg.data_dir)
    tr.cfg.copy._d["re_look_paper"] = True
    tok = _tok("mintV")
    tr.authority_rejects[tok.mint] = time.time()             # 'cleaned' branch
    tr.insiderflow.update(tok.mint, {"a": 100, "b": 100})
    tr.insiderflow.update(tok.mint, {"a": 60, "b": 60})      # -> distributing
    assert tr.insiderflow.state(tok.mint) == "distributing"
    asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        tr.maybe_re_look(tok, 150.0))
    assert tok.mint not in tr.positions


# --------------------------------------------------------------- alerts file
def test_flow_alert_written_once_per_hour(cfg):
    tr = Trader(cfg, cfg.data_dir)

    class P:
        symbol = "Z"
        evidence = {}
    tr.positions["mA"] = P()
    tr.insiderflow.update("mA", {"a": 100, "b": 100})
    tr.record_flow("mA", {"a": 60, "b": 60}, "Z", held=True)   # -> distributing
    path = os.path.join(cfg.data_dir, "discord-alerts.jsonl")
    assert sum(1 for _ in open(path)) == 1
    tr.record_flow("mA", {"a": 30, "b": 30}, "Z", held=True)   # rate-limited
    assert sum(1 for _ in open(path)) == 1


def test_flow_stamped_on_position_evidence(cfg):
    tr = Trader(cfg, cfg.data_dir)

    class P:
        symbol = "Z"
        evidence = {}
    tr.positions["mB"] = P()
    tr.insiderflow.update("mB", {"a": 100})
    tr.record_flow("mB", {"a": 60}, "Z", held=True)
    assert tr.positions["mB"].evidence["insider_flow"] == "distributing"


# --------------------------------------------------------------- discord
def test_embed_alert_shell_exit():
    from memehound.discordbot import embed_alert
    row = {"kind": "insider-flow", "symbol": "RUNE", "mint": "abc123",
           "state": "shell-exit", "detail": {"from": "Axxxxx", "to": "Zyyyyy"}}
    e = embed_alert(row)
    assert "RUNE" in e["title"] and e["color"] == 0xE67E22
    assert "shell-exit" in e["description"]
    assert "abc123" in e["description"]      # chart link carries the mint


def test_embed_alert_ignores_other_kinds():
    from memehound.discordbot import embed_alert
    assert embed_alert({"kind": "open"}) is None


def test_alert_tail_reads_appended(tmp_path):
    from memehound.discordbot import AlertTail
    p = tmp_path / "discord-alerts.jsonl"
    p.write_text("")                          # empty: tail starts at EOF
    tail = AlertTail(str(tmp_path))
    with open(p, "a") as fh:
        fh.write(json.dumps({"kind": "insider-flow", "symbol": "X",
                             "state": "distributing"}) + "\n")
    rows = tail.poll()
    assert len(rows) == 1 and rows[0]["state"] == "distributing"


def test_evidence_flag_on_distributing():
    from memehound.models import evidence_flags
    p = {"evidence": {"insider_flow": "shell-exit"}, "entry_price": 0.001}
    assert any("insiders" in f for f in evidence_flags(p))
    p2 = {"evidence": {"insider_flow": "holding"}, "entry_price": 0.001}
    assert not any("insiders" in f for f in evidence_flags(p2))
