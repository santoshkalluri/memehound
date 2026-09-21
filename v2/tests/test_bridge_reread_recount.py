"""Cold attack 2026-09-21 (record F, C1): lineage idempotency keys are
pruned after LINEAGE_KEY_KEEP_S, but the file they guard spans months and
is re-read from offset 0 after a rotation/compaction the cursor cannot
follow or a lost bridge-cursor.json. Every (mint, outcome) older than the
key window was then counted a SECOND time — unearned funder/creator
blocks. Drives the real Bridge on temp dirs."""
import json
import os
import time

from v2.bridge import Bridge, FUNDER_RUGS_BLOCK, LINEAGE_KEY_KEEP_S

NOW = time.time()
OLD = NOW - 5 * 86400


def _launch(mint, creator, funder, outcome, t):
    return json.dumps({"t": t, "mint": mint, "creator": creator,
                       "funder": funder, "outcome": outcome}) + "\n"


def _compact(lp):
    """New inode, same rows: what an operator compaction leaves behind."""
    os.replace(lp, lp + ".compacted")
    with open(lp, "w") as fh, open(lp + ".compacted") as src:
        fh.write(src.read())


def test_reread_from_zero_never_recounts_rows_older_than_the_key_window(tmp_path, monkeypatch):
    """Rows are counted while fresh; days later the file is compacted (new
    inode) and the bridge re-reads it from zero. The clock is frozen at
    +3 days for the reread so the test does not wait for it."""
    import v2.bridge as bridge_mod
    assert FUNDER_RUGS_BLOCK == 2
    data = str(tmp_path / "data")
    os.makedirs(data)
    state = os.path.join(data, "v2")
    lp = os.path.join(data, "launches.jsonl")
    with open(lp, "w") as fh:
        fh.write(_launch("M1", "CREATOR_X", "FUNDER_F", "rugged", NOW - 3600))
        fh.write(_launch("M2", "CREATOR_Y", "FUNDER_G", "faded", NOW - 1800))
    b1 = Bridge(data, state)
    b1.drain_once()
    b1.snapshot()
    assert b1.lineage["funders"].get("FUNDER_F") == 1
    # two days pass: the light snapshot prunes the keys (as designed)
    for k in b1.lineage["counted"]:
        b1.lineage["counted"][k] -= LINEAGE_KEY_KEEP_S + 10
    b1.snapshot_light()
    assert json.load(open(b1.lineage_path))["counted"] == {}
    _compact(lp)
    later = NOW + 3 * 86400
    monkeypatch.setattr(bridge_mod.time, "time", lambda: later)
    b2 = Bridge(data, state)
    b2.drain_once()
    assert b2.lineage["funders"].get("FUNDER_F") == 1, (
        "a three-day-old rug was counted a second time")
    assert b2.lineage_stale_skipped == 2
    with open(lp, "a") as fh:
        fh.write(_launch("M3", "CREATOR_CLEAN", "FUNDER_F", None, later))
    b2.drain_once()
    assert b2.blocked_map().get("M3") is None, b2.blocked_map()


def test_fresh_rows_are_still_counted_once_and_replays_inside_the_window_dedupe(tmp_path):
    data = str(tmp_path / "data")
    os.makedirs(data)
    state = os.path.join(data, "v2")
    lp = os.path.join(data, "launches.jsonl")
    with open(lp, "w") as fh:
        fh.write(_launch("F1", "C1", "FUND", "rugged", NOW - 3600))
        fh.write(_launch("F2", "C2", "FUND", "rugged", NOW - 1800))
    b1 = Bridge(data, state)
    b1.drain_once()
    b1.snapshot_light()               # lineage, not the cursor
    assert b1.lineage["funders"]["FUND"] == 2
    b2 = Bridge(data, state)          # restart: replay from zero
    b2.drain_once()
    assert b2.lineage["funders"]["FUND"] == 2
    with open(lp, "a") as fh:
        fh.write(_launch("F3", "C3", "FUND", None, NOW))
    b2.drain_once()
    assert b2.blocked_map().get("F3") == "funder-backed-2-rugs"
