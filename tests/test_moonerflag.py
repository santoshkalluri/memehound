"""Mooner flag: record-only alerts from the 2026-07-22 research."""
import json
import os
import time

from memehound.models import Token
from memehound.moonerflag import MoonerFlag

MINT = "MOONMINT111111111111111111111111111111111111"


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append((stage, action, kw))


class Shadow:
    def __init__(self):
        self.marks = []

    def mark(self, kind, tok):
        self.marks.append((kind, tok.mint))


def flag_for(cfg, **over):
    cfg._d.setdefault("mooner", {})["enabled"] = True
    for k, v in over.items():
        cfg._d["mooner"][k] = v
    os.makedirs(cfg.data_dir, exist_ok=True)
    logs = []
    mf = MoonerFlag(cfg, logs.append, Aud(), shadow=Shadow())
    return mf, logs


def hot_tok(mint=MINT):
    t = Token(mint=mint, symbol="MOON", price_usd=0.001,
              liquidity_usd=40_000)
    t.tape_organic = 82.0
    return t


def test_wallet_pile_fires_once_with_organic_tape(cfg):
    mf, logs = flag_for(cfg)
    tok = hot_tok()
    now = time.time()
    for i in range(5):
        mf.note_buy(MINT, f"W{i}", now + i, tok=tok)
    assert len([r for r in mf.audit.rows
                if r[1] == "mooner-flag"]) == 1
    assert any("MOONER FLAG" in ln for ln in logs)
    assert ("mooner-flag", MINT) in mf.shadow.marks
    # discord row landed
    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "discord-alerts.jsonl"))]
    assert rows[-1]["kind"] == "mooner-flag"
    # 6th buy: 24h dedupe, no second flag
    mf.note_buy(MINT, "W9", now + 9, tok=tok)
    assert len([r for r in mf.audit.rows if r[1] == "mooner-flag"]) == 1


def test_wallet_pile_needs_organic_market(cfg):
    mf, _ = flag_for(cfg)
    cold = Token(mint=MINT, symbol="COLD", price_usd=0.001)
    cold.tape_organic = 20.0
    now = time.time()
    for i in range(6):
        mf.note_buy(MINT, f"W{i}", now + i, tok=cold)
    assert not [r for r in mf.audit.rows if r[1] == "mooner-flag"]
    # ...but a quiet-accum phase read counts as organic
    cold.phase = "quiet-accum"
    mf.note_buy(MINT, "W7", now + 7, tok=cold)
    assert [r for r in mf.audit.rows if r[1] == "mooner-flag"]


def test_curated_handle_fires_alone_and_chorus_needs_three(cfg):
    mf, _ = flag_for(cfg)
    with open(os.path.join(cfg.data_dir, "mooner-handles.json"), "w",
              encoding="utf-8") as f:
        json.dump({"handles": ["provenape"]}, f)
    now = time.time()

    mf.note_handle(MINT, "randomguy", now, tok=hot_tok())
    mf.note_handle(MINT, "otherguy", now + 1, tok=hot_tok())
    assert not [r for r in mf.audit.rows if r[1] == "mooner-flag"]
    mf.note_handle(MINT, "thirdguy", now + 2, tok=hot_tok())
    fired = [r for r in mf.audit.rows if r[1] == "mooner-flag"]
    assert fired and fired[0][2]["reason"] == "x-chorus"

    m2 = "M2" + MINT[2:]
    mf.note_handle(m2, "@ProvenApe", now, tok=hot_tok(m2))   # case/@ folded
    fired = [r for r in mf.audit.rows if r[1] == "mooner-flag"
             and r[2]["mint"] == m2]
    assert fired and fired[0][2]["reason"] == "trusted-voice"


def test_discord_hourly_cap_records_overflow(cfg):
    mf, _ = flag_for(cfg, discord_per_hour=1)
    now = time.time()
    for j, mint in enumerate(("A" + MINT[1:], "B" + MINT[1:])):
        for i in range(5):
            mf.note_buy(mint, f"W{i}", now + i, tok=hot_tok(mint))
    assert len([r for r in mf.audit.rows if r[1] == "mooner-flag"]) == 2
    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "discord-alerts.jsonl"))]
    assert len([r for r in rows if r["kind"] == "mooner-flag"]) == 1


def test_fired_map_survives_restart(cfg):
    mf, _ = flag_for(cfg)
    tok = hot_tok()
    now = time.time()
    for i in range(5):
        mf.note_buy(MINT, f"W{i}", now + i, tok=tok)
    mf2 = MoonerFlag(cfg, lambda s: None, Aud(), shadow=Shadow())
    for i in range(5):
        mf2.note_buy(MINT, f"V{i}", now + 10 + i, tok=tok)
    assert not [r for r in mf2.audit.rows if r[1] == "mooner-flag"]


def test_disabled_by_default(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    mf = MoonerFlag(cfg, lambda s: None, Aud(), shadow=Shadow())
    now = time.time()
    for i in range(8):
        mf.note_buy(MINT, f"W{i}", now + i, tok=hot_tok())
    assert not mf.audit.rows


def test_trusted_voice_per_handle_daily_cap(cfg):
    mf, _ = flag_for(cfg, voice_per_handle_day=2)
    with open(os.path.join(cfg.data_dir, "mooner-handles.json"), "w",
              encoding="utf-8") as f:
        json.dump({"handles": ["loudguy"]}, f)
    now = time.time()
    for i in range(4):
        mf.note_handle(f"V{i}" + MINT[2:], "loudguy", now + i, tok=hot_tok())
    fired = [r for r in mf.audit.rows if r[1] == "mooner-flag"
             and r[2]["reason"] == "trusted-voice"]
    assert len(fired) == 2                         # capped, not 4
