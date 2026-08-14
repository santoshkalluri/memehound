"""Second-chance Phase 0: honest marks, offline scorer, pre-registered arm rule.

The 08-03 adversarial study (research/audit-2026-08-03/second-chance-lane-plan.md)
found the safety-reject path had written NO shadow marks since 07-02 — the
brief's "safety-rejected" panel was reading slip/chase skips. These tests pin
the fix and the pre-registered measurement machinery.
"""
import asyncio
import json
import sqlite3
import time

from memehound import brief, second_chance_scorer as sc
from memehound.models import Token, WalletEvent
from memehound.trader import Trader


def make_tok(mint="MINT1", price=1.0, **kw):
    base = dict(mint=mint, symbol="T", price_usd=price, liquidity_usd=50_000,
                vol_m5=10_000, score=80.0, safety=80, momentum=70,
                verdict="🟢", roundtrip_pct=98.0, decimals=6, chg_m5=5.0,
                mint_renounced=True, freeze_renounced=True)
    base.update(kw)
    return Token(**base)


def buy_ev(wallet="LEAD", mint="MINT1"):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=1000.0, sol_amount=1.0, sig="s",
                       ts=time.time())


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def trader_with_tok(cfg, tok):
    async def resolve(_mint):
        return tok
    return Trader(cfg, cfg.data_dir, resolve_token=resolve)


# ------------------------------------------------------------- mark fix

def test_safety_reject_writes_soft_mark(cfg):
    # verdict red for reputation reasons — soft leg, measurable cohort
    tok = make_tok(verdict="🔴")
    t = trader_with_tok(cfg, tok)
    run(t.on_wallet_event(buy_ev(), 80.0))
    assert not t.positions
    marks = [m for m in t.shadow.marks if m["kind"] == "safety-rejected"]
    assert len(marks) == 1
    f = marks[0]["f"]
    assert f["reject_reason"] == "safety"
    assert f["hard"] is False


def test_hard_leg_reject_marked_ineligible(cfg):
    # failed sell round-trip = mechanical scam, permanently ineligible
    tok = make_tok(roundtrip_pct=10.0)
    t = trader_with_tok(cfg, tok)
    run(t.on_wallet_event(buy_ev(), 80.0))
    marks = [m for m in t.shadow.marks if m["kind"] == "safety-rejected"]
    assert len(marks) == 1
    assert marks[0]["f"]["hard"] is True
    assert marks[0]["f"]["reject_reason"] == "bad-roundtrip"


def test_safety_reject_mark_dedupes_per_mint(cfg):
    tok = make_tok(verdict="🔴")
    t = trader_with_tok(cfg, tok)
    run(t.on_wallet_event(buy_ev(wallet="W1"), 80.0))
    run(t.on_wallet_event(buy_ev(wallet="W2"), 80.0))
    marks = [m for m in t.shadow.marks if m["kind"] == "safety-rejected"]
    assert len(marks) == 1          # Shadow's 6h (mint, kind) dedupe holds


# ------------------------------------------------------------- payoffs

def test_payoff_models_match_preregistered_constants():
    # vanished coin: optimistic pretends the 0.8 stop filled; harsh = salvage
    assert abs(sc.payoff_optimistic(None) - (-0.2)) < 1e-9
    assert abs(sc.payoff_harsh(None) - (-0.7)) < 1e-9
    # halved: optimistic floors at 0.8; harsh fills through the stop
    assert abs(sc.payoff_optimistic(0.5) - (-0.2)) < 1e-9
    assert abs(sc.payoff_harsh(0.5) - (-0.5)) < 1e-9
    # gap below the harsh fill floor
    assert abs(sc.payoff_harsh(0.02) - (-0.9)) < 1e-9
    # in-between rides as-is
    assert abs(sc.payoff_harsh(1.2) - 0.2) < 1e-9
    # 2x: harsh banks half at 1.4x, trails 75% of the rest
    assert abs(sc.payoff_harsh(2.0) - 0.625) < 1e-9
    # moonshot: both capped at 10x
    assert abs(sc.payoff_optimistic(100.0) - 9.0) < 1e-9
    assert abs(sc.payoff_harsh(100.0) - 3.625) < 1e-9


# --------------------------------------------------------- sanity guard

def test_sanity_guard_drops_lone_spike_keeps_confirmed():
    flat = [(float(i), 1000.0, 20_000.0) for i in range(6)]
    spiked = flat[:3] + [(3.5, 2_578_000.0, 20_000.0)] + flat[3:]
    assert sc.sane_series(spiked) == flat
    # a real runner: consecutive sightings confirm each other
    runner = flat[:3] + [(3.5, 60_000.0, 20_000.0), (4.5, 80_000.0, 20_000.0)]
    assert (3.5, 60_000.0, 20_000.0) in sc.sane_series(runner)


# ----------------------------------------------------------- simulation

def test_simulate_waits_for_trigger_and_scores_outcome():
    bt = 1000.0
    sightings = [
        (bt + 60, 10_000.0, 30_000.0),                    # too soon: ignored
        (bt + sc.TRIGGER_WAIT_S + 60, 12_000.0, 5_000.0),   # thin: ignored
        (bt + sc.TRIGGER_WAIT_S + 600, 10_000.0, 20_000.0),  # entry
        (bt + sc.TRIGGER_WAIT_S + 600 + sc.OUTCOME_S + 1, 20_000.0, 20_000.0),
    ]
    e = sc.simulate(bt, sightings)
    assert e and e["entry_fdv"] == 10_000.0 and abs(e["out4h"] - 2.0) < 1e-9
    # never re-sighted after entry+4h = vanished
    e2 = sc.simulate(bt, sightings[:3])
    assert e2 and e2["out4h"] is None
    # never triggered at all
    assert sc.simulate(bt, sightings[:2]) is None


# ------------------------------------------------------------- arm rule

def _row(day_i, n, harsh_mean):
    return {"t": day_i * 86400.0, "n": n,
            "harsh_sum": round(harsh_mean * n, 6)}


def test_arm_rule_seven_greens_arm_five_reds_park():
    # greens: n>=100 in the 14d window from day 4; 7-streak lands day 10
    rows = [_row(i, 20, 0.05) for i in range(12)]
    assert sc.arm_status(rows)["status"] == "ARMED"
    # reds must flip the POOLED 14d mean negative, then hold 5 readings
    rows += [_row(12 + i, 20, -0.50) for i in range(6)]
    st = sc.arm_status(rows)
    assert st["status"] == "PARKED" and st["red_streak"] >= 5


def test_arm_rule_needs_sample_size_and_resists_flapping():
    # positive but thin: n never reaches 100 in the window -> stays PARKED
    rows = [_row(i, 5, 0.05) for i in range(10)]
    assert sc.arm_status(rows)["status"] == "PARKED"
    # alternating sign never builds the 7-streak
    rows = [_row(i, 40, 0.05 if i % 2 else -0.05) for i in range(20)]
    assert sc.arm_status(rows)["status"] == "PARKED"


def _runs_per_day(day_i, runs, n, harsh_mean, day=None):
    """Several scoreboard rows landing on ONE calendar day (re-runs)."""
    out = []
    for run in range(runs):
        r = _row(day_i, n, harsh_mean)
        r["t"] = day_i * 86400.0 + run * 3600.0
        if day:
            r["d"] = day
        out.append(r)
    return out


def test_arm_rule_counts_days_not_runs():
    # THE BUG (experiment-verdict audit 2026-08-06): three Aug 4 rows —
    # one a zero-sample manual re-run — each counted as a "daily" reading.
    # 3 runs/day for 3 days is 9 green rows but only THREE days: the old
    # code armed on the 7th ROW; days must stay PARKED at streak 3.
    rows = []
    for day in range(3):
        rows += _runs_per_day(day, 3, 40, 0.05, day=f"2026-08-{4 + day:02d}")
    st = sc.arm_status(rows)
    assert st["status"] == "PARKED" and st["green_streak"] == 3
    # the same cadence over 7 real days arms — days were never the problem
    rows = []
    for day in range(7):
        rows += _runs_per_day(day, 3, 40, 0.05, day=f"2026-08-{4 + day:02d}")
    st = sc.arm_status(rows)
    assert st["status"] == "ARMED" and st["green_streak"] == 7


def test_arm_rule_red_runs_in_one_day_are_one_reading():
    # 9 clean green days arm; then 5 red RE-RUNS inside one day are ONE red
    # reading — never a 5-streak park
    rows = [_row(i, 40, 0.05) for i in range(9)]
    rows += _runs_per_day(9, 5, 40, -0.90)
    st = sc.arm_status(rows)
    assert st["status"] == "ARMED" and st["red_streak"] == 1
    # the same five red readings spread over five DAYS park, as registered
    rows = [_row(i, 40, 0.05) for i in range(9)]
    rows += [_row(9 + i, 40, -0.90) for i in range(5)]
    st = sc.arm_status(rows)
    assert st["status"] == "PARKED" and st["red_streak"] == 5


def test_arm_rule_day_from_time_when_d_missing():
    # a hand-inserted row without "d" joins its calendar day instead of
    # becoming a phantom extra reading
    rows = [_row(0, 60, 0.05), _row(0, 60, 0.05)]
    rows[1]["t"] = 1800.0                  # same UTC day as rows[0]
    st = sc.arm_status(rows)
    assert st["green_streak"] == 1


# ------------------------------------------------- scorer end to end

def _events_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("create table events (id integer primary key, t real, "
                "stage text, action text, decision text, reason text, "
                "mint text, symbol text, wallet text, side text, mode text, "
                "payload_json text)")
    for t, decision, reason, mint, fdv, liq, *rest in rows:
        ratio = rest[0] if rest else None     # stamped creator rug-ratio
        ev = {"fdv": fdv, "liquidity_usd": liq} if fdv else {}
        if ratio is not None:
            ev["gmgn_rug_ratio"] = ratio
        payload = {"evidence": ev} if ev else {}
        con.execute("insert into events (t, stage, action, decision, reason, "
                    "mint, payload_json) values (?,?,?,?,?,?,?)",
                    (t, "radar", "candidate", decision, reason, mint,
                     json.dumps(payload)))
    con.commit()
    con.close()


def test_run_once_scores_soft_cohort_and_never_rescoreS(tmp_path):
    now = time.time()
    bt = now - 9 * 3600                    # matured block
    db = str(tmp_path / "events.db")
    _events_db(db, [
        # M1: soft block -> triggered -> 2x outcome
        (bt, "reject", "gmgn-rug-ratio", "M1", None, None),
        (bt + sc.TRIGGER_WAIT_S + 60, None, None, "M1", 10_000.0, 20_000.0),
        (bt + sc.TRIGGER_WAIT_S + 60 + sc.OUTCOME_S + 1, None, None, "M1",
         20_000.0, 20_000.0),
        # M2: soft block but also a hard-leg row -> permanently excluded
        (bt, "reject", "safety", "M2", None, None),
        (bt + 10, "reject", "bad-roundtrip", "M2", None, None),
        # M3: soft block, never triggers (thin forever)
        (bt, "reject", "rugcheck-high-risk", "M3", None, None),
        (bt + sc.TRIGGER_WAIT_S + 60, None, None, "M3", 9_000.0, 1_000.0),
    ])
    row = sc.run_once(db, str(tmp_path), now=now)
    assert row["n_blocked"] == 2           # M1 + M3; M2 hard-excluded
    assert row["n"] == 1                   # only M1 triggered
    assert abs(row["harsh_mean"] - 0.625) < 1e-9
    assert row["arm"]["status"] == "PARKED"
    board = sc.read_scoreboard(str(tmp_path / sc.SCOREBOARD))
    assert len(board) == 1
    # second run: watermark + scored-mints state prevent double counting
    row2 = sc.run_once(db, str(tmp_path), now=now + 60)
    assert row2["n"] == 0 and row2["n_blocked"] == 0


# --------------------------------------------------------- rug bands

def test_rug_band_classification():
    # borderline is inclusive 0.3..0.5; flagrant strictly above 0.5
    assert sc.rug_band(None) == "unknown"       # never guessed
    assert sc.rug_band(0.62) == "flagrant"
    assert sc.rug_band(0.51) == "flagrant"
    assert sc.rug_band(0.5) == "borderline"
    assert sc.rug_band(0.3) == "borderline"
    assert sc.rug_band(0.29) == "low"           # blocked by another soft leg


def test_run_once_splits_bands_from_stamped_evidence(tmp_path):
    now = time.time()
    bt = now - 9 * 3600
    db = str(tmp_path / "events.db")
    _events_db(db, [
        # flagrant (0.62 stamped on the refusal): triggers, 2x outcome
        (bt, "reject", "gmgn-rug-ratio", "F1", None, None, 0.62),
        (bt + sc.TRIGGER_WAIT_S + 60, None, None, "F1", 10_000.0, 20_000.0),
        (bt + sc.TRIGGER_WAIT_S + 60 + sc.OUTCOME_S + 1, None, None, "F1",
         20_000.0, 20_000.0),
        # borderline (0.4): triggers, halves
        (bt, "reject", "gmgn-rug-ratio", "B1", None, None, 0.4),
        (bt + sc.TRIGGER_WAIT_S + 60, None, None, "B1", 10_000.0, 20_000.0),
        (bt + sc.TRIGGER_WAIT_S + 60 + sc.OUTCOME_S + 1, None, None, "B1",
         5_000.0, 20_000.0),
        # no ratio stamped: unknown band, never triggers (thin)
        (bt, "reject", "safety", "U1", None, None),
        (bt + sc.TRIGGER_WAIT_S + 60, None, None, "U1", 9_000.0, 1_000.0),
    ])
    row = sc.run_once(db, str(tmp_path), now=now)
    bands = row["bands"]
    assert bands["flagrant"]["n_blocked"] == 1 and bands["flagrant"]["n"] == 1
    assert abs(bands["flagrant"]["harsh_mean"] - 0.625) < 1e-9
    assert bands["borderline"]["n"] == 1
    assert abs(bands["borderline"]["harsh_mean"] - (-0.5)) < 1e-9
    # unknown is tracked apart with no invented numbers
    assert bands["unknown"]["n_blocked"] == 1 and bands["unknown"]["n"] == 0
    assert bands["unknown"]["harsh_mean"] is None
    # the pooled arm-rule inputs are untouched by the split
    assert row["n"] == 2 and row["n_blocked"] == 3
    assert abs(row["harsh_sum"] - 0.125) < 1e-9


# ------------------------------------------------------------- brief

def _mark(kind, t0, hard=False, p240=2.0):
    return {"kind": kind, "mint": f"m{t0}", "t0": t0, "p0": 1.0,
            "p240": p240, "f": {"liq": 20_000, "age": 45.0, "hard": hard}}


def _write_marks(data_dir, marks):
    with open(data_dir / "shadow-scored.jsonl", "w", encoding="utf-8") as fh:
        for m in marks:
            fh.write(json.dumps(m) + "\n")


def test_brief_says_which_cohort_until_honest_marks_mature(cfg, tmp_path):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    now = time.time()
    _write_marks(data, [_mark("copy-skipped", now - 3600),
                        _mark("safety-rejected", now - 3600)])
    lines = brief._second_chance(cfg)
    head = next(l for l in lines if l.startswith("## Second chance"))
    assert "NOT safety-rejected" in head


def test_brief_switches_to_honest_cohort_after_14d_and_skips_hard(cfg,
                                                                  tmp_path):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    old = time.time() - 15 * 86400
    _write_marks(data, [
        _mark("safety-rejected", old, p240=3.0),
        _mark("safety-rejected", old + 60, hard=True, p240=0.1),  # excluded
        _mark("copy-skipped", old + 120, p240=0.2),               # ignored
    ])
    lines = brief._second_chance(cfg)
    head = next(l for l in lines if l.startswith("## Second chance"))
    assert "safety-rejected" in head and "NOT" not in head
    stats = next(l for l in lines if l.startswith("- lifetime"))
    assert "1 would-be entries" in stats      # hard + skip both out


def test_brief_scorer_line_renders_arm_state(cfg, tmp_path):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    with open(data / sc.SCOREBOARD, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"n": 9, "arm": {
            "status": "PARKED", "harsh_14d_mean": -0.051, "n_14d": 123,
            "green_streak": 0, "red_streak": 2}}) + "\n")
    text = "\n".join(brief._second_chance_scorer(cfg))
    assert "PARKED" in text
    assert "-5.1%" in text and "123" in text


def test_brief_scorer_line_renders_band_split(cfg, tmp_path):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    now = time.time()
    rows = [
        # an old row outside the 14d window: its bands must not pool in
        {"t": now - 20 * 86400, "n": 9, "bands": {
            "flagrant": {"n_blocked": 9, "n": 9, "harsh_sum": 9.0,
                         "harsh_mean": 1.0}}},
        {"t": now - 86400, "n": 1, "bands": {
            "borderline": {"n_blocked": 3, "n": 1, "harsh_sum": -0.1,
                           "harsh_mean": -0.1}}},
        {"t": now, "n": 3, "arm": {
            "status": "PARKED", "harsh_14d_mean": -0.051, "n_14d": 123,
            "green_streak": 0, "red_streak": 2},
         "bands": {
            "borderline": {"n_blocked": 4, "n": 1, "harsh_sum": -0.06,
                           "harsh_mean": -0.06},
            "flagrant": {"n_blocked": 6, "n": 2, "harsh_sum": -0.5,
                         "harsh_mean": -0.25},
            "unknown": {"n_blocked": 2, "n": 0, "harsh_sum": 0.0,
                        "harsh_mean": None}}},
    ]
    with open(data / sc.SCOREBOARD, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    text = "\n".join(brief._second_chance_scorer(cfg))
    # 14d pooling: borderline (2 entries, -0.16), flagrant (2, -0.5),
    # unknown shows n/a; the 20-day-old flagrant windfall stays out
    assert "borderline n=2 harsh -8.0%" in text
    assert "flagrant n=2 harsh -25.0%" in text
    assert "unknown n=0 harsh n/a" in text
    assert "arm rule stays pooled" in text
