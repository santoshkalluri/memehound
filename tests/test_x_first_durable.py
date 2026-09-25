"""Exp 5 x-first REBUILD (2026-08-14): the experiment must survive ANYTHING.

v1's fatal defects (accounting audit B2b + the 08-06 experiment audit):
_xfirst_meta was RAM-only so every stamp read null; the 20/day cap was
RAM-only so every restart refunded the day (40-180 looks/day observed);
stamps lived on evictable entry cards, not durable rows. Every test here
is a restart-survival or durable-stamp contract: kill-and-reload keeps
the once-ever dedupe, the day cap and the meta; the stamp lands on
LEDGER open/close rows; forced examinations reach the shadow ledger
(kind "x-first") exactly once; the deploy clock pins a 3-day verdict."""
import asyncio
import json
import os
import time

from memehound import brief
from memehound.kolbook import KolBook
from memehound.models import Token
from memehound.trader import Trader

MINT_A = "1" * 40
MINT_B = "2" * 40
MINT_C = "3" * 40
MINT_D = "4" * 40


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _kb(tmp_path, per_day=5):
    kb = KolBook("/nonexistent.db", str(tmp_path))
    kb.x_first_per_day = per_day
    return kb


def make_tok(mint, price=1.0):
    return Token(mint=mint, symbol="T", price_usd=price,
                 liquidity_usd=50_000, vol_m5=10_000, score=80.0, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


class ShadowStub:
    def __init__(self):
        self.calls = []

    def mark(self, kind, tok, extra=None, observed_at=None):
        self.calls.append((kind, tok.mint, dict(extra or {})))
        return {"kind": kind, "mint": tok.mint}


# ------------------------------------------------- restart survival


def test_kill_and_reload_preserves_dedupe_daycap_and_meta(tmp_path):
    now = time.time()
    kb = _kb(tmp_path)
    kb._note_x_first(MINT_A, "alpha", now - 120, now)
    kb._note_x_first(MINT_B, "beta", now - 60, now)
    assert sorted(kb.x_first_mints()) == sorted([MINT_A, MINT_B])
    assert (tmp_path / "x-first-log.jsonl").exists()
    assert json.loads((tmp_path / "x-first-spent.json").read_text()) == {
        "day": time.strftime("%Y-%m-%d", time.gmtime(now)), "spent": 2}

    kb2 = _kb(tmp_path)                       # kill -9, new process
    # meta replayed: handle + tweet time survive, stamps stay truthful
    assert kb2._xfirst_meta[MINT_A]["handle"] == "alpha"
    assert kb2._xfirst_meta[MINT_B]["t"] == now - 60
    st = kb2.x_first_state(MINT_A)
    assert st and st["x_first"] is True and st["handle"] == "alpha"
    # day spend replayed: the restart never refunds the day
    assert kb2._xfirst_today == 2
    # un-examined nominations re-enter the ready queue: a crash between
    # nomination and the forced look never loses the look
    assert sorted(kb2.x_first_mints()) == sorted([MINT_A, MINT_B])
    # once-ever dedupe replayed: a re-nomination is refused forever
    kb2._note_x_first(MINT_A, "gamma", now, now + 5)
    assert kb2.x_first_mints() == []
    assert kb2._xfirst_today == 2


def test_day_cap_enforced_across_simulated_restart(tmp_path):
    now = time.time()
    kb = _kb(tmp_path, per_day=3)
    for m in (MINT_A, MINT_B, MINT_C):
        kb._note_x_first(m, "h", now - 60, now)
    assert kb._xfirst_today == 3

    kb2 = _kb(tmp_path, per_day=3)            # restart mid-day
    kb2._note_x_first(MINT_D, "h", now - 30, now + 10)
    assert MINT_D not in kb2._xfirst_meta     # cap held across the restart
    assert kb2._xfirst_today == 3
    # a NEW day opens a fresh ration (and the old mints stay deduped)
    tomorrow = now + 86400 * 1.5
    kb2._note_x_first(MINT_D, "h", tomorrow - 60, tomorrow)
    assert MINT_D in kb2._xfirst_meta
    assert kb2._xfirst_today == 1
    # the rolled day is on disk the moment it is spent (same-day reload of
    # the counter is proven in test_kill_and_reload_...)
    assert json.loads((tmp_path / "x-first-spent.json").read_text()) == {
        "day": time.strftime("%Y-%m-%d", time.gmtime(tomorrow)), "spent": 1}


def test_stamp_window_expires_stale_nominations(tmp_path):
    old = time.time() - 30 * 3600             # nominated 30h ago
    with open(tmp_path / "x-first-log.jsonl", "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": "nominate", "mint": MINT_A,
                             "handle": "alpha", "t": old - 60,
                             "noted_at": old}) + "\n")
        fh.write(json.dumps({"event": "nominate", "mint": MINT_B,
                             "handle": "beta", "t": time.time() - 120,
                             "noted_at": time.time() - 60}) + "\n")
    kb = _kb(tmp_path)
    assert kb.x_first_state(MINT_A) is None   # stale: never stamps an entry
    assert kb.x_first_state(MINT_B)["x_first"] is True
    # stale nominations don't re-enter the ready queue either
    assert kb.x_first_mints() == [MINT_B]


# ------------------------------------------------- durable ledger stamps


def test_x_first_stamp_lands_on_ledger_open_and_close_rows(cfg):
    kb = _kb(cfg.data_dir)
    os.makedirs(cfg.data_dir, exist_ok=True)
    now = time.time()
    kb._note_x_first(MINT_A, "alpha", now - 120, now)

    t = Trader(cfg, cfg.data_dir)
    t.x_first = kb.x_first_state              # exactly the app wiring
    run(t.open(make_tok(MINT_A), 0.1, "test", "", 80.0))
    assert t.positions[MINT_A].x_first is True
    run(t.close(MINT_A, 2.0, "test-exit", 80.0))
    # control coin: no nomination, no stamp anywhere
    run(t.open(make_tok(MINT_B), 0.1, "test", "", 80.0))
    run(t.close(MINT_B, 2.0, "test-exit", 80.0))

    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "ledger.jsonl"))]
    a = {r["kind"]: r for r in rows if r.get("mint") == MINT_A}
    b = {r["kind"]: r for r in rows if r.get("mint") == MINT_B}
    assert a["open"]["x_first"] is True       # the durable row, not a card
    assert a["close"]["x_first"] is True
    assert "x_first" not in b["open"] and "x_first" not in b["close"]


def test_x_first_stamp_survives_trader_state_reload(cfg):
    kb = _kb(cfg.data_dir)
    os.makedirs(cfg.data_dir, exist_ok=True)
    now = time.time()
    kb._note_x_first(MINT_A, "alpha", now - 120, now)
    t = Trader(cfg, cfg.data_dir)
    t.x_first = kb.x_first_state
    run(t.open(make_tok(MINT_A), 0.1, "test", "", 80.0))
    t.save()
    t2 = Trader(cfg, cfg.data_dir)            # daemon restart mid-hold
    assert t2.positions[MINT_A].x_first is True
    run(t2.close(MINT_A, 2.0, "test-exit", 80.0))
    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "ledger.jsonl"))]
    close = [r for r in rows if r["kind"] == "close"
             and r.get("mint") == MINT_A]
    assert close and close[-1]["x_first"] is True


# ------------------------------------------------- forced-look outcomes


def test_examined_shadow_mark_durable_no_double_mark_after_restart(tmp_path):
    now = time.time()
    kb = _kb(tmp_path)
    kb._note_x_first(MINT_A, "alpha", now - 120, now)
    sh = ShadowStub()
    kb._sweep_x_first({}, sh, now + 1)        # not priced yet: keeps waiting
    assert sh.calls == [] and MINT_A in kb._xfirst_pending
    kb._sweep_x_first({MINT_A: make_tok(MINT_A)}, sh, now + 2)
    assert sh.calls == [("x-first", MINT_A,
                         {"kol": "alpha", "x_first": True,
                          "x_first_min": 2.0})]
    events = [json.loads(l)["event"]
              for l in open(tmp_path / "x-first-log.jsonl")]
    assert events == ["nominate", "examined"]

    kb2 = _kb(tmp_path)                       # restart after the mark
    sh2 = ShadowStub()
    kb2._sweep_x_first({MINT_A: make_tok(MINT_A)}, sh2, now + 3)
    assert sh2.calls == []                    # examined replayed: marked once


def test_expired_nomination_writes_durable_outcome(tmp_path):
    now = time.time()
    kb = _kb(tmp_path)
    kb._note_x_first(MINT_A, "alpha", now - 120, now)
    sh = ShadowStub()
    kb._sweep_x_first({}, sh, now + 25 * 3600)  # never priced inside 24h
    assert sh.calls == []
    events = [json.loads(l)["event"]
              for l in open(tmp_path / "x-first-log.jsonl")]
    assert events == ["nominate", "expired"]
    kb2 = _kb(tmp_path)
    assert kb2._xfirst_pending == {}          # expired stays expired


# ------------------------------------------------- scanner + clock + brief


def test_nomination_flows_to_scanner_source_x_first(cfg, monkeypatch):
    from memehound.scanner import Scanner

    async def none_list():
        return []

    async def none_dict(*_a):
        return {}

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", none_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", none_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", none_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", none_dict)

    kb = _kb(cfg.data_dir)
    now = time.time()
    kb._note_x_first(MINT_A, "alpha", now - 120, now)
    sc = Scanner(cfg, rpc=object())
    sc.x_first = kb.x_first_mints             # exactly the app wiring
    found = run(sc._discover())
    assert found[MINT_A] == {"x-first"}


def test_arm_rewrites_v1_clock_once_with_pinned_3day_verdict(tmp_path):
    v1_started = time.time() - 10 * 86400
    p = tmp_path / "x-first-started.json"
    p.write_text(json.dumps({"experiment": "x-first",
                             "started_at": v1_started, "verdict_days": 7}))
    kb = _kb(tmp_path)
    kb.arm_x_first()                          # deploy: v1 clock measured
    clk = json.loads(p.read_text())           # nothing — restart it once
    assert clk["rebuild"] == 2
    assert clk["started_at"] > v1_started
    assert clk["verdict_days"] == 3
    assert clk["verdict_date"] == time.strftime(
        "%Y-%m-%d", time.localtime(clk["started_at"] + 3 * 86400))
    kb.arm_x_first()                          # next restart: clock keeps t0
    assert json.loads(p.read_text()) == clk


def test_boot_status_line_shows_armed_state(tmp_path):
    kb = _kb(tmp_path, per_day=20)
    kb.arm_x_first()
    now = time.time()
    kb._note_x_first(MINT_A, "alpha", now - 60, now)
    line = kb.x_first_status()
    assert "x-first armed: cap 20/day" in line
    assert "spent 1 today" in line
    assert "1 mints in the once-ever book" in line
    assert json.loads((tmp_path / "x-first-started.json")
                      .read_text())["verdict_date"] in line


def test_knob_zero_keeps_the_sweep_and_the_drain_dark(tmp_path):
    """ENDED 2026-09-25: a nomination replayed from the durable log must
    not produce a mark, an examined row or a scanner drain once the knob
    is 0 (config.load pins it there)."""
    now = time.time()
    kb = _kb(tmp_path)                        # armed: one nomination lands
    kb._note_x_first(MINT_A, "alpha", now - 120, now)
    kb2 = _kb(tmp_path, per_day=0)            # restart with the knob at 0
    assert MINT_A in kb2._xfirst_pending      # replayed from the log...
    sh = ShadowStub()
    kb2._sweep_x_first({MINT_A: make_tok(MINT_A)}, sh, now + 2)
    assert sh.calls == []                     # ...but never examined
    events = [json.loads(l)["event"]
              for l in open(tmp_path / "x-first-log.jsonl")]
    assert events == ["nominate"]
    kb2._note_x_first(MINT_B, "beta", now - 60, now)
    assert kb2.x_first_mints() == []          # nothing new is nominated
