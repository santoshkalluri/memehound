"""`run.py roster-migrate` — the first roster.json from today's files."""
import json
import os

from memehound import roster as R
from memehound import roster_migrate as M


def _seed(tmp_path):
    d = tmp_path / "data"
    (d / "v2").mkdir(parents=True)
    (d / "tracked.json").write_text(json.dumps({
        "LEAD": {"via": "import", "closed_trades": 6, "wins": 6,
                 "net_sol": 3.2, "graded_at": 100.0},
        "BOTH": {"via": "winner", "closed_trades": 4, "wins": 3,
                 "net_sol": 1.0, "graded_at": 100.0}}))
    (d / "sensors.json").write_text(json.dumps({
        "SENS": {"via": "position", "at": 90.0, "closed_trades": 3},
        "BOTH": {"via": "winner", "at": 90.0}}))
    (d / "slow-tracked.json").write_text(json.dumps({
        "SLOW": {"via": "import", "at": 80.0, "closed_trades": 9,
                 "net_sol": 27.4}}))
    (d / "watch-tier.json").write_text(json.dumps(
        {"ts": 1.0, "watch": ["WATCH", "SENS"]}))
    (d / "v2" / "own-ws-wallets.txt").write_text("O" * 44 + "\n#x\n")
    (d / "bench.json").write_text(json.dumps({"wallets": {
        "BENCH": {"since": 1.0, "fails_in_a_row": 2, "from": "grade"}},
        "comebacks": []}))
    (d / "manual-wallets.json").write_text(json.dumps(
        {"MANUAL": {"label": "hand"}}))
    (d / "graded.json").write_text(json.dumps({
        "LEAD": {"at": 100.0, "passed": True, "via": "import",
                 "first_via": "import", "closed_trades": 6, "net_sol": 3.2},
        "BENCH": {"at": 50.0, "passed": False, "via": "bench",
                  "first_via": "miner", "closed_trades": 1, "net_sol": -1}}))
    (d / "graded-history.jsonl").write_text(
        json.dumps({"t": 10.0, "ev": "grade", "wallet": "LEAD",
                    "via": "dune-20260907", "first_via": "dune-20260907"})
        + "\n" + "torn line\n"
        + json.dumps({"t": 11.0, "ev": "grade", "wallet": "LEAD",
                      "via": "bench", "first_via": "bench"}) + "\n"
        + json.dumps({"t": 12.0, "ev": "grade", "wallet": "BENCH",
                      "via": "miner"}) + "\n")
    (d / "wallet-cursors.json").write_text(json.dumps({"v": 1, "wallets": {
        "LEAD": {"sig": "SIG", "block_time": 99.0, "updated_at": 101.0,
                 "owed": ["a", "b"], "recent": []}}}))
    return str(d)


def test_build_one_row_per_wallet_with_precedence_and_origin(tmp_path):
    d = _seed(tmp_path)
    rows, summary = M.build(d, tracked_wallets=["CONF", "LEAD"], now=500.0)
    assert set(rows) == {"LEAD", "BOTH", "SENS", "SLOW", "WATCH", "O" * 44,
                         "BENCH", "MANUAL", "CONF"}
    # precedence: tracked.json beats config and sensors; sensors beat watch
    assert rows["LEAD"]["tier"] == "leader" and rows["LEAD"]["by"] == "store"
    assert rows["BOTH"]["tier"] == "leader"
    assert rows["SENS"]["tier"] == "sensor"
    assert rows["CONF"]["tier"] == "leader" and rows["CONF"]["by"] == "app"
    assert rows["CONF"]["source"] == "config"
    assert rows["MANUAL"]["source"] == "manual"
    assert rows["SLOW"]["tier"] == "slow"
    assert rows["WATCH"]["tier"] == "watch" and rows["WATCH"]["by"] == "app"
    assert rows["O" * 44]["tier"] == "own-ws"
    assert rows["BENCH"]["tier"] == "bench"
    assert summary["overlaps"] == 3           # LEAD(config), BOTH, SENS
    # origin: the EARLIEST history row wins, so the import-stamped seat
    # reads dune; a wallet with no history row falls back to its own tag
    assert rows["LEAD"]["source"] == "dune"
    assert rows["BENCH"]["source"] == "miner"
    assert rows["SENS"]["source"] == "birdeye"
    assert rows["WATCH"]["source"] == "unknown"
    assert rows["LEAD"]["reason"] == "migrate:tracked.json"
    assert rows["LEAD"]["moves"][0]["rule"] == "migrate:tracked.json"
    # last grade and cursor ride along
    assert rows["LEAD"]["last_grade"]["passed"] is True
    assert rows["LEAD"]["last_grade"]["numbers"]["net_sol"] == 3.2
    assert rows["LEAD"]["cursor_state"] == {"sig": "SIG", "block_time": 99.0,
                                            "updated_at": 101.0, "owed": 2}
    assert rows["LEAD"]["last_event_ts"] == 99.0
    assert summary["tiers"]["leader"] == 4
    assert summary["sources"]["dune"] == 1
    assert summary["by_tier_source"]["leader"]["dune"] == 1


def test_dry_run_prints_and_writes_nothing(tmp_path):
    d = _seed(tmp_path)
    cfg = type("C", (), {"data_dir": d, "tracked_wallets": []})()
    said = []
    assert M.main(cfg, dry_run=True, out=said.append, now=500.0) == 0
    assert not os.path.exists(os.path.join(d, R.ROSTER_FILE))
    text = "\n".join(said)
    assert "dry-run" in text and "leader 3" in text and "dune 1" in text


def test_write_refuses_while_the_daemon_runs_and_without_force(tmp_path):
    d = _seed(tmp_path)
    cfg = type("C", (), {"data_dir": d, "tracked_wallets": []})()
    said = []
    assert M.main(cfg, dry_run=False, daemon_check=lambda _d: "pid 1",
                  out=said.append) == 2
    assert not os.path.exists(os.path.join(d, R.ROSTER_FILE))
    assert M.main(cfg, dry_run=False, daemon_check=lambda _d: None,
                  out=said.append, now=500.0) == 0
    ro = R.Roster(d)
    assert ro.tier("LEAD") == "leader" and ro.get("LEAD")["source"] == "dune"
    assert ro.meta["summary"]["tiers"]["bench"] == 1
    # a second write needs --force
    assert M.main(cfg, dry_run=False, daemon_check=lambda _d: None,
                  out=said.append) == 2
    assert M.main(cfg, dry_run=False, force=True,
                  daemon_check=lambda _d: None, out=said.append) == 0


def test_migrated_roster_needs_no_reconcile_on_the_first_save(tmp_path):
    """After the migration the daemon's first save must find nothing to
    rename: every Store tier already matches its row."""
    from memehound import scout
    d = _seed(tmp_path)
    cfg = type("C", (), {"data_dir": d, "tracked_wallets": []})()
    assert M.main(cfg, dry_run=False, daemon_check=lambda _d: None,
                  out=lambda *_: None) == 0
    store = scout.Store(d)
    out = store.roster.reconcile(leader=store.wallets, sensor=store.sensors,
                                 slow=store.slow, bench={"BENCH"})
    assert out == {}
