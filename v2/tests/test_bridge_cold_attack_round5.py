"""Cold attack round 4 → build round 5 (2026-09-21, record L, C1-C):

C4.2: the C3.1 fix stamped the Token Book row with the epoch mark only
on the FIRST count. `_count_once` returned on a key hit before that
line, so a bridge crash between snapshot_light (lineage + keys, every
60 s) and snapshot (book + cursor, every 900 s) re-read the row unflagged
(same inode, same bytes below the offset), the key absorbed it, and the
row never got its mark. Two days later the key was pruned and v1's late
re-emit of the same (mint, outcome) — the exact case C3.1 exists for —
counted the death again: creator-3-dead-launches on two real deaths.

Drives the real Bridge on temp dirs, modelled on c4_2_epoch_marks.py."""
import json
import os
import time

import v2.bridge as B
from v2.bridge import Bridge

DAY = 86400


def _write(path, rows):
    with open(path, "a") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _run(tmp_path, crash: bool):
    data, state = str(tmp_path / "data"), str(tmp_path / "v2")
    os.makedirs(data)
    lp = os.path.join(data, "launches.jsonl")
    t0 = time.time() - 10 * DAY
    _write(lp, [{"mint": "M0", "outcome": "faded", "creator": "C", "t": t0}])
    br = Bridge(data, state)
    br.drain_once()
    br.snapshot()                              # cursor past M0; C deaths=1
    _write(lp, [{"mint": "M1", "outcome": "faded", "creator": "C", "t": t0 + 60}])
    br.drain_once()
    br.snapshot_light()                        # lineage (key M1:faded) saved; book + cursor NOT
    if crash:
        br = Bridge(data, state)               # restart: cursor still before M1
        assert br.drain_once() == 1            # M1 re-read as a first read
        assert br.tails["launches"][0].replay is False
    br.snapshot()
    return br, lp, t0


def _three_days_later(monkeypatch, br, lp, t0):
    real = time.time()
    monkeypatch.setattr(B.time, "time", lambda: real + 3 * DAY)
    br.snapshot_light()                        # _prune_counted drops the keys
    assert [k for k in br.lineage["counted"] if k.startswith("M1")] == []
    _write(lp, [{"mint": "M1", "outcome": "faded", "creator": "C",
                 "t": t0 + 3 * DAY}])          # v1 re-emits the same pair
    br.drain_once()
    _write(lp, [{"mint": "M2", "outcome": "alive", "creator": "C",
                 "t": t0 + 3 * DAY + 1}])      # C's next coin
    br.drain_once()


def test_c4_2_key_hit_on_a_crash_lag_re_read_still_stamps_the_book_mark(
        tmp_path, monkeypatch):
    br, lp, t0 = _run(tmp_path, crash=True)
    marks = br.book.rows["M1"].get("lineage_counted")
    assert isinstance(marks, dict) and marks.get("faded") == br.lineage["epoch"], (
        "the key absorbed the re-read and the row carries no mark")
    assert br.lineage["creators"]["C"]["deaths"] == 2
    _three_days_later(monkeypatch, br, lp, t0)
    assert br.lineage["creators"]["C"]["deaths"] == 2, (
        "v1's re-emit past the key window counted the death again")
    assert br.lineage_book_skipped == 1
    assert br.book.is_blocked("M2") is None


def test_c4_2_control_without_a_crash_is_unchanged(tmp_path, monkeypatch):
    br, lp, t0 = _run(tmp_path, crash=False)
    assert br.book.rows["M1"]["lineage_counted"]["faded"] == br.lineage["epoch"]
    _three_days_later(monkeypatch, br, lp, t0)
    assert br.lineage["creators"]["C"]["deaths"] == 2
    assert br.lineage_book_skipped == 1
    assert br.book.is_blocked("M2") is None


def test_c4_2_a_key_hit_on_a_row_the_book_does_not_hold_yet_is_still_a_skip(
        tmp_path):
    """The stamp needs a row; without one the key alone still refuses the
    replay (as before) and nothing raises."""
    data, state = str(tmp_path / "data"), str(tmp_path / "v2")
    os.makedirs(data)
    br = Bridge(data, state)
    assert br._count_once("GHOST", "faded") is True
    assert br._count_once("GHOST", "faded") is False
    assert "GHOST" not in br.book.rows
