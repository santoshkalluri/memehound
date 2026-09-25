"""Category 3 part 3 — one roster row per wallet (memehound/roster.py).

Every tier change goes through Roster.move, which writes the row, the
bounded move history and one audit row (roster/move). The tier files stay
as views the Store writes; the roster is the one place that says which
tier a wallet is in and why. A wallet the tracker follows with no live
roster row is a leak.
"""
import json
import os
import time

import pytest

from memehound import roster as R
from memehound import scout


class _Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


def _moves(audit):
    return [r for r in audit.rows
            if r["stage"] == "roster" and r["action"] == "move"]


# ------------------------------------------------------------ source_of_via

def test_dune_dated_tag_is_its_own_source_not_import():
    assert R.source_of_via("dune-20260921") == "dune"
    assert R.source_of_via("import") == "import"
    assert R.source_of_via("gmgn-kol") == "kol"
    assert R.source_of_via("gmgn-smartmoney") == "smartmoney"
    assert R.source_of_via("tg-ear") == "ear"
    assert R.source_of_via("") == "unknown"
    assert R.source_of_via(None) == "unknown"


# --------------------------------------------------------------------- move

def test_move_creates_the_row_and_one_audit_row(tmp_path):
    a = _Audit()
    r = R.Roster(str(tmp_path), audit=a)
    assert r.move("W1", "leader", "grade-pass", source="winner", now=100.0)
    row = r.get("W1")
    assert row["tier"] == "leader"
    assert row["since"] == 100.0
    assert row["reason"] == "grade-pass"
    assert row["source"] == "winner"
    assert row["moves"] == [{"ts": 100.0, "from": None, "to": "leader",
                             "rule": "grade-pass"}]
    assert row["last_grade"] is None and row["last_copy_grade"] is None
    assert row["last_event_ts"] is None and row["cursor_state"] is None
    m = _moves(a)
    assert len(m) == 1
    assert m[0]["wallet"] == "W1" and m[0]["decision"] == "leader"
    assert m[0]["reason"] == "grade-pass"
    assert m[0]["evidence"]["from"] is None
    assert m[0]["evidence"]["source"] == "winner"


def test_same_tier_move_is_a_no_op_and_writes_nothing(tmp_path):
    a = _Audit()
    r = R.Roster(str(tmp_path), audit=a)
    r.move("W1", "sensor", "sensor-seat", source="miner", now=1.0)
    assert not r.move("W1", "sensor", "sensor-seat-again", now=2.0)
    assert len(_moves(a)) == 1
    assert r.get("W1")["reason"] == "sensor-seat"
    assert r.get("W1")["since"] == 1.0


def test_source_is_the_origin_and_never_overwritten_by_a_later_channel(tmp_path):
    r = R.Roster(str(tmp_path))
    r.move("W1", "bench", "grade-fail-benched", source="dune", now=1.0)
    r.move("W1", "leader", "adopt-import", source="bench", now=2.0)
    assert r.get("W1")["source"] == "dune"
    # unknown is a placeholder: a real origin may replace it
    r.move("W2", "watch", "watch-tier-select", now=1.0)
    assert r.get("W2")["source"] == "unknown"
    r.move("W2", "leader", "adopt-graded", source="winner", now=2.0)
    assert r.get("W2")["source"] == "winner"


def test_moves_history_is_bounded(tmp_path):
    r = R.Roster(str(tmp_path))
    tiers = ("leader", "bench")
    for i in range(R.MOVES_KEEP * 3):
        r.move("W1", tiers[i % 2], f"rule-{i}", now=float(i))
    moves = r.get("W1")["moves"]
    assert len(moves) == R.MOVES_KEEP
    assert moves[-1]["rule"] == f"rule-{R.MOVES_KEEP * 3 - 1}"


def test_unknown_tier_is_refused(tmp_path):
    r = R.Roster(str(tmp_path))
    with pytest.raises(ValueError):
        r.move("W1", "vip", "whatever")


# ----------------------------------------------------------------- persist

def test_save_and_reload_round_trip(tmp_path):
    r = R.Roster(str(tmp_path))
    r.move("W1", "leader", "grade-pass", source="winner", now=5.0)
    r.note_grade("W1", ts=6.0, passed=True, via="winner",
                 numbers={"closed_trades": 5, "net_sol": 3.2})
    r.note_event("W1", 7.0)
    r.note_cursor("W1", {"sig": "S", "block_time": 7.0, "updated_at": 8.0,
                         "owed": 2})
    r.save()
    path = os.path.join(str(tmp_path), R.ROSTER_FILE)
    doc = json.load(open(path))
    assert doc["v"] == 1
    again = R.Roster(str(tmp_path))
    row = again.get("W1")
    assert row["tier"] == "leader"
    assert row["last_grade"] == {"ts": 6.0, "passed": True, "via": "winner",
                                 "numbers": {"closed_trades": 5,
                                             "net_sol": 3.2}}
    assert row["last_event_ts"] == 7.0
    assert row["cursor_state"]["sig"] == "S"


def test_note_grade_on_a_wallet_without_a_row_is_ignored(tmp_path):
    r = R.Roster(str(tmp_path))
    r.note_grade("NOBODY", ts=1.0, passed=False, via="miner", numbers={})
    assert r.get("NOBODY") is None


def test_read_only_roster_writes_nothing(tmp_path):
    r = R.Roster(str(tmp_path))
    r.read_only = True
    r.move("W1", "leader", "grade-pass", now=1.0)
    r.save()
    assert not os.path.exists(os.path.join(str(tmp_path), R.ROSTER_FILE))


# ------------------------------------------------------------ counts/leaks

def test_counts_moves_since_and_leaks(tmp_path):
    r = R.Roster(str(tmp_path))
    r.move("L", "leader", "grade-pass", now=10.0)
    r.move("S", "sensor", "sensor-seat", now=10.0)
    r.move("B", "bench", "grade-fail-benched", now=10.0)
    r.move("B", "leader", "adopt-graded", now=20.0)
    r.move("X", "retired", "watch-tier-evict", now=20.0)
    assert r.counts() == {"leader": 2, "sensor": 1, "slow": 0, "watch": 0,
                          "own-ws": 0, "bench": 0, "retired": 1}
    since = r.moves_since(15.0)
    assert {(m["wallet"], m["to"], m["rule"]) for m in since} == {
        ("B", "leader", "adopt-graded"), ("X", "retired", "watch-tier-evict")}
    # the tracker follows L, S, X (retired) and Z (no row): two leaks
    assert r.leaks(["L", "S", "X", "Z"]) == ["X", "Z"]


def test_check_leaks_records_the_check_and_audits_each_leak(tmp_path):
    a = _Audit()
    r = R.Roster(str(tmp_path), audit=a)
    r.move("L", "leader", "grade-pass", now=10.0)
    leaks = r.check_leaks(["L", "Z"], now=11.0)
    assert leaks == ["Z"]
    assert r.meta["leak_check"] == {"ts": 11.0, "leaks": ["Z"]}
    rows = [x for x in a.rows if x["action"] == "leak"]
    assert len(rows) == 1 and rows[0]["wallet"] == "Z"
    # the same leak is not audited twice in one day
    r.check_leaks(["L", "Z"], now=12.0)
    assert len([x for x in a.rows if x["action"] == "leak"]) == 1


# ---------------------------------------------------------------- reconcile

def test_reconcile_names_every_unexplained_difference(tmp_path):
    a = _Audit()
    r = R.Roster(str(tmp_path), audit=a)
    r.move("L", "leader", "grade-pass", now=1.0)
    r.move("S", "sensor", "sensor-seat", now=1.0)
    r.move("B", "bench", "grade-fail-benched", now=1.0)
    r.move("W", "watch", "watch-tier-select", by="app", now=1.0)
    # the files say: L still a leader, S gone (benched by a site that
    # forgot to move), NEW a leader nobody moved, B popped off the bench
    # by a pass and not seated yet, W is the app's business
    out = r.reconcile(leader={"L": {"via": "winner"}, "NEW": {"via": "miner"}},
                      sensor={}, slow={}, bench={"S"}, now=2.0)
    assert r.tier("S") == "bench"
    assert r.get("S")["reason"] == "save-reconcile:left"
    assert r.tier("NEW") == "leader"
    assert r.get("NEW")["reason"] == "save-reconcile:leader"
    assert r.get("NEW")["source"] == "miner"
    assert r.tier("B") == "retired"
    assert r.get("B")["reason"] == "bench-comeback-unseated"
    assert r.tier("W") == "watch"                  # app-owned: untouched
    assert out == {"unnamed": 2, "bench-comeback-unseated": 1}


# ------------------------------------------------- the Store goes through it

def test_store_add_and_evictions_move_through_the_roster(tmp_path):
    a = _Audit()
    store = scout.Store(str(tmp_path))
    store.roster.audit = a
    g1 = scout.WalletGrade(wallet="W1", closed_trades=5, wins=4, net_sol=3.0)
    g2 = scout.WalletGrade(wallet="W2", closed_trades=5, wins=4, net_sol=9.0)
    store.add(g1, 1, "winner", rule="grade-pass")
    assert store.roster.tier("W1") == "leader"
    assert store.roster.get("W1")["source"] == "winner"
    assert store.roster.get("W1")["last_grade"]["numbers"]["net_sol"] == 3.0
    # cap 1: W2 outranks W1, which is cap-evicted (no bench armed: retired)
    store.add(g2, 1, "dune-20260921", rule="adopt-import")
    assert store.roster.tier("W2") == "leader"
    assert store.roster.get("W2")["source"] == "dune"
    assert store.roster.tier("W1") == "retired"
    assert store.roster.get("W1")["reason"] == "cap-evicted-leader"
    rules = [m["reason"] for m in _moves(a)]
    assert rules == ["grade-pass", "adopt-import", "cap-evicted-leader"]
    assert not [m for m in _moves(a) if m["reason"].startswith("save-reconcile")]
    # the roster file is written by the same save as the tier files
    doc = json.load(open(os.path.join(str(tmp_path), R.ROSTER_FILE)))
    assert set(doc["wallets"]) == {"W1", "W2"}
    assert json.load(open(os.path.join(str(tmp_path), "tracked.json")))["W2"]


def test_store_sensor_seat_and_slow_lane_are_tiers(tmp_path):
    store = scout.Store(str(tmp_path))
    g = scout.WalletGrade(wallet="S1", closed_trades=5, wins=4, net_sol=1.0)
    store.add_sensor(g, 5, "miner", rule="sensor-seat")
    assert store.roster.tier("S1") == "sensor"
    store.slow["SL"] = {"wallet": "SL", "via": "import", "net_sol": 2.0,
                        "at": time.time()}
    store.save()
    # a slow seat written straight into the dict is caught by the
    # reconcile and named as such
    assert store.roster.tier("SL") == "slow"
    assert store.roster.get("SL")["reason"] == "save-reconcile:slow"


def test_import_adoption_keeps_the_dune_origin_on_the_tracked_row(tmp_path):
    store = scout.Store(str(tmp_path))
    scfg = type("S", (), {"max_wallets": 10, "max_sensors": 5})()
    store.graded["D1"] = {"passed": True, "via": "dune-20260921",
                          "first_via": "dune-20260921", "closed_trades": 8,
                          "wins": 7, "net_sol": 5.0, "at": time.time()}
    assert scout.adopt_import_passers(store, scfg) == 1
    assert store.wallets["D1"]["via"] == "dune-20260921"
    assert store.roster.get("D1")["source"] == "dune"
    assert store.roster.get("D1")["reason"] == "adopt-import"
