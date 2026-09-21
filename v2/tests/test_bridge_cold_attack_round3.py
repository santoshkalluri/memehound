"""Cold attack round 3 (2026-09-21, record H, C1-C): two under-count holes
left by the round-1 double-count fix.

C-1: rows written by v1 while the bridge was down for longer than
LINEAGE_KEY_KEEP_S were read for the FIRST time after the restart, but
_on_launch judged "already counted" from the row's age alone, so two rugs
in the outage window counted 0 and the creator's next coin was not
blocked. The Tail now flags rows it re-reads (rewind, rotation drain of
an untraceable generation, lost cursor) as replays; the stale rule
applies to replays only.

C-2: snapshot() wrote the cursor BEFORE lineage.json; a kill in between
left the cursor past rows whose counts lived only in RAM. lineage is now
written first: a cursor older than lineage replays rows the keys absorb.

Drives the real Bridge on temp dirs; modelled on the attack scripts
c2_1_outage_stale_undercount.py and c2_2_snapshot_order_crash.py."""
import json
import os
import time

from v2.bridge import Bridge, CREATOR_RUGS_BLOCK, LINEAGE_KEY_KEEP_S

NOW = time.time()
DAY = 86400


def _row(mint, creator, outcome, t, funder=None):
    return json.dumps({"t": t, "t0": t - 900, "mint": mint, "creator": creator,
                       "funder": funder, "outcome": outcome}) + "\n"


def _dirs(tmp_path):
    data = str(tmp_path / "data")
    os.makedirs(data)
    return data, os.path.join(data, "v2"), os.path.join(data, "launches.jsonl")


# -- C-1 ---------------------------------------------------------------------

def test_c1_rows_first_read_after_a_long_outage_are_counted(tmp_path):
    """The attack: counts on disk, bridge down three days, v1 appends two
    rugs by CREATOR_B and then a fresh coin by the same creator."""
    assert CREATOR_RUGS_BLOCK == 1
    data, state, lp = _dirs(tmp_path)
    with open(lp, "w") as fh:
        fh.write(_row("M1", "CREATOR_A", "faded", NOW - 4 * DAY))
    b1 = Bridge(data, state)
    b1.drain_once()
    b1.snapshot()                                 # cursor + lineage on disk
    assert b1.lineage["creators"]["CREATOR_A"] == {"rugs": 0, "deaths": 1}
    # bridge down for 3 days; v1 keeps writing past the persisted offset
    with open(lp, "a") as fh:
        fh.write(_row("M2", "CREATOR_B", "rugged", NOW - 3 * DAY))
        fh.write(_row("M3", "CREATOR_B", "rugged", NOW - 2.5 * DAY))
        fh.write(_row("M4", "CREATOR_B", "faded", NOW - 60))
    b2 = Bridge(data, state)
    assert b2.drain_once() == 3
    assert b2.lineage["creators"].get("CREATOR_B") == {"rugs": 2, "deaths": 3}, (
        "rugs first read after the outage were treated as replays")
    assert b2.lineage_stale_skipped == 0
    assert b2.blocked_map().get("M4") == "creator-rugged-2x"


def test_c1_reread_after_compaction_skips_old_rows_but_counts_rows_past_the_old_offset(tmp_path, monkeypatch):
    """The round-1 property and C-1 together on one file: after a
    compaction (new inode) the bridge re-reads from zero. Rows below the
    persisted offset are replays (old ones skipped, no double count); rows
    v1 appended beyond it while the bridge was down are new and count
    whatever their age."""
    import v2.bridge as bridge_mod
    data, state, lp = _dirs(tmp_path)
    with open(lp, "w") as fh:
        fh.write(_row("R1", "CREATOR_X", "rugged", NOW - 3600, funder="FUNDER_F"))
        fh.write(_row("R2", "CREATOR_Y", "faded", NOW - 1800))
    b1 = Bridge(data, state)
    b1.drain_once()
    b1.snapshot()
    old_offset = b1.cursors["launches"]["offset"]
    assert b1.lineage["funders"] == {"FUNDER_F": 1}
    for k in b1.lineage["counted"]:              # keys age out (as designed)
        b1.lineage["counted"][k] -= LINEAGE_KEY_KEEP_S + 10
    b1.snapshot_light()
    assert json.load(open(b1.lineage_path))["counted"] == {}
    # bridge down: v1 appends a rug by a new creator, then the operator
    # compacts the file (same rows, new inode)
    with open(lp, "a") as fh:
        fh.write(_row("R3", "CREATOR_Z", "rugged", NOW - 600, funder="FUNDER_F"))
    os.replace(lp, lp + ".compacted")
    with open(lp, "w") as fh, open(lp + ".compacted") as src:
        fh.write(src.read())
    assert os.path.getsize(lp) > old_offset
    later = NOW + 3 * DAY
    monkeypatch.setattr(bridge_mod.time, "time", lambda: later)
    b2 = Bridge(data, state)
    assert b2.drain_once() == 3
    assert b2.lineage_stale_skipped == 2         # R1, R2: replays, skipped
    assert b2.lineage["creators"]["CREATOR_X"]["rugs"] == 1, "R1 double-counted"
    assert b2.lineage["creators"]["CREATOR_Z"]["rugs"] == 1, (
        "R3 lies past the old offset: first read, must count")
    assert b2.lineage["funders"] == {"FUNDER_F": 2}


def test_c1_lost_cursor_reread_is_a_replay_and_never_double_counts(tmp_path, monkeypatch):
    """bridge-cursor.json lost, lineage intact: the whole file is a
    possible replay, so old rows are skipped, not counted a second time;
    fresh rows inside the key window are absorbed by the keys."""
    import v2.bridge as bridge_mod
    data, state, lp = _dirs(tmp_path)
    with open(lp, "w") as fh:
        fh.write(_row("L1", "CREATOR_P", "rugged", NOW - 3600, funder="FUNDER_Q"))
    b1 = Bridge(data, state)
    b1.drain_once()
    b1.snapshot()
    for k in b1.lineage["counted"]:
        b1.lineage["counted"][k] -= LINEAGE_KEY_KEEP_S + 10
    b1.snapshot_light()
    os.remove(b1.cursor_path)
    with open(lp, "a") as fh:
        fh.write(_row("L2", "CREATOR_P", "faded", NOW - 60))
    later = NOW + 3 * DAY
    monkeypatch.setattr(bridge_mod.time, "time", lambda: later)
    b2 = Bridge(data, state)
    b2.drain_once()
    assert b2.lineage["creators"]["CREATOR_P"]["rugs"] == 1
    assert b2.lineage["funders"] == {"FUNDER_Q": 1}
    assert b2.lineage_stale_skipped == 2


# -- C-2 ---------------------------------------------------------------------

class _Killed(Exception):
    pass


def test_c2_kill_between_lineage_and_cursor_writes_counts_the_rug_once(tmp_path):
    """The attack: one rug drained (counted in RAM), then a kill injected
    between the two writes of snapshot(). Whatever the order, the rug must
    be counted exactly once after a restart on the same dirs."""
    data, state, lp = _dirs(tmp_path)
    with open(lp, "w") as fh:
        fh.write(_row("M1", "C", "faded", NOW - 100))
    b = Bridge(data, state)
    b.drain_once()
    b.snapshot()
    with open(lp, "a") as fh:
        fh.write(_row("M2", "C", "rugged", NOW - 50))
    b.drain_once()
    assert b.lineage["creators"]["C"] == {"rugs": 1, "deaths": 2}

    calls = []

    def die():
        calls.append("cursors")
        raise _Killed("SIGKILL inside snapshot()")

    real_light = b.snapshot_light
    b.snapshot_light = lambda: (calls.append("lineage"), real_light())
    b._save_cursors = die
    try:
        b.snapshot()
    except _Killed:
        pass
    assert calls == ["lineage", "cursors"], (
        "snapshot() must write lineage before the cursor")
    on_disk = json.load(open(b.lineage_path))["creators"]["C"]
    assert on_disk == {"rugs": 1, "deaths": 2}, "lineage not saved before the kill"
    # the cursor is the OLDER of the two: M2 is re-read and the key dedupes
    b2 = Bridge(data, state)
    assert b2.drain_once() == 1
    assert b2.lineage["creators"]["C"] == {"rugs": 1, "deaths": 2}, (
        "the rug read before the kill must be counted exactly once")


def test_c2_snapshot_writes_are_atomic(tmp_path, monkeypatch):
    """A kill mid-write (os.replace never reached) leaves the previous
    lineage.json and bridge-cursor.json intact, never a torn file."""
    data, state, lp = _dirs(tmp_path)
    with open(lp, "w") as fh:
        fh.write(_row("M1", "C", "rugged", NOW - 100))
    b = Bridge(data, state)
    b.drain_once()
    b.snapshot()
    lineage_before = open(b.lineage_path).read()
    cursor_before = open(b.cursor_path).read()
    with open(lp, "a") as fh:
        fh.write(_row("M2", "D", "rugged", NOW - 50))
    b.drain_once()

    import v2.bridge as bridge_mod

    def no_replace(src, dst):
        raise _Killed(f"killed before replace {dst}")
    monkeypatch.setattr(bridge_mod.os, "replace", no_replace)
    try:
        b.snapshot()
    except _Killed:
        pass
    assert open(b.lineage_path).read() == lineage_before
    assert open(b.cursor_path).read() == cursor_before
    assert json.loads(lineage_before)["creators"] == {"C": {"rugs": 1, "deaths": 1}}
