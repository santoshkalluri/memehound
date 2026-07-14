"""Retention shape: stage caps, hourly-rolled archives, archive pruning.

Pins the 2026-07-09 review fixes: radar-gate spam (85% of production rows)
must not evict the copy/scout/wallet decision trail, and the archive must
stop minting one file per purge batch (~50k files/day)."""
import glob
import os
import time

from memehound.logdb import LogDB, retention_config


def rows(stage, n, t0=None):
    t0 = t0 or time.time()
    return [{"t": t0 + i, "stage": stage, "action": "x", "mint": f"M{i}"}
            for i in range(n)]


def test_stage_cap_purges_radar_but_keeps_decision_trail(tmp_path):
    db = LogDB(str(tmp_path / "e.db"),
               retention={"enabled": True, "max_rows": 1_000_000,
                          "batch_rows": 10_000,
                          "stage_max_rows": {"radar": 50},
                          "archive_dir": str(tmp_path / "arch")})
    db.write_events(rows("copy", 20))
    db._stage_swept_at = -1e9                   # bypass the 30s throttle
    db.write_events(rows("radar", 200))
    left = dict(db.con.execute(
        "select stage, count(*) from events group by stage").fetchall())
    assert left["radar"] == 50                  # capped
    assert left["copy"] == 20                   # untouched
    # the purged radar rows landed in the archive, not the void
    archived = glob.glob(str(tmp_path / "arch" / "*" / "*.jsonl.gz"))
    assert archived


def test_archive_rolls_hourly_not_per_batch(tmp_path):
    db = LogDB(str(tmp_path / "e.db"),
               retention={"enabled": True, "max_rows": 10, "batch_rows": 5,
                          "archive_dir": str(tmp_path / "arch")})
    for _ in range(6):                          # many purge batches, one hour
        db.write_events(rows("radar", 10))
    archived = glob.glob(str(tmp_path / "arch" / "*" / "*.jsonl.gz"))
    assert len(archived) == 1                   # one hourly file, appended
    name = os.path.basename(archived[0])
    assert name.startswith("events-20") and name.endswith(".jsonl.gz")


def test_cached_row_count_stays_exact_across_purges(tmp_path):
    """The 15M-cap raise (2026-07-11) made the per-write count(*) too hot, so
    retention runs on an O(1) cached total. It must track reality exactly
    through inserts, global purges, and stage purges."""
    db = LogDB(str(tmp_path / "e.db"),
               retention={"enabled": True, "max_rows": 100, "batch_rows": 30,
                          "stage_max_rows": {"radar": 10},
                          "archive_dir": str(tmp_path / "arch")})
    db.write_events(rows("copy", 80))
    db._stage_swept_at = -1e9                   # arm the stage sweep
    db.write_events(rows("radar", 60))          # trips global AND radar caps
    assert db._live_rows == db.con.execute(
        "select count(*) from events").fetchone()[0]
    # global cap still enforced through the cache (batch_rows per write)
    db.write_events(rows("copy", 40))
    assert db._live_rows == db.con.execute(
        "select count(*) from events").fetchone()[0]
    assert db.count() <= 100 + 40               # converging on the cap


def test_archive_prune_deletes_expired_files(tmp_path):
    arch = tmp_path / "arch" / "2026-01"
    arch.mkdir(parents=True)
    old = arch / "events-20260101-00.jsonl.gz"
    old.write_bytes(b"")
    os.utime(old, (time.time() - 90 * 86400,) * 2)
    fresh = arch / "events-20260701-00.jsonl.gz"
    fresh.write_bytes(b"")
    db = LogDB(str(tmp_path / "e.db"),
               retention={"enabled": True, "max_rows": 1000,
                          "archive_keep_days": 30,
                          "archive_dir": str(tmp_path / "arch")})
    db._archive_pruned_at = -1e9                # bypass the hourly throttle
    db.write_events(rows("copy", 1))
    assert not old.exists()
    assert fresh.exists()


def test_gmgn_x_and_launch_stages_are_cappable(tmp_path):
    class A:  # config stand-in
        db_retention_enabled = True
        db_retention_gmgn_x_max_rows = 7
        db_retention_launch_max_rows = 9

    rc = retention_config(A(), str(tmp_path))
    assert rc["stage_max_rows"]["gmgn_x"] == 7
    assert rc["stage_max_rows"]["launch"] == 9
