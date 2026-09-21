"""Cold attack 2026-09-21 (record F, F1b + A4(c)): a passive command
(`run.py check/grade/scout` beside the daemon) built the full App FIRST
and called make_passive() SECOND. In between, retention was armed: a
construction-time alert row archived and deleted daemon rows from the
shared events DB. And the passive App kept a live WalletCursorStore, so
a scout demotion rewrote the daemon's wallet-cursors.json from a stale
snapshot. Drives the real App/AuditTrail/EventBus/LogDB/Tracker."""
import glob
import json
import os
import sqlite3
import time

from memehound import app as app_mod
from memehound.logdb import LogDB


def _arm(cfg):
    a = cfg._d.setdefault("audit", {})
    a.update({"enabled": True, "db_enabled": True,
              "db_retention_enabled": True, "db_retention_max_rows": 50,
              "db_retention_batch_rows": 20,
              "db_retention_archive_keep_days": 0})
    e = cfg._d.setdefault("event_bus", {})
    e.update({"enabled": True, "raw_archive_enabled": False,
              "flush_interval_s": 0.05})
    cfg._d.setdefault("recovery", {})["wallet_cursor_persist"] = True
    os.makedirs(cfg.data_dir, exist_ok=True)


def _seed_db(cfg, n=50):
    db = LogDB(os.path.join(cfg.data_dir, "memehound.db"))
    db.enforce_retention = False
    db.write_events([{"t": time.time(), "stage": "DAEMON_ROW",
                      "action": "x", "i": i} for i in range(n)])
    db.close()


def _rows(cfg):
    con = sqlite3.connect(os.path.join(cfg.data_dir, "memehound.db"))
    try:
        return dict(con.execute(
            "select stage, count(*) from events group by stage").fetchall())
    finally:
        con.close()


def _archives(cfg):
    return [p for p in glob.glob(os.path.join(
        cfg.data_dir, "memehound-db-archive", "**", "*"), recursive=True)
        if os.path.isfile(p)]


def _daemon_runs(cfg, monkeypatch):
    """What daemon_pid() sees beside a live daemon: a pid file naming a
    process whose cmdline is `run.py watch`."""
    (open(os.path.join(cfg.data_dir, "watch.pid"), "w")).write("4242\n")
    monkeypatch.setattr(app_mod, "_pid_is_watch", lambda pid: pid == 4242)
    app_mod._daemon_pid_cache.clear()


def test_app_beside_a_daemon_never_archives_before_make_passive(cfg, monkeypatch):
    _arm(cfg)
    _seed_db(cfg)
    _daemon_runs(cfg, monkeypatch)
    App = app_mod.App
    app = App(cfg)
    try:
        app.audit.write("alert", "message", text="construction-time alert")
        app.audit.flush(2.0)
        rows = _rows(cfg)
        assert rows.get("DAEMON_ROW") == 50, rows
        assert _archives(cfg) == [], "App() archived daemon rows before make_passive()"
        assert app.passive is True
        assert app.tracker.cursor_store is None
    finally:
        app.audit.close()


def test_explicit_daemon_keeps_retention_and_cursor_store(cfg, monkeypatch):
    _arm(cfg)
    _seed_db(cfg)
    _daemon_runs(cfg, monkeypatch)         # even if the table says so: the
    app = app_mod.App(cfg, passive=False)  # flock made us the daemon
    try:
        assert app.passive is False
        assert app.tracker.cursor_store is not None
        for i in range(30):
            app.audit.write("scout", "grade", wallet=f"W{i}")
        app.audit.flush(2.0)
        assert sum(_rows(cfg).values()) < 80, "daemon stopped enforcing retention"
    finally:
        app.audit.close()


def test_passive_untrack_leaves_the_daemons_cursor_file_untouched(cfg, monkeypatch):
    _arm(cfg)
    path = os.path.join(cfg.data_dir, "wallet-cursors.json")
    from memehound.wallet_cursor_store import WalletCursorStore
    daemon = WalletCursorStore(path)
    for w in ("W1", "W2", "W3"):
        daemon.note(w, f"{w}_old", block_time=1.0)
    daemon.flush(force=True)
    app = app_mod.App(cfg, passive=False)
    try:
        assert app.tracker.cursor_store is not None
        app.tracker.track("W3", "scout:A", priority=10)
        daemon.note("W1", "W1_NEW", block_time=2.0)   # the daemon keeps going
        daemon.note_seen("W1", "W1_ws_sig")
        daemon.flush(force=True)
        before = open(path, "rb").read()
        app.make_passive()
        assert app.tracker.cursor_store is None
        app.tracker.untrack("W3")
        assert open(path, "rb").read() == before, "passive untrack rewrote the daemon's cursor file"
        on_disk = json.load(open(path))["wallets"]
        assert on_disk["W1"]["sig"] == "W1_NEW" and "W3" in on_disk
    finally:
        app.audit.close()
