"""Confluence: the "sure-shot moment" count of distinct signal families
(whale / wave / kol / tghot) — a recorded feature, never a gate. Each
family flips on its own evidence; staleness turns kol off; marks and
positions carry the reading."""
import time

from memehound import confluence
from memehound.config import Section
from memehound.models import Position, Token
from memehound.trader import Shadow

NOW = 1_784_000_000.0


def tok(**kw):
    t = Token(mint="M" + "1" * 40, symbol="TEST")
    for k, v in kw.items():
        setattr(t, k, v)
    return t


def test_each_family_flips_alone():
    assert confluence.families(tok(), {}, {}, NOW) == []
    assert confluence.families(tok(whale_buy=900.0), {}, {}, NOW) == ["whale"]
    assert confluence.families(tok(whale_net_sol=5.0), {}, {}, NOW) == ["whale"]
    assert confluence.families(tok(whale_net_sol=4.9), {}, {}, NOW) == []
    assert confluence.families(tok(meta_heat=2), {}, {}, NOW) == ["wave"]
    m = "M" + "1" * 40
    assert confluence.families(tok(), {m: NOW - 60}, {}, NOW) == ["kol"]
    assert confluence.families(tok(), {m: NOW - 1801}, {}, NOW) == []  # stale
    assert confluence.families(tok(), {}, {m: "cto_signal"}, NOW) == ["tghot"]


def test_families_stack():
    m = "M" + "1" * 40
    fams = confluence.families(tok(whale_buy=500.0, meta_heat=1),
                               {m: NOW - 10}, {m: "kol_buy"}, NOW)
    assert fams == ["whale", "wave", "kol", "tghot"]


def test_kol_calls_reads_shadow_window():
    marks = [{"kind": "kol-call", "mint": "A", "t0": NOW - 100,
              "evidence_era": 2},
             {"kind": "kol-call", "mint": "A", "t0": NOW - 50,
              "evidence_era": 2},  # newest wins
             {"kind": "kol-call", "mint": "B", "t0": NOW - 3000,
              "evidence_era": 2},  # stale
             {"kind": "green", "mint": "C", "t0": NOW - 50,
              "evidence_era": 2},  # wrong kind
             {"kind": "kol-call", "mint": "LEGACY", "t0": NOW - 10,
              "evidence_era": 1}]
    assert confluence.kol_calls(marks, NOW) == {"A": NOW - 50}


def test_annotate_stamps_tokens_and_counts_hot():
    a, b = tok(whale_buy=100.0, meta_heat=1), tok()
    b.mint = "M" + "2" * 40
    n = confluence.annotate({a.mint: a, b.mint: b}, [], {}, NOW)
    assert n == 1 and a.confluence == 2 and a.confl == "whale+wave"
    assert b.confluence == 0 and b.confl == ""


def test_shadow_mark_carries_confl(tmp_path):
    sh = Shadow(str(tmp_path / "scored.jsonl"))
    t = tok(price_usd=1.0, confluence=3, confl="whale+kol+tghot")
    sh.mark("green", t)
    assert sh.marks[-1]["f"]["confl"] == 3


def test_position_round_trips_entry_confluence():
    p = Position(mint="M", symbol="S", entry_price=1.0, qty=1.0, sol_in=0.1,
                 usd_in=10.0, opened=NOW, reason="copy:x",
                 entry_confluence=2, entry_confl="whale+kol")
    q = Position.from_dict(p.as_dict())
    assert q.entry_confluence == 2 and q.entry_confl == "whale+kol"
