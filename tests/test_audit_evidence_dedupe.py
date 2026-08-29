"""Evidence dedupe: a (mint, stage) writes its FULL evidence sheet at most
once per window; unchanged repeats are slimmed to a marker at write time,
so every sink (decisions.jsonl, event bus, events db) sees the same slim row.

Why: since 07-24 the scanner re-stamped identical ~2.6KB sheets every ~45s
scan (~430k gmgn nomination rows/day; decisions.jsonl retained ~85 minutes).
First looks and decision/reason changes always keep the full sheet — those
are exactly what post-mortems need (the WIFARG lesson).
"""
import json
import os

import memehound.audit as audit_mod
from memehound.audit import EVIDENCE_KEEP_ON_SLIM, AuditTrail

FAT = {"symbol": "WIF", "score": 42.0, "liquidity_usd": 12345.0,
       "gmgn_rank": 3, "confluence": "a+b"}


def rows(cfg):
    with open(os.path.join(cfg.data_dir, "decisions.jsonl"),
              encoding="utf-8") as fh:
        return [json.loads(ln) for ln in fh]


def make_trail(cfg, minutes=60):
    cfg._d["audit"]["evidence_dedupe_min"] = minutes
    return AuditTrail(cfg)


def freeze(monkeypatch, t):
    monkeypatch.setattr(audit_mod.time, "time", lambda: t)


def test_first_write_is_full(cfg, monkeypatch):
    trail = make_trail(cfg)
    freeze(monkeypatch, 1000.0)
    trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                reason="gmgn", evidence=dict(FAT))
    out = rows(cfg)
    assert out[-1]["evidence"]["score"] == 42.0
    assert "evidence_ref" not in out[-1]["evidence"]


def test_repeat_within_window_is_slim(cfg, monkeypatch):
    trail = make_trail(cfg)
    freeze(monkeypatch, 1000.0)
    trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                reason="gmgn", evidence=dict(FAT))
    freeze(monkeypatch, 1045.0)          # one scan cycle later
    trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                reason="gmgn", evidence=dict(FAT))
    out = rows(cfg)
    slim = out[-1]
    # slim = the marker plus the rescued valuation, NOT the bare marker: a row
    # with no price makes every historical question unanswerable (MEASURED
    # 2026-08-03: 9 of 30,000 recent rows carried one). The bulky sheet is
    # still dropped -- that is what dedupe is for.
    assert slim["evidence"]["evidence_ref"] == "hourly"
    assert "score" not in slim["evidence"]
    for name in EVIDENCE_KEEP_ON_SLIM:
        if name in FAT:
            assert slim["evidence"][name] == FAT[name]
    # forensic identity survives on the slim row
    assert slim["stage"] == "gmgn" and slim["action"] == "nomination"
    assert slim["mint"] == "M1"
    assert slim["decision"] == "nominate" and slim["reason"] == "gmgn"
    assert slim["symbol"] == "WIF"       # lifted out of the sheet


def test_full_again_after_window(cfg, monkeypatch):
    trail = make_trail(cfg, minutes=60)
    freeze(monkeypatch, 1000.0)
    trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                reason="gmgn", evidence=dict(FAT))
    freeze(monkeypatch, 1000.0 + 3601)   # window expired
    trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                reason="gmgn", evidence=dict(FAT))
    out = rows(cfg)
    assert out[-1]["evidence"]["score"] == 42.0
    # and the fresh full row re-arms the window
    freeze(monkeypatch, 1000.0 + 3646)
    trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                reason="gmgn", evidence=dict(FAT))
    assert rows(cfg)[-1]["evidence"]["evidence_ref"] == "hourly"
    assert "score" not in rows(cfg)[-1]["evidence"]


def test_decision_or_reason_change_gets_full_immediately(cfg, monkeypatch):
    trail = make_trail(cfg)
    freeze(monkeypatch, 1000.0)
    trail.write("radar", "candidate", mint="M1", decision="reject",
                reason="low-liquidity", evidence=dict(FAT))
    freeze(monkeypatch, 1045.0)
    # reason changes inside the window -> full sheet, transitions matter
    trail.write("radar", "candidate", mint="M1", decision="reject",
                reason="low-m5-volume", evidence=dict(FAT))
    assert rows(cfg)[-1]["evidence"]["score"] == 42.0
    freeze(monkeypatch, 1090.0)
    # reject -> green flip inside the window -> full sheet too
    trail.write("radar", "candidate", mint="M1", decision="green",
                reason="score-green", evidence=dict(FAT))
    assert rows(cfg)[-1]["evidence"]["score"] == 42.0
    freeze(monkeypatch, 1135.0)
    # unchanged repeat after the flip -> slim again
    trail.write("radar", "candidate", mint="M1", decision="green",
                reason="score-green", evidence=dict(FAT))
    assert rows(cfg)[-1]["evidence"]["evidence_ref"] == "hourly"
    assert "score" not in rows(cfg)[-1]["evidence"]


def test_knob_zero_is_legacy_full_every_time(cfg, monkeypatch):
    trail = make_trail(cfg, minutes=0)
    freeze(monkeypatch, 1000.0)
    for i in range(3):
        freeze(monkeypatch, 1000.0 + 45 * i)
        trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                    reason="gmgn", evidence=dict(FAT))
    for row in rows(cfg):
        assert row["evidence"]["score"] == 42.0


def test_dedupe_map_is_bounded(cfg, monkeypatch):
    trail = make_trail(cfg)
    monkeypatch.setattr(AuditTrail, "EVIDENCE_DEDUPE_MAX", 50)
    freeze(monkeypatch, 1000.0)
    for i in range(120):                 # > cap distinct mints
        trail.write("gmgn", "nomination", mint=f"M{i}", decision="nominate",
                    reason="gmgn", evidence=dict(FAT))
    assert len(trail._evidence_seen) <= 50
    # oldest evicted, newest retained
    assert ("M119", "gmgn") in trail._evidence_seen
    assert ("M0", "gmgn") not in trail._evidence_seen


def test_stages_are_independent_and_slim_reaches_db(cfg, monkeypatch):
    import sqlite3

    trail = make_trail(cfg)
    freeze(monkeypatch, 1000.0)
    trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                reason="gmgn", evidence=dict(FAT))
    # same mint, different stage: its OWN first look -> full
    trail.write("radar", "candidate", mint="M1", decision="reject",
                reason="low-liquidity", evidence=dict(FAT))
    assert rows(cfg)[-1]["evidence"]["score"] == 42.0
    freeze(monkeypatch, 1045.0)
    trail.write("gmgn", "nomination", mint="M1", decision="nominate",
                reason="gmgn", evidence=dict(FAT))
    trail.flush(timeout=2)
    trail.close()
    con = sqlite3.connect(os.path.join(cfg.data_dir, "memehound.db"))
    payloads = [json.loads(r[0]) for r in con.execute(
        "select payload_json from events where stage='gmgn' order by id")]
    con.close()
    assert payloads[0]["evidence"]["score"] == 42.0          # first: full
    assert payloads[-1]["evidence"]["evidence_ref"] == "hourly"   # repeat: slim
    assert "score" not in payloads[-1]["evidence"]


def test_snapshot_and_slim_rows_carry_the_price_anchor(cfg, monkeypatch):
    """Category 1C passive validation found ~0.4% of freshness advances
    whose audit sheet could not SHOW their anchor: price-only GMGN track
    rows, because token_snapshot never serialized price_usd. The full sheet
    and the slim rescue both carry it now, so market-age updates stay
    audit-verifiable against their market-bearing source result."""
    from memehound.audit import token_snapshot
    from memehound.models import Token

    tok = Token(mint="M-PRICE", symbol="PX", price_usd=0.00042)
    sheet = token_snapshot(tok)
    assert sheet["price_usd"] == 0.00042
    assert "price_usd" in EVIDENCE_KEEP_ON_SLIM

    trail = make_trail(cfg)
    freeze(monkeypatch, 1000.0)
    fat = dict(FAT, price_usd=0.00042)
    trail.write("gmgn", "nomination", mint="M-PRICE", decision="nominate",
                reason="gmgn", evidence=dict(fat))
    freeze(monkeypatch, 1045.0)
    trail.write("gmgn", "nomination", mint="M-PRICE", decision="nominate",
                reason="gmgn", evidence=dict(fat))
    slim = rows(cfg)[-1]
    assert slim["evidence"]["evidence_ref"] == "hourly"
    assert slim["evidence"]["price_usd"] == 0.00042
