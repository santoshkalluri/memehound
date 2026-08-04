"""Retention package (2026-08-04): permanent CA-tweet store, graded history,
archive keep-forever. The rule under test everywhere: keeping data must never
be able to break or block the live path."""
import gzip
import json
import os
import sqlite3
import time

from memehound.x_permanent import XPermanentStore


def _read_store(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_x_permanent_appends_gzip_members_and_reads_back(tmp_path):
    store = XPermanentStore(str(tmp_path / "x-permanent"))
    t = time.mktime(time.strptime("2026-08-04", "%Y-%m-%d"))
    n = store.append([
        {"t": t, "mint": "So11111111111111111111111111111111111111112",
         "symbol": "SOL", "screen_name": "alice", "content_text": "gm"},
        {"t": t, "mint": None, "symbol": "NOCA"},          # no CA -> dropped
    ])
    assert n == 1
    # second append = second gzip member; both must read back as one stream
    store.append([
        {"t": t + 60, "mint": "So11111111111111111111111111111111111111112",
         "symbol": "SOL", "screen_name": "bob", "content_text": "wagmi"},
    ])
    files = os.listdir(tmp_path / "x-permanent")
    assert files == ["202608.jsonl.gz"]
    rows = _read_store(tmp_path / "x-permanent" / files[0])
    assert [r["screen_name"] for r in rows] == ["alice", "bob"]
    assert all(r["mint"] for r in rows)


def test_x_permanent_never_raises_on_bad_disk(tmp_path):
    blocked = tmp_path / "flat-file"
    blocked.write_text("not a directory")
    store = XPermanentStore(str(blocked / "x-permanent"))   # unwritable root
    n = store.append([{"t": time.time(), "mint": "M", "symbol": "S"}])
    assert n == 0 and store.errors == 1                     # counted, not raised


def test_bridge_tee_stores_ca_rows_and_never_blocks_inserts(tmp_path, monkeypatch):
    from tests.test_gmgn_x_bridge import make_gmgn_db, insert_event
    from memehound.gmgn_x_bridge import BridgeConfig, GMGNXBridge

    source_root = tmp_path / "gmgn"
    (source_root / "segments").mkdir(parents=True)
    con = make_gmgn_db(source_root / "segments" / "segment0001.db")
    insert_event(con)

    data_dir = tmp_path / "memehound-data"
    bridge = GMGNXBridge(BridgeConfig(
        source_root=source_root, memehound_data=data_dir,
        checkpoint_path=data_dir / "gmgn_x_bridge" / "checkpoint.json",
        status_path=data_dir / "gmgn_x_bridge" / "status.json"))
    bridge.scan_once(now=time.time())

    stored = _read_store(next(
        (data_dir / "x-permanent").glob("*.jsonl.gz")))
    assert len(stored) == 1
    assert stored[0]["mint"] == "So11111111111111111111111111111111111111112"
    assert stored[0]["screen_name"] == "alice"

    # a store that explodes must not cost a single events-db insert
    insert_event(con, raw_sha="sha2", screen="mallory")
    monkeypatch.setattr(bridge.xperm, "append",
                        lambda rows: (_ for _ in ()).throw(OSError("disk")))
    result = bridge.scan_once(now=time.time())
    bridge.close()
    assert result.inserted == 1
    with sqlite3.connect(data_dir / "memehound.db") as out:
        assert out.execute("select count(*) from events").fetchone()[0] == 2


def test_graded_history_appends_on_record_and_regrade(tmp_path):
    from memehound.scout import Store, grade

    store = Store(str(tmp_path))
    g = grade([], "WALLETX")
    store.record(g, False, via="dune-20260804")
    store.record(grade([], "WALLETX"), False, via="winner")   # regrade
    lines = [json.loads(l) for l in
             open(tmp_path / "graded-history.jsonl", encoding="utf-8")]
    assert len(lines) == 2
    assert lines[0]["ev"] == "grade" and lines[0]["wallet"] == "WALLETX"
    assert lines[0]["via"] == "dune-20260804"
    # the cap can evict graded.json rows; history keeps both verdicts,
    # and first_via provenance survives in the second row
    assert lines[1]["via"] == "winner"
    assert lines[1]["first_via"] == "dune-20260804"


def test_graded_history_never_raises(tmp_path):
    from memehound.scout import Store, grade

    store = Store(str(tmp_path))
    store.history_path = str(tmp_path / "no-such-dir" / "x.jsonl")
    store.record(grade([], "W"), False, via="import")       # must not raise
    assert "W" in store.graded


def test_archive_prune_keep_days_zero_keeps_everything(tmp_path):
    from memehound.logdb import LogDB
    from tests.test_logdb_retention import rows

    arch = tmp_path / "arch" / "2026-01"
    arch.mkdir(parents=True)
    ancient = arch / "events-20260101-00.jsonl.gz"
    ancient.write_bytes(b"")
    os.utime(ancient, (time.time() - 400 * 86400,) * 2)     # over a year old
    db = LogDB(str(tmp_path / "e.db"),
               retention={"enabled": True, "max_rows": 1000,
                          "archive_keep_days": 0,           # deployed value
                          "archive_dir": str(tmp_path / "arch")})
    db._archive_pruned_at = -1e9                            # bypass throttle
    db.write_events(rows("copy", 1))
    assert ancient.exists()                                 # 0 = keep forever
