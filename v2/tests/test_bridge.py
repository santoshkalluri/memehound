import json
import os
import time

from v2.bridge import Bridge

# recent, not frozen: a hardcoded epoch ages past the book's 24h warm-idle
# demotion clock and the test rots into a time bomb (bit us 2026-07-08)
T0 = time.time() - 3600


def write_rows(path, rows):
    with open(path, "a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def make(tmp_path):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    (data / "decisions.jsonl").touch()
    (data / "launches.jsonl").touch()
    return data, Bridge(str(data), str(tmp_path / "state"))


def test_ingests_decisions_and_launches(tmp_path):
    data, bridge = make(tmp_path)
    write_rows(data / "decisions.jsonl",
               [{"mint": "M1", "ts": T0, "kind": "candidate",
                 "decision": "reject", "score": 55.0}])
    write_rows(data / "launches.jsonl",
               [{"mint": "M2", "t": T0, "dev_buy": 1.5, "outcome": "faded"}])
    n = bridge.drain_once()
    assert n == 2
    assert bridge.book.get("M1")["tier"] == "warm"
    assert bridge.book.field("M1", "score") == 55.0
    assert bridge.book.field("M2", "dev_buy") == 1.5
    assert bridge.book.get("M2")["first_seen"] == T0


def test_cursor_resume_no_duplicates(tmp_path):
    data, bridge = make(tmp_path)
    write_rows(data / "decisions.jsonl", [{"mint": "M1", "ts": T0, "kind": "x"}])
    bridge.drain_once()
    bridge.book.save(bridge.book_path)
    bridge._save_cursors()

    # new process resumes from cursor; only new rows ingest
    bridge2 = Bridge(str(data), str(tmp_path / "state"))
    write_rows(data / "decisions.jsonl", [{"mint": "M2", "ts": T0 + 1, "kind": "x"}])
    n = bridge2.drain_once()
    assert n == 1
    assert bridge2.book.get("M1") is not None    # survived via snapshot
    assert bridge2.book.get("M2") is not None


def test_rotation_rereads_and_dedup_absorbs(tmp_path):
    data, bridge = make(tmp_path)
    path = data / "decisions.jsonl"
    write_rows(path, [{"mint": "M1", "ts": T0, "kind": "x"}])
    bridge.drain_once()
    sightings_before = bridge.book.get("M1")["sightings"]

    # daily rotation: file replaced with a fresh one
    os.rename(path, data / "decisions.jsonl.old")
    write_rows(path, [{"mint": "M1", "ts": T0, "kind": "x"},   # replayed row
                      {"mint": "M3", "ts": T0 + 2, "kind": "x"}])
    bridge.drain_once()
    assert bridge.book.get("M3") is not None
    # replayed duplicate was deduped by the spine, not double-counted
    assert bridge.book.get("M1")["sightings"] == sightings_before


def test_torn_tail_line_retried_next_pass(tmp_path):
    data, bridge = make(tmp_path)
    path = data / "decisions.jsonl"
    with open(path, "a") as fh:                   # writer mid-append, no newline
        fh.write('{"mint": "M1", "ts": %f, "kind": "x"}' % T0)
    assert bridge.drain_once() == 0
    with open(path, "a") as fh:                   # writer finishes the line
        fh.write("\n")
    assert bridge.drain_once() == 1
    assert bridge.book.get("M1") is not None


def test_rotation_drains_old_file_tail(tmp_path):
    # bridge down across a rotation: the unread tail of the rotated-out file
    # must still reach the spine (2026-07-07 audit finding R1)
    data, bridge = make(tmp_path)
    path = data / "decisions.jsonl"
    write_rows(path, [{"mint": "M1", "ts": T0, "kind": "x"}])
    assert bridge.drain_once() == 1
    # two more rows land, THEN v1 rotates, THEN more rows in the new file —
    # all before the bridge gets another turn
    write_rows(path, [{"mint": "M2", "ts": T0 + 1, "kind": "x"},
                      {"mint": "M3", "ts": T0 + 2, "kind": "x"}])
    os.replace(path, str(path) + ".old")
    write_rows(path, [{"mint": "M4", "ts": T0 + 3, "kind": "x"}])
    assert bridge.drain_once() == 3            # M2+M3 from .old, M4 from new
    for mint in ("M2", "M3", "M4"):
        assert bridge.book.get(mint) is not None, mint


def test_book_snapshot_is_dirty_gated_and_slower_than_light(tmp_path):
    data, bridge = make(tmp_path)
    saves = {"book": 0, "light": 0}
    real_light = bridge.snapshot_light
    bridge.book.save = lambda _p: saves.__setitem__("book", saves["book"] + 1)
    bridge.snapshot_light = (
        lambda: (saves.__setitem__("light", saves["light"] + 1), real_light())[1])

    bridge._last_tick = time.time()            # suppress the startup tick
    bridge._last_snapshot = time.time()
    bridge.drain_once()                        # nothing ingested: not dirty
    bridge._last_snapshot = 0.0                # window open, still not dirty
    bridge.drain_once()
    assert saves == {"book": 0, "light": 0}

    write_rows(data / "decisions.jsonl", [{"mint": "M1", "ts": T0, "kind": "x"}])
    bridge._last_snapshot = 0.0                # force the 60s window open
    bridge.drain_once()
    assert saves["light"] == 1 and saves["book"] == 0   # light only

    bridge._last_book_snapshot = 0.0           # force the 900s window open
    bridge.drain_once()
    assert saves["book"] == 1                  # full: book + cursors together
    assert bridge._dirty == 0


def test_double_rotation_drains_both_generations(tmp_path):
    # bridge down across TWO rotations: v1 keeps .old.1 + .old now, and the
    # bridge must drain its cursor tail plus every newer generation
    data, bridge = make(tmp_path)
    path = data / "decisions.jsonl"
    write_rows(path, [{"mint": "M1", "ts": T0, "kind": "x"}])
    assert bridge.drain_once() == 1
    write_rows(path, [{"mint": "M2", "ts": T0 + 1, "kind": "x"}])
    os.replace(path, str(path) + ".old")                     # rotation 1
    write_rows(path, [{"mint": "M3", "ts": T0 + 2, "kind": "x"}])
    os.replace(str(path) + ".old", str(path) + ".old.1")     # rotation 2
    os.replace(path, str(path) + ".old")
    write_rows(path, [{"mint": "M4", "ts": T0 + 3, "kind": "x"}])
    assert bridge.drain_once() == 3
    for mint in ("M2", "M3", "M4"):
        assert bridge.book.get(mint) is not None, mint


def test_ear_ungraded_export(tmp_path):
    """Recently-trading, never-graded ear wallets export for the v1 ear
    grader; graded and stale wallets stay out."""
    data, bridge = make(tmp_path)
    now = time.time()
    bridge.wallets.see("Wfresh", now=now - 60)
    bridge.wallets.note_trade("Wfresh", now=now - 60)
    bridge.wallets.see("Wgraded", now=now - 60)
    bridge.wallets.note_trade("Wgraded", now=now - 60)
    bridge.wallets.note_grade("Wgraded", passed=False, net_sol=0.0,
                              win_rate=0.0, closed=0, now=now)
    bridge.wallets.see("Wstale", now=now - 80 * 3600)
    bridge.wallets.note_trade("Wstale", now=now - 80 * 3600)
    bridge.wallets.see("Wnevertraded", now=now)
    bridge.snapshot_light()
    out = (tmp_path / "state" / "ear-ungraded.txt").read_text().split()
    assert out == ["Wfresh"]
