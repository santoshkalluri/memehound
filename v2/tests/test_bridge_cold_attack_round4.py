"""Cold attack round 3 → build round 4 (2026-09-21, record J, C1-C):

C3.1: v1 writes the same (mint, outcome) row again days later (real
launches.jsonl: 392 repeated pairs, 49 past the two-day key window). The
idempotency key was gone, the row was past the persisted offset (a first
read, not a replay), so one launch died twice and the creator's next coin
was blocked as creator-3-dead-launches on two real deaths. The Token
Book row now remembers the epoch of the counts it was counted under.

C3.2: Tail.read_new stat'ed the path, then opened it by name: a rotation
in between put the old offset on the new file; a second rotation while
the rotated-out generation drained recorded the wrong inode; an inode
reused by a newer generation (ext4, 3+ rotations missed) read as "same
file, grown". It now opens first, judges the handle by fstat, and keeps
a fingerprint of the last bytes read.

Drives the real Bridge / Tail on temp dirs; modelled on the attack
scripts c3_1_v1_reemits_outcome.py and c3_2_tail_rotation_races.py."""
import builtins
import json
import os
import time

import v2.bridge as B
from v2.bridge import Bridge, CREATOR_DEATHS_BLOCK, Tail

DAY = 86400


def _row(mint, outcome, t, creator="CREATOR_C", funder="FUNDER_F"):
    return json.dumps({"t": t, "t0": t - 900, "mint": mint, "creator": creator,
                       "funder": funder, "outcome": outcome, "sym": "X"}) + "\n"


def _dirs(tmp_path):
    data = str(tmp_path / "data")
    os.makedirs(data)
    return data, os.path.join(data, "v2"), os.path.join(data, "launches.jsonl")


# -- C3.1 --------------------------------------------------------------------

def test_c3_1_a_re_emitted_outcome_past_the_key_window_counts_once(
        tmp_path, monkeypatch):
    assert CREATOR_DEATHS_BLOCK == 3
    data, state, lp = _dirs(tmp_path)
    t0 = time.time()
    with open(lp, "w") as fh:
        fh.write(_row("MINT_1", "faded", t0 - 4 * DAY))
        fh.write(_row("MINT_2", "faded", t0 - 4 * DAY + 60))
    bridge = Bridge(data, state)
    bridge.drain_once()
    bridge.snapshot()
    assert bridge.lineage["creators"]["CREATOR_C"] == {"rugs": 0, "deaths": 2}
    monkeypatch.setattr(B.time, "time", lambda: t0 + 3 * DAY)
    bridge.snapshot_light()
    assert bridge.lineage["counted"] == {}          # keys pruned
    with open(lp, "a") as fh:
        fh.write(_row("MINT_1", "faded", t0 + 3 * DAY - 30))
    bridge.drain_once()
    assert bridge.lineage["creators"]["CREATOR_C"] == {"rugs": 0, "deaths": 2}, (
        "the same (mint, outcome) counted twice once the key was gone")
    assert bridge.lineage_book_skipped == 1
    with open(lp, "a") as fh:
        fh.write(_row("MINT_3", "graduated", t0 + 3 * DAY))
    bridge.drain_once()
    assert bridge.book.rows["MINT_3"]["blocked"] is None
    # a NEW outcome for the same mint is still its own count
    with open(lp, "a") as fh:
        fh.write(_row("MINT_2", "rugged", t0 + 3 * DAY + 10))
    bridge.drain_once()
    assert bridge.lineage["creators"]["CREATOR_C"] == {"rugs": 1, "deaths": 3}


def test_c3_1_the_mark_survives_a_restart_with_the_book(tmp_path, monkeypatch):
    """Book and lineage on disk, keys pruned, a new process reads the
    re-emitted row: the persisted mark (same epoch) still skips it."""
    data, state, lp = _dirs(tmp_path)
    t0 = time.time()
    with open(lp, "w") as fh:
        fh.write(_row("MINT_1", "faded", t0 - 4 * DAY))
    b1 = Bridge(data, state)
    b1.drain_once()
    monkeypatch.setattr(B.time, "time", lambda: t0 + 3 * DAY)
    b1.snapshot()                                   # prunes keys, saves book
    assert b1.lineage["counted"] == {}
    row = json.loads(open(os.path.join(state, "tokenbook.jsonl")).readline())
    assert row["lineage_counted"] == {"faded": b1.lineage["epoch"]}
    with open(lp, "a") as fh:
        fh.write(_row("MINT_1", "faded", t0 + 3 * DAY - 30))
    b2 = Bridge(data, state)
    b2.drain_once()
    assert b2.lineage["creators"]["CREATOR_C"] == {"rugs": 0, "deaths": 1}


def test_c3_1_a_lost_lineage_starts_a_new_epoch_and_counts_once_again(
        tmp_path, monkeypatch):
    """lineage.json gone (counts reset) but the book keeps its marks: the
    marks belong to the old epoch and must not silence the fresh counts
    — the C-1 doctrine, "a fresh lineage counts every row once"."""
    data, state, lp = _dirs(tmp_path)
    t0 = time.time()
    with open(lp, "w") as fh:
        fh.write(_row("MINT_1", "faded", t0 - 4 * DAY))
    b1 = Bridge(data, state)
    b1.drain_once()
    b1.snapshot()
    old_epoch = b1.lineage["epoch"]
    os.unlink(os.path.join(state, "lineage.json"))
    monkeypatch.setattr(B.time, "time", lambda: t0 + 3 * DAY)
    with open(lp, "a") as fh:
        fh.write(_row("MINT_1", "faded", t0 + 3 * DAY - 30))
    b2 = Bridge(data, state)
    assert b2.lineage["epoch"] != old_epoch
    b2.drain_once()
    assert b2.lineage["creators"]["CREATOR_C"] == {"rugs": 0, "deaths": 1}
    assert b2.book.rows["MINT_1"]["lineage_counted"] == {"faded": b2.lineage["epoch"]}


# -- C3.2 --------------------------------------------------------------------

def _write(path, lines, mode="w"):
    with open(path, mode) as fh:
        fh.write("".join(l + "\n" for l in lines))


def _rotate(path, new_lines):
    """v1's rotation (audit.py): .old -> .old.1, current -> .old, fresh."""
    if os.path.exists(path + ".old"):
        os.replace(path + ".old", path + ".old.1")
    os.replace(path, path + ".old")
    _write(path, new_lines)


def _run(tail, hook=None):
    out = []
    for line in tail.read_new():
        out.append((line, tail.replay))
        if hook:
            hook(line)
    return out


def _judge(got, expected):
    yielded = [l for l, _ in got]
    lost = [l for l in expected if l not in yielded]
    dup = sorted({l for l in yielded if yielded.count(l) > 1})
    unflagged = [l for l in dup if all(not r for ll, r in got if ll == l)]
    return lost, dup, unflagged


def test_c3_2a_rotation_between_stat_and_open_loses_nothing(tmp_path,
                                                             monkeypatch):
    p = str(tmp_path / "decisions.jsonl")
    _write(p, ["a1", "a2", "a3"])
    tail = Tail(p, {})
    _run(tail)
    _write(p, ["a4", "a5"], mode="a")
    real_open = builtins.open
    fired = {"n": 0}

    def racing_open(path, *a, **k):
        if os.fspath(path) == p and fired["n"] == 0:
            fired["n"] = 1
            _rotate(p, ["b1-long-line-to-make-B-bigger-than-A", "b2", "b3", "b4"])
        return real_open(path, *a, **k)
    monkeypatch.setattr(B, "open", racing_open, raising=False)
    got = _run(tail)
    monkeypatch.delattr(B, "open")
    got += _run(tail)
    got += _run(tail)
    lost, dup, unflagged = _judge(got, [
        "a4", "a5", "b1-long-line-to-make-B-bigger-than-A", "b2", "b3", "b4"])
    assert not lost and not unflagged, (lost, dup, unflagged, got)


def test_c3_2b_second_rotation_while_draining_the_first(tmp_path):
    p = str(tmp_path / "decisions.jsonl")
    _write(p, ["a1", "a2", "a3"])
    tail = Tail(p, {})
    _run(tail)
    _write(p, ["a4", "a5"], mode="a")
    _rotate(p, ["b1", "b2"])
    fired = {"n": 0}

    def second_rotation(line):
        if line == "a4" and fired["n"] == 0:
            fired["n"] = 1
            _rotate(p, ["c1-longer-than-b", "c2-longer-than-b"])
    got = _run(tail, hook=second_rotation)
    got += _run(tail)
    got += _run(tail)
    lost, dup, unflagged = _judge(got, [
        "a4", "a5", "b1", "b2", "c1-longer-than-b", "c2-longer-than-b"])
    assert not lost and not unflagged, (lost, dup, unflagged, got)


def test_c3_2c_inode_reused_by_a_newer_generation_is_not_same_file_grown(
        tmp_path, monkeypatch):
    """Real reuse: stat AND fstat of the current file report the tracked
    inode, the file is longer than the offset, but its bytes are new."""
    p = str(tmp_path / "decisions.jsonl")
    _write(p, ["a1", "a2", "a3"])
    tail = Tail(p, {})
    _run(tail)
    tracked = tail.state["inode"]
    _rotate(p, ["b1"])
    _rotate(p, ["c1"])
    _rotate(p, ["d1-long-enough-to-exceed-A", "d2", "d3"])
    real_stat, real_fstat = os.stat, os.fstat

    def reuse(st):
        return os.stat_result((st.st_mode, tracked, st.st_dev, st.st_nlink,
                               st.st_uid, st.st_gid, st.st_size, st.st_atime,
                               st.st_mtime, st.st_ctime))

    def fake_stat(path, *a, **k):
        st = real_stat(path, *a, **k)
        return reuse(st) if os.fspath(path) == p else st

    def fake_fstat(fd, *a, **k):
        st = real_fstat(fd, *a, **k)
        return reuse(st) if real_stat(p).st_ino == st.st_ino else st
    monkeypatch.setattr(os, "stat", fake_stat)
    monkeypatch.setattr(os, "fstat", fake_fstat)
    got = _run(tail)
    got += _run(tail)
    lost, _dup, _unflagged = _judge(got, ["d1-long-enough-to-exceed-A", "d2", "d3"])
    assert not lost, (lost, got)
    assert tail.state["offset"] == real_stat(p).st_size


def test_c3_2_same_inode_grown_with_matching_bytes_is_a_plain_append(tmp_path):
    p = str(tmp_path / "decisions.jsonl")
    _write(p, ["a1", "a2"])
    tail = Tail(p, {})
    assert [l for l, _ in _run(tail)] == ["a1", "a2"]
    _write(p, ["a3"], mode="a")
    got = _run(tail)
    assert got == [("a3", False)]
    assert _run(tail) == []


def test_c3_2_state_without_a_fingerprint_still_tails(tmp_path):
    """A cursor persisted by the round-3 code has no `tail`: judged by
    inode and size as before until the first line read stamps one."""
    p = str(tmp_path / "decisions.jsonl")
    _write(p, ["a1", "a2"])
    st = {"inode": os.stat(p).st_ino, "offset": os.path.getsize(p)}
    tail = Tail(p, st)
    assert _run(tail) == []
    _write(p, ["a3"], mode="a")
    assert _run(tail) == [("a3", False)]
    assert st["tail"]


def test_c3_1_a_kill_after_the_book_save_never_leaves_a_mark_without_its_count(
        tmp_path):
    """The mark rides the book, the count rides lineage.json: the full
    snapshot must land lineage first, or a kill between the two leaves a
    same-epoch mark on disk that silences the row's re-read (the round-2
    c2_2 script's shape, re-run on the marked book)."""
    data, state, lp = _dirs(tmp_path)
    t0 = time.time()
    with open(lp, "w") as fh:
        fh.write(_row("M1", "faded", t0 - 100))
    b = Bridge(data, state)
    b.drain_once()
    b.snapshot()
    with open(lp, "a") as fh:
        fh.write(_row("M2", "rugged", t0 - 50))
    b.drain_once()
    assert b.lineage["creators"]["CREATOR_C"] == {"rugs": 1, "deaths": 2}

    class Killed(Exception):
        pass

    def die():
        raise Killed("kill between the lineage write and the book save")
    order = []
    real_book_save, real_light = b.book.save, b.snapshot_light
    b.snapshot_light = lambda: (order.append("lineage"), real_light())[1]
    b.book.save = lambda path: (order.append("book"), die())
    try:
        b.snapshot()
    except Killed:
        pass
    assert order == ["lineage", "book"]
    b2 = Bridge(data, state)
    assert b2.drain_once() == 1                      # M2 re-read (old cursor)
    assert b2.lineage["creators"]["CREATOR_C"] == {"rugs": 1, "deaths": 2}
