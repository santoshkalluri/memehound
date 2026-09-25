"""Category 3 part 4a/4b — the copy grade: did copying this leader make
US money? Built from our own fills in the ledger (every lane that puts a
leader's name on an open row), graded per leader, kept on the roster row,
and read by the one copy gate so a failing leader is refused in every
lane. A failing leader moves leader -> sensor through Roster.move with
the reason `copy-grade:<why>`; its shadow marks keep scoring so it can
earn its way back."""
import json
import os
import time

from memehound import config, copygrade as CG, roster as R, scout
from memehound.models import WalletEvent
from tests.test_transfer_test import (Aud, CLEAN1, MINT, SENSOR, _pair_with,
                                      _rows, _slow_trader, buy, buy_at,
                                      good_tok, run, slow_ev, trader_for)

L = "LEADER1111111111111111111111111111111111111111"
NOW = 1_790_000_000.0
DAY = 86400.0


def _cfg(tmp_path):
    c = config.load(str(tmp_path / "no-such.yaml"))
    c._d["data_dir"] = str(tmp_path / "data")
    os.makedirs(c.data_dir, exist_ok=True)
    return c


def _open(t, mint, leader, usd=100.0, lane="copy"):
    reason = f"{lane}:{leader[:6]}" if lane == "copy" else lane
    return {"t": t, "kind": "open", "mint": mint, "symbol": "X",
            "sol": 0.5, "price": 1.0, "qty": usd, "reason": reason,
            "leader": leader, "mode": "PAPER"}


def _close(t, mint, pnl, exact=None, fraction=1.0, full=True):
    row = {"t": t, "kind": "close", "mint": mint, "symbol": "X",
           "fraction": fraction, "price": 1.0, "pnl_usd": pnl,
           "reason": "take-profit", "booked_full": full}
    if exact is not None:
        row["pnl_usd_exact"] = exact
    return row


def _ledger(data_dir, rows, name="ledger.jsonl"):
    with open(os.path.join(data_dir, name), "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _copies(leader, n, pct, t0=NOW - 5 * DAY, usd=100.0, lane="copy",
            step=600.0):
    rows = []
    for i in range(n):
        m = f"M{leader[:3]}{i:03d}"
        t = t0 + i * step
        rows.append(_open(t, m, leader, usd=usd, lane=lane))
        rows.append(_close(t + 60, m, round(usd * pct / 100.0, 2)))
    return rows


# ------------------------------------------------------------- the replay

def test_replay_retires_one_position_per_full_close_and_rounds_like_the_trader(tmp_path):
    cfg = _cfg(tmp_path)
    rows = [_open(NOW - 100, "M1", L, usd=100.0),
            # a partial then the rest: one retired position, realized from
            # the EXACT figures then rounded once, the way trader.close
            # keeps pos.realized_usd (0.59 + -0.29 would read 0.30)
            _close(NOW - 50, "M1", 0.59, exact=0.5860113, fraction=0.25,
                   full=False),
            _close(NOW - 10, "M1", -0.29, exact=-0.2913473, full=True),
            _open(NOW - 5, "M2", L, usd=50.0)]        # still open: not graded
    _ledger(cfg.data_dir, rows)
    pos = CG.retired_positions(CG.trade_rows(cfg.data_dir))
    assert len(pos) == 1
    p = pos[0]
    assert p["leader"] == L and p["mint"] == "M1" and p["lane"] == "copy"
    assert p["realized_usd"] == 0.29 and p["closes"] == 2
    assert p["usd_in"] == 100.0 and p["t_close"] == NOW - 10


def test_replay_reads_rotated_generations_and_joins_the_close_to_its_open(tmp_path):
    cfg = _cfg(tmp_path)
    _ledger(cfg.data_dir, [_open(NOW - 3 * DAY, "M1", L)],
            name="ledger.jsonl.20260901000000")
    _ledger(cfg.data_dir, [_close(NOW - 3 * DAY + 60, "M1", -4.0),
                           # a close with no open on file is skipped
                           _close(NOW - 100, "GHOST", -9.0)])
    _ledger(cfg.data_dir, [_open(NOW - 200, "M9", L)],
            name="ledger.jsonl.pre-fix-trap")     # never summed
    pos = CG.retired_positions(CG.trade_rows(cfg.data_dir))
    assert [(p["mint"], p["realized_usd"]) for p in pos] == [("M1", -4.0)]


# -------------------------------------------------------------- the grade

def _grade(cfg, positions, hold_min=None, since=0.0, now=NOW):
    return CG.grade_leader(positions, cfg=cfg, hold_min=hold_min,
                           since=since, now=now)


def test_a_bleeder_fails_an_earner_passes_and_a_small_sample_keeps_the_scout_grade(tmp_path):
    cfg = _cfg(tmp_path)
    bleed = CG.retired_positions(_copies("BLEED", 12, -8.0))
    g = _grade(cfg, bleed, hold_min=30.0)
    assert g["passed"] is False and g["why"] == "pct-per-close"
    assert g["closes"] == 12 and g["pct_per_close"] == -8.0
    assert g["usd_per_close"] == -8.0 and g["total_usd"] == -96.0
    assert g["win_rate"] == 0.0 and g["leader_hold_s"] == 1800.0
    assert g["small_sample"] is False
    assert "-8.0%/close" in g["reason"] and "12 closes" in g["reason"]
    earn = CG.retired_positions(_copies("EARN", 12, 1.0))
    g = _grade(cfg, earn, hold_min=30.0)
    assert g["passed"] is True and g["win_rate"] == 1.0
    few = CG.retired_positions(_copies("FEW", 5, -20.0))
    g = _grade(cfg, few, hold_min=30.0)
    assert g["passed"] is None and g["small_sample"] is True
    assert g["why"] == "small-sample" and g["closes"] == 5
    none = _grade(cfg, [], hold_min=None)
    assert none["passed"] is None and none["closes"] == 0
    assert none["leader_hold_s"] is None


def test_a_fast_flipper_meets_the_stricter_bar(tmp_path):
    cfg = _cfg(tmp_path)
    pos = CG.retired_positions(_copies("FLIP", 12, -3.0))
    slow = _grade(cfg, pos, hold_min=30.0)       # -3% clears the -5% bar
    assert slow["passed"] is True
    fast = _grade(cfg, pos, hold_min=1.0)        # -3% breaks the -2% bar
    assert fast["passed"] is False and fast["why"] == "fast-flipper"
    unknown = _grade(cfg, pos, hold_min=0.0)     # 0.0 = no hold on file
    assert unknown["passed"] is True


def test_the_dollar_floor_keeps_tiny_stakes_off_the_grade(tmp_path):
    cfg = _cfg(tmp_path)
    pos = CG.retired_positions(_copies("TINY", 12, -8.0, usd=2.0))  # -$1.92
    g = _grade(cfg, pos, hold_min=30.0)
    assert g["passed"] is True and g["why"] == "loss-under-floor"


def test_the_window_starts_at_the_last_comeback(tmp_path):
    cfg = _cfg(tmp_path)
    old = _copies("BACK", 12, -20.0, t0=NOW - 20 * DAY)
    fresh = _copies("BACK", 10, 2.0, t0=NOW - 2 * DAY)
    pos = CG.retired_positions(old + fresh)
    assert _grade(cfg, pos, hold_min=30.0)["passed"] is False
    g = _grade(cfg, pos, hold_min=30.0, since=NOW - 3 * DAY)
    assert g["passed"] is True and g["closes"] == 10
    assert g["since"] == NOW - 3 * DAY


def test_grade_all_keys_every_lane_on_the_open_rows_leader(tmp_path):
    cfg = _cfg(tmp_path)
    rows = (_copies("MIX", 4, -10.0, lane="copy")
            + _copies("MIX", 4, -10.0, lane="convergence", t0=NOW - 4 * DAY)
            + _copies("MIX", 2, -10.0, lane="second-look", t0=NOW - 3 * DAY)
            + _copies("MIX", 1, -10.0, lane="slow-copy", t0=NOW - 2 * DAY)
            + _copies("MIX", 1, -10.0, lane="conviction", t0=NOW - 1 * DAY)
            + _copies("OTHER", 3, 5.0))
    _ledger(cfg.data_dir, rows)
    inputs = {"MIX": {"hold_min": 30.0, "since": 0.0},
              "OTHER": {"hold_min": 30.0, "since": 0.0},
              "NOCOPY": {"hold_min": 30.0, "since": 0.0}}
    grades = CG.grade_all(cfg.data_dir, inputs, cfg=cfg, now=NOW)
    assert grades["MIX"]["closes"] == 12 and grades["MIX"]["passed"] is False
    assert grades["MIX"]["lanes"] == {"copy": 4, "convergence": 4,
                                      "second-look": 2, "slow-copy": 1,
                                      "conviction": 1}
    assert grades["OTHER"]["passed"] is None          # 3 closes
    assert grades["NOCOPY"]["closes"] == 0 and grades["NOCOPY"]["passed"] is None


# ------------------------------------------ check 1: recompute == the bot

def test_the_recompute_script_matches_the_bots_grades_to_the_cent(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    _ledger(cfg.data_dir, _copies("BLEED", 12, -8.0) + _copies("EARN", 12, 1.5)
            + _copies("FEW", 3, -1.0))
    store = scout.Store(cfg.data_dir)
    ro = store.roster
    for w in ("BLEED", "EARN", "FEW"):
        ro.move(w, "leader", "grade-pass", source="winner", now=NOW - 10 * DAY)
        ro.note_grade(w, ts=NOW - 10 * DAY, passed=True, via="winner",
                      numbers={"median_hold_min": 30.0})
    # the bot's own run: grades land on the rows
    grades = CG.grade_all(cfg.data_dir, CG.leader_inputs(ro), cfg=cfg, now=NOW)
    for w, g in grades.items():
        ro.note_copy_grade(w, g)
    ro.save(force=True)
    assert ro.get("BLEED")["last_copy_grade"]["passed"] is False
    # the fresh recompute from the ledger against the roster's rows
    report = CG.compare(cfg.data_dir, cfg=cfg, now=NOW)
    assert report["compared"] == 3 and report["differs"] == []
    assert report["ungraded"] == []
    rc = CG.main(cfg, dry_run=True, now=NOW)
    out = capsys.readouterr().out
    assert rc == 0
    assert "copy-grade" in out and "BLEED" in out and "FAIL" in out
    assert "match 3" in out and "differ 0" in out
    # tamper with the bot's number: the script says so
    ro.rows["BLEED"]["last_copy_grade"]["usd_per_close"] = -1.0
    ro.save(force=True)
    report = CG.compare(cfg.data_dir, cfg=cfg, now=NOW)
    assert [d["wallet"] for d in report["differs"]] == ["BLEED"]
    assert CG.main(cfg, dry_run=True, now=NOW) == 1


# ------------------------------- check 2: zero entries led by a failed grade

def _failing(t, wallet, why="pct-per-close"):
    t.copy_grades[wallet] = {"passed": False, "why": why, "closes": 12,
                             "reason": "-8.0%/close over 12 closes in 30d"}


def test_gate_refuses_a_solo_copy_led_by_a_failing_copy_grade(cfg):
    t = trader_for(cfg, good_tok())
    _failing(t, "BLEEDER")
    run(t.on_wallet_event(buy("BLEEDER"), 80.0, copy_allowed=True))
    assert MINT not in t.positions
    rows = _rows(t, "copy-grade")
    assert rows and rows[-1]["decision"] == "shadow-only"
    assert rows[-1]["wallet"] == "BLEEDER"
    marks = [m for m in t.shadow.marks if m["kind"] == "copy-muted"]
    assert marks and marks[-1]["f"]["leader"] == "BLEEDER"
    assert marks[-1]["f"]["gate"] == "copy-grade"


def test_gate_refuses_a_convergence_entry_led_by_a_failing_copy_grade(cfg):
    t = trader_for(cfg, good_tok())
    _failing(t, "BLEEDER")
    _pair_with(t, "BLEEDER")
    assert MINT not in t.positions
    rows = _rows(t, "copy-grade")
    assert rows and rows[-1]["evidence"]["convergence"] is True


def test_sensor_completed_pair_never_books_a_failing_copy_grade(cfg):
    cfg._d["copy"]["sensor_quorum"] = True
    t = trader_for(cfg, good_tok())
    _failing(t, "BLEEDER")
    now = time.time()
    paused = t.breaker
    t.breaker = lambda _sp: "test-pause"
    run(t.on_wallet_event(buy_at(CLEAN1, now - 120, sol=0.5), 80.0,
                          copy_allowed=True))
    run(t.on_wallet_event(buy_at("BLEEDER", now - 60, sol=5.0), 80.0,
                          copy_allowed=True))
    t.breaker = paused
    run(t.on_wallet_event(buy_at(SENSOR, now), 80.0, copy_allowed=False))
    pos = t.positions.get(MINT)
    assert pos is not None and pos.leader == CLEAN1


def test_second_look_refuses_a_failing_copy_grade(cfg):
    cfg._d["copy"]["second_look"] = True
    tok = good_tok()
    tok.whale_net_sol = 5.0
    t = trader_for(cfg, tok)
    _failing(t, "BLEEDER")
    t.second_look[MINT] = {"leader_px": 0.8, "t": time.time() - 40 * 60,
                           "wallet": "BLEEDER"}
    run(t.run_second_look(80.0))
    assert MINT not in t.positions
    rows = _rows(t, "copy-grade", stage="strategy")
    assert rows and rows[-1]["decision"] == "shadow-only"


def test_slow_copy_refuses_a_failing_copy_grade(cfg):
    t = _slow_trader(cfg, {"BLEEDER", CLEAN1})
    _failing(t, "BLEEDER")
    run(t.on_slow_event(slow_ev("BLEEDER"), 80.0))
    assert MINT not in t.positions
    rows = _rows(t, "copy-grade", stage="strategy")
    assert rows and rows[-1]["decision"] == "shadow-only"
    m2 = "S2" + MINT[2:]
    run(t.on_slow_event(slow_ev(CLEAN1, mint=m2), 80.0))
    assert m2 in t.positions


def test_a_passing_or_small_sample_grade_changes_nothing(cfg):
    t = trader_for(cfg, good_tok())
    t.copy_grades["FINE"] = {"passed": True, "why": "", "closes": 20}
    t.copy_grades["FEW"] = {"passed": None, "why": "small-sample", "closes": 3}
    run(t.on_wallet_event(buy("FINE"), 80.0, copy_allowed=True))
    assert MINT in t.positions
    assert not _rows(t, "copy-grade")
    m2 = "S2" + MINT[2:]
    t2 = trader_for(cfg, good_tok(m2))
    t2.copy_grades["FEW"] = {"passed": None, "why": "small-sample", "closes": 3}
    run(t2.on_wallet_event(buy("FEW", mint=m2), 80.0, copy_allowed=True))
    assert m2 in t2.positions
    assert not _rows(t2, "copy-grade")


def test_a_demoted_sensors_buy_leaves_comeback_evidence(cfg):
    """After the demotion the wallet is a sensor: its buys never reach the
    gate, so the copy path itself leaves the shadow mark that the way
    back is measured on."""
    t = trader_for(cfg, good_tok())
    _failing(t, "DEMOTED")
    run(t.on_wallet_event(buy("DEMOTED"), 80.0, copy_allowed=False,
                          observed_role="sensor"))
    assert MINT not in t.positions
    marks = [m for m in t.shadow.marks if m["kind"] == "copy-muted"]
    assert marks and marks[-1]["f"]["leader"] == "DEMOTED"
    # a plain sensor leaves none (the shadow store is shared per data dir,
    # so the mark is told apart by the leader it names)
    m2 = "S2" + MINT[2:]
    t2 = trader_for(cfg, good_tok(m2))
    run(t2.on_wallet_event(buy("PLAIN", mint=m2), 80.0, copy_allowed=False,
                           observed_role="sensor"))
    assert not [m for m in t2.shadow.marks
                if m["kind"] == "copy-muted" and m["f"].get("leader") == "PLAIN"]


# ------------------------------------------- 4b: demote, and the way back

class _Tracker:
    def __init__(self):
        self.wallets = {}
        self.priorities = {}

    def track(self, w, label="x", priority=100):
        self.wallets[w] = label
        self.priorities[w] = priority

    def untrack(self, w):
        self.wallets.pop(w, None)
        self.priorities.pop(w, None)


class _Trader:
    def __init__(self):
        self.copy_grades = {}


def _seated(cfg, wallets, hold_min=30.0):
    store = scout.Store(cfg.data_dir)
    for w in wallets:
        g = scout.WalletGrade(wallet=w, closed_trades=12, wins=10, net_sol=2.0,
                              median_hold_min=hold_min)
        store.add(g, 50, "winner", rule="grade-pass")
    return store


def _shadow_marks(data_dir, leader, n, pct, t0, gate="copy-grade"):
    path = os.path.join(data_dir, "shadow-scored.jsonl")
    with open(path, "a") as fh:
        for i in range(n):
            fh.write(json.dumps({
                "mint": f"SM{leader[:3]}{i:03d}", "symbol": "S",
                "kind": "copy-muted", "t0": t0 + i * 60, "p0": 1.0,
                "p15": 1.0, "p60": 1.0 + pct / 100.0, "p240": 1.0,
                "outcomes": {"p60": {"status": "priced"}},
                "f": {"leader": leader, "gate": gate}}) + "\n")


def test_store_moves_a_leader_to_sensor_and_back_with_the_rule(tmp_path):
    cfg = _cfg(tmp_path)
    store = _seated(cfg, ["W1"])
    assert store.demote_leader_to_sensor("W1", "copy-grade:pct-per-close")
    assert "W1" not in store.wallets and "W1" in store.sensors
    row = store.roster.get("W1")
    assert row["tier"] == "sensor" and row["reason"] == "copy-grade:pct-per-close"
    assert store.roster.get("W1")["last_grade"] is not None   # marks kept
    store.save()      # the reconcile must not undo the move
    assert store.roster.tier("W1") == "sensor"
    assert not [m for m in store.roster.get("W1")["moves"]
                if m["rule"].startswith("save-reconcile")]
    assert json.load(open(os.path.join(cfg.data_dir, "sensors.json")))["W1"]
    assert "W1" not in json.load(open(os.path.join(cfg.data_dir, "tracked.json")))
    assert store.promote_sensor_to_leader("W1", "copy-grade:comeback",
                                          max_wallets=50)
    assert "W1" in store.wallets and "W1" not in store.sensors
    assert store.roster.get("W1")["reason"] == "copy-grade:comeback"
    assert not store.demote_leader_to_sensor("NOBODY", "copy-grade:x")
    assert not store.promote_sensor_to_leader("NOBODY", "copy-grade:comeback",
                                              max_wallets=50)


def test_apply_demotes_a_failing_leader_keeps_the_rest_and_arms_the_gate(tmp_path):
    cfg = _cfg(tmp_path)
    _ledger(cfg.data_dir, _copies("BLEED", 12, -8.0) + _copies("EARN", 12, 1.5)
            + _copies("FEW", 3, -30.0))
    store = _seated(cfg, ["BLEED", "EARN", "FEW", "QUIET"])
    tracker, trader = _Tracker(), _Trader()
    for w in store.wallets:
        tracker.track(w, "leader", priority=0)
    sensors = set()
    said = []
    out = CG.run_once(cfg, store, trader, tracker, sensors, now=NOW,
                      say=said.append)
    assert out["graded"] == 4 and out["small_sample"] == 2
    assert out["demoted"] == ["BLEED"] and out["comebacks"] == []
    assert out["failing"] == 1
    assert store.roster.tier("BLEED") == "sensor"
    assert store.roster.get("BLEED")["reason"] == "copy-grade:pct-per-close"
    assert "BLEED" in sensors and tracker.priorities["BLEED"] == 50
    assert store.roster.tier("EARN") == "leader"
    assert store.roster.tier("FEW") == "leader"       # keeps the scout grade
    assert store.roster.tier("QUIET") == "leader"
    for w in ("BLEED", "EARN", "FEW", "QUIET"):
        assert store.roster.get(w)["last_copy_grade"]["ts"] == NOW
    assert trader.copy_grades["BLEED"]["passed"] is False
    assert trader.copy_grades["EARN"]["passed"] is True
    assert any("BLEED" in s and "copy-grade" in s for s in said)
    # written: the roster and the tier files agree
    doc = json.load(open(os.path.join(cfg.data_dir, R.ROSTER_FILE)))
    assert doc["wallets"]["BLEED"]["tier"] == "sensor"
    assert "BLEED" in json.load(open(os.path.join(cfg.data_dir, "sensors.json")))
    # the second run changes nothing more
    out2 = CG.run_once(cfg, store, trader, tracker, sensors, now=NOW + 3600)
    assert out2["demoted"] == [] and store.roster.tier("BLEED") == "sensor"


def test_the_demote_knob_off_grades_and_arms_the_gate_but_moves_nobody(tmp_path):
    cfg = _cfg(tmp_path)
    cfg._d["copy"]["copy_grade_demote"] = False
    _ledger(cfg.data_dir, _copies("BLEED", 12, -8.0))
    store = _seated(cfg, ["BLEED"])
    tracker, trader = _Tracker(), _Trader()
    out = CG.run_once(cfg, store, trader, tracker, set(), now=NOW)
    assert out["failing"] == 1 and out["demoted"] == []
    assert store.roster.tier("BLEED") == "leader"
    assert trader.copy_grades["BLEED"]["passed"] is False


def test_the_way_back_needs_enough_shadow_marks_that_would_have_passed(tmp_path):
    cfg = _cfg(tmp_path)
    _ledger(cfg.data_dir, _copies("BLEED", 12, -8.0))
    store = _seated(cfg, ["BLEED"])
    tracker, trader = _Tracker(), _Trader()
    sensors = set()
    CG.run_once(cfg, store, trader, tracker, sensors, now=NOW)
    assert store.roster.tier("BLEED") == "sensor"
    # nine good marks since the demotion: not enough
    _shadow_marks(cfg.data_dir, "BLEED", 9, 3.0, t0=NOW + 100)
    # marks from BEFORE the demotion never count
    _shadow_marks(cfg.data_dir, "BLEED", 5, 50.0, t0=NOW - 5 * DAY)
    out = CG.run_once(cfg, store, trader, tracker, sensors, now=NOW + DAY)
    assert out["comebacks"] == [] and store.roster.tier("BLEED") == "sensor"
    assert out["watched"]["BLEED"]["marks"] == 9
    # the tenth: it earned its way back; the gate opens; the live window
    # now starts at the comeback so the old losses are not re-judged
    _shadow_marks(cfg.data_dir, "BLEED", 1, 3.0, t0=NOW + 2000)
    out = CG.run_once(cfg, store, trader, tracker, sensors, now=NOW + 2 * DAY)
    assert out["comebacks"] == ["BLEED"]
    assert store.roster.tier("BLEED") == "leader"
    assert store.roster.get("BLEED")["reason"] == "copy-grade:comeback"
    assert "BLEED" not in sensors and tracker.priorities["BLEED"] == 0
    assert trader.copy_grades["BLEED"]["passed"] is None
    assert trader.copy_grades["BLEED"]["since"] == NOW + 2 * DAY
    out = CG.run_once(cfg, store, trader, tracker, sensors, now=NOW + 3 * DAY)
    assert out["demoted"] == [] and store.roster.tier("BLEED") == "leader"


def test_bad_shadow_marks_keep_the_door_shut(tmp_path):
    cfg = _cfg(tmp_path)
    _ledger(cfg.data_dir, _copies("BLEED", 12, -8.0))
    store = _seated(cfg, ["BLEED"])
    tracker, trader = _Tracker(), _Trader()
    sensors = set()
    CG.run_once(cfg, store, trader, tracker, sensors, now=NOW)
    _shadow_marks(cfg.data_dir, "BLEED", 12, -9.0, t0=NOW + 100)
    out = CG.run_once(cfg, store, trader, tracker, sensors, now=NOW + DAY)
    assert out["comebacks"] == [] and store.roster.tier("BLEED") == "sensor"
    assert out["watched"]["BLEED"]["marks"] == 12
    assert out["watched"]["BLEED"]["would_pass"] is False


def test_grades_from_roster_seed_the_gate_at_start(tmp_path):
    cfg = _cfg(tmp_path)
    ro = R.Roster(cfg.data_dir)
    ro.move("A", "leader", "grade-pass", now=NOW)
    ro.note_copy_grade("A", {"ts": NOW, "passed": False, "why": "pct-per-close",
                             "closes": 12, "reason": "x"})
    ro.move("B", "sensor", "copy-grade:pct-per-close", now=NOW)
    ro.note_copy_grade("B", {"ts": NOW, "passed": False, "why": "pct-per-close",
                             "closes": 12, "reason": "x"})
    ro.move("C", "leader", "grade-pass", now=NOW)
    seeded = CG.grades_from_roster(ro)
    assert set(seeded) == {"A", "B"} and seeded["B"]["passed"] is False


def test_roster_note_copy_grade_lands_on_the_row_only(tmp_path):
    ro = R.Roster(str(tmp_path))
    ro.note_copy_grade("NOBODY", {"ts": 1.0, "passed": True})
    assert ro.get("NOBODY") is None
    ro.move("W", "leader", "grade-pass", now=NOW)
    ro.note_copy_grade("W", {"ts": NOW, "passed": True, "closes": 11})
    ro.save(force=True)
    again = R.Roster(str(tmp_path))
    assert again.get("W")["last_copy_grade"]["closes"] == 11
