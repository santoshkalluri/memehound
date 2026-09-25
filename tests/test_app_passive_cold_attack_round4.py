"""Cold attack round 3 → build round 4 (2026-09-21, record J §C1-F, F3.1):
every `run.py` subcommand that builds an App, run PASSIVE beside the
daemon, still wrote daemon-owned files: `scan`/`scout` rewrote
first_seen.json, mint-supply.json, kol-book-x.json, discovery-fairness.json
and grading-spent.json from their own RAM snapshot, appended to
decisions.jsonl (and could rotate it) and INSERTed into memehound.db;
every passive command ran the wallet cache's prune DELETE just by
constructing the App; and jupiter_meter.STATE_PATH ignored cfg.data_dir,
so a sandboxed process merged its deltas into the REAL meter.

One passive flag (App.passive) now reaches every one of those writers.
Drives the real App on a tmp data dir; the daemon is simulated the way
rounds 2/3 did it (pid file + _pid_is_watch)."""
import json
import os
import sqlite3
import time

from memehound import app as app_mod
from memehound import (eventbus, gradegovernor, jupiter_meter, supplybook,
                       walletcache)
from memehound.models import Token


def _daemon_runs(cfg, monkeypatch):
    os.makedirs(cfg.data_dir, exist_ok=True)
    open(os.path.join(cfg.data_dir, "watch.pid"), "w").write("4242\n")
    monkeypatch.setattr(app_mod, "_pid_is_watch", lambda pid: pid == 4242)
    app_mod._daemon_pid_cache.clear()


def _arm(cfg):
    a = cfg._d.setdefault("audit", {})
    a.update({"enabled": True, "db_enabled": True, "db_retention_enabled": False})
    e = cfg._d.setdefault("event_bus", {})
    e.update({"enabled": True, "raw_archive_enabled": False,
              "flush_interval_s": 0.05})
    cfg._d.setdefault("scout", {})["master_grading_governor"] = True
    cfg._d.setdefault("scout", {})["grading_day_call_budget"] = 1000


def _seed(cfg):
    """A daemon's files, each with a known byte content."""
    d = cfg.data_dir
    os.makedirs(d, exist_ok=True)
    files = {
        "first_seen.json": {"MINT_OLD": 0.5},
        "mint-supply.json": {"MINT_OLD": {"supply": 123.0, "src": "radar",
                                          "at": 1.0}},
        "kol-book-x.json": {"handles": [], "generated_at": 1.0},
        "discovery-fairness.json": {"v": 1, "generated_at": 1.0},
        "grading-spent.json": {"day": time.strftime("%Y-%m-%d", time.gmtime()),
                               "total": 7, "lines": {"roster": 7}},
        "jupiter-spent-v2.json": {"day": time.gmtime().tm_yday, "calls": 5,
                                  "outcomes": {"ok": 5, "failed": 0, "error": 0},
                                  "purposes": {}},
    }
    for name, doc in files.items():
        with open(os.path.join(d, name), "w") as fh:
            json.dump(doc, fh)
    open(os.path.join(d, "decisions.jsonl"), "w").write(
        '{"t": 1.0, "stage": "daemon", "action": "row"}\n')
    # the wallet cache with one event old enough for the prune DELETE
    cache = walletcache.WalletCache(os.path.join(d, "wallet-events.db"))
    cache.add_events("W_OLD", "SIG_OLD", [{"mint": "M", "side": "BUY",
                                           "token_amount": 1.0,
                                           "sol_amount": 1.0,
                                           "ts": time.time() - 400 * 86400}])
    cache.set_cursor("W_OLD", "SIG_OLD", time.time() - 400 * 86400, 0.0)
    cache.close()
    con = sqlite3.connect(os.path.join(d, "memehound.db"))
    con.execute("create table if not exists events (id integer primary key, "
                "t real, stage text, action text, row text)")
    con.execute("insert into events (t, stage, action, row) values (1, 'a', 'b', '{}')")
    con.commit()
    con.close()


DAEMON_FILES = ("first_seen.json", "mint-supply.json", "kol-book-x.json",
                "discovery-fairness.json", "grading-spent.json",
                "jupiter-spent-v2.json", "decisions.jsonl", "memehound.db",
                "wallet-events.db")


def _bytes(cfg):
    out = {}
    for name in DAEMON_FILES:
        p = os.path.join(cfg.data_dir, name)
        out[name] = open(p, "rb").read() if os.path.exists(p) else None
    return out


def _changed(before, after):
    return sorted(n for n in before if before[n] != after[n])


def _tok(mint="MINT_NEW"):
    return Token(mint=mint, symbol="T", price_usd=1.0, liquidity_usd=50_000,
                 vol_m5=10_000, score=80.0, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def _exercise_every_writer(app, cfg):
    """What passive scan/scout/check/wallet do, writer by writer."""
    now = time.time()
    app.scanner.note_first_seen(_tok())
    app.scanner._save_first_seen()
    app.scanner._save_fairness_snapshot(now)
    book = supplybook.for_dir(cfg.data_dir)
    book.learn("MINT_NEW", 1e9, "radar")
    book.save()
    gov = gradegovernor.for_cfg(cfg)
    assert gov is not None
    assert gov.allow("roster")
    # Category 3 part 1: a walk is charged per call SENT, on the response
    # path — two calls inside a walk, RAM-only for a passive viewer
    with gov.walk("roster"):
        for _ in range(2):
            eventbus.publish_api_response(
                "POST", "https://mainnet.helius-rpc.com/?api-key=K", 200,
                {"result": {}})
    cache = walletcache.for_cfg(cfg)
    cache.cursor("W_OLD")
    cache.set_cursor("W_NEW", "S1", now, 0.0)
    cache.add_events("W_NEW", "S1", [{"mint": "M", "side": "BUY",
                                      "token_amount": 1.0, "sol_amount": 1.0,
                                      "ts": now}])
    app.kolbook.export(app.trader.shadow, now)
    for i in range(3):
        app.audit.write("scout", "grade", wallet=f"W{i}", decision="ok")
    app.audit.flush()
    jupiter_meter.record("price", "ok")
    jupiter_meter.flush()
    return gov, cache


def test_passive_app_touches_no_daemon_owned_file(cfg, monkeypatch):
    _arm(cfg)
    _seed(cfg)
    _daemon_runs(cfg, monkeypatch)
    before = _bytes(cfg)
    app = app_mod.App(cfg)
    try:
        assert app.passive is True
        assert app.scanner.read_only and app.kolbook.read_only
        assert walletcache.READ_ONLY and supplybook.READ_ONLY
        assert gradegovernor.READ_ONLY and jupiter_meter.READ_ONLY
        assert jupiter_meter.STATE_PATH == os.path.join(
            cfg.data_dir, "jupiter-spent-v2.json")
        assert app.audit.path.endswith("decisions-passive.jsonl")
        assert app.audit.db_enabled is False and app.audit.db is None
        assert "sqlite" not in app.audit.bus.stats()
        gov, cache = _exercise_every_writer(app, cfg)
        assert _changed(before, _bytes(cfg)) == [], \
            "passive App wrote a daemon-owned file"
        # the viewer still SEES its own work: RAM book, RAM ration, rows
        assert app.scanner.first_seen_price["MINT_NEW"] == 1.0
        assert gov.spent_today() == 7 + 2      # disk 7 + two RAM-only calls
        assert gov.line_spent("roster") == 7 + 2
        assert cache.cursor("W_OLD") is not None      # read through ro
        assert cache.cursor("W_NEW") is None
        rows = open(os.path.join(cfg.data_dir, "decisions-passive.jsonl")
                    ).read().count("\n")
        assert rows >= 3
        assert jupiter_meter.snapshot()["calls"] == 6   # disk 5 + RAM 1
    finally:
        app.audit.close()
    # the daemon's cache still holds the row a prune would have deleted
    monkeypatch.setattr(walletcache, "READ_ONLY", False)
    con = sqlite3.connect(os.path.join(cfg.data_dir, "wallet-events.db"))
    assert con.execute("select count(*) from wallet_events").fetchone()[0] == 1
    con.close()


def test_make_passive_flips_the_same_writers(cfg, monkeypatch):
    """The explicit path (CLI one-shots call make_passive after App())."""
    _arm(cfg)
    _seed(cfg)
    app = app_mod.App(cfg, passive=False)
    try:
        assert not app.scanner.read_only and not walletcache.READ_ONLY
        app.make_passive()
        before = _bytes(cfg)
        assert app.scanner.read_only and app.kolbook.read_only
        assert walletcache.READ_ONLY and supplybook.READ_ONLY
        assert gradegovernor.READ_ONLY and jupiter_meter.READ_ONLY
        assert app.audit.path.endswith("decisions-passive.jsonl")
        _exercise_every_writer(app, cfg)
        assert _changed(before, _bytes(cfg)) == []
    finally:
        app.audit.close()


def test_daemon_app_still_owns_and_writes_its_files(cfg, monkeypatch):
    _arm(cfg)
    _seed(cfg)
    app = app_mod.App(cfg, passive=False)
    try:
        assert app.passive is False
        assert not app.scanner.read_only and not app.kolbook.read_only
        assert not walletcache.READ_ONLY and not supplybook.READ_ONLY
        assert not gradegovernor.READ_ONLY and not jupiter_meter.READ_ONLY
        assert jupiter_meter.STATE_PATH == os.path.join(
            cfg.data_dir, "jupiter-spent-v2.json")
        assert app.audit.path.endswith("decisions.jsonl")
        before = _bytes(cfg)
        _exercise_every_writer(app, cfg)
        changed = _changed(before, _bytes(cfg))
        for name in ("first_seen.json", "mint-supply.json", "kol-book-x.json",
                     "discovery-fairness.json", "grading-spent.json",
                     "jupiter-spent-v2.json", "decisions.jsonl"):
            assert name in changed, f"daemon did not write {name}"
    finally:
        app.audit.close()


def test_read_only_cache_on_an_absent_file_is_an_empty_cache(tmp_path,
                                                             monkeypatch):
    monkeypatch.setattr(walletcache, "READ_ONLY", True)
    cache = walletcache.WalletCache(str(tmp_path / "none" / "wallet-events.db"))
    assert cache.cursor("W") is None
    assert cache.read_events("W", 0.0, 10) == []
    assert cache.newest_ts_map() == {}
    assert cache.stats()["events"] == 0
    cache.set_cursor("W", "S", 1.0, 0.0)
    assert not os.path.exists(str(tmp_path / "none"))


def test_jupiter_meter_configure_honours_data_dir_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMEHOUND_JUPITER_METER_PATH", raising=False)
    path = jupiter_meter.configure(str(tmp_path / "d"))
    assert path == str(tmp_path / "d" / "jupiter-spent-v2.json")
    assert jupiter_meter.READ_ONLY is False
    monkeypatch.setenv("MEMEHOUND_JUPITER_METER_PATH", str(tmp_path / "env.json"))
    monkeypatch.setattr(jupiter_meter, "STATE_PATH", str(tmp_path / "env.json"))
    assert jupiter_meter.configure(str(tmp_path / "other"), read_only=True) == str(
        tmp_path / "env.json")
    assert jupiter_meter.READ_ONLY is True
