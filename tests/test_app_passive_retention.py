"""Audit 2026-09-21 finding 4: make_passive() flipped enforce_retention
only on audit._db. With the event bus on (production), AuditTrail.write
publishes to the bus, whose SQLite subscriber owns a SEPARATE LogDB with
retention on — so a passive `run.py check/grade/scout` still archived and
deleted journal rows beside the daemon. Drives the real App/AuditTrail/
EventBus/LogDB."""
import glob
import os
import sqlite3


def _arm(cfg):
    a = cfg._d.setdefault("audit", {})
    a.update({"enabled": True, "db_enabled": True,
              "db_retention_enabled": True,      # config.yaml: true
              "db_retention_max_rows": 50,       # prod: 15,000,000
              "db_retention_batch_rows": 20,
              "db_retention_archive_keep_days": 0})
    e = cfg._d.setdefault("event_bus", {})
    e.update({"enabled": True, "raw_archive_enabled": False,
              "flush_interval_s": 0.05})


def _count(cfg):
    con = sqlite3.connect(os.path.join(cfg.data_dir, "memehound.db"))
    try:
        return con.execute("select count(*) from events").fetchone()[0]
    finally:
        con.close()


def _archives(cfg):
    return [a for a in glob.glob(os.path.join(
        cfg.data_dir, "memehound-db-archive", "**", "*"), recursive=True)
        if os.path.isfile(a)]


def test_passive_app_never_runs_db_retention_through_the_bus(cfg):
    _arm(cfg)
    from memehound.app import App
    app = App(cfg)
    assert app.audit.bus is not None
    app.make_passive()
    try:
        before = _count(cfg)
        for i in range(120):
            app.audit.write("scout", "grade", wallet=f"W{i}", decision="ok")
        app.audit.flush()
        # cold attack F3.1 (round 4) tightened this rule: the passive
        # process no longer writes its rows INTO the daemon's DB with
        # retention off — it writes none there at all (the SQLite bus
        # writer is dropped; its rows live in decisions-passive.jsonl)
        assert _count(cfg) == before, "passive process touched journal rows"
        assert _archives(cfg) == [], "passive process wrote an archive"
        passive_rows = open(os.path.join(
            cfg.data_dir, "decisions-passive.jsonl")).read().count("\n")
        assert passive_rows >= 120
    finally:
        app.audit.close()


def test_daemon_app_still_enforces_retention_through_the_bus(cfg):
    """The guard is passive-only: the daemon remains the retention owner."""
    _arm(cfg)
    from memehound.app import App
    app = App(cfg, passive=False)
    try:
        for i in range(120):
            app.audit.write("scout", "grade", wallet=f"W{i}", decision="ok")
        app.audit.flush()
        assert _count(cfg) < 120
    finally:
        app.audit.close()
