"""Audit 2026-09-21 finding 3 (first written up 2026-08-10, v2books
finding 12): a bridge restart replays launches.jsonl rows already counted
in lineage.json (lineage saved every 60s, the read cursor only every
900s), and the += counters inflated rugs/deaths — mints got a permanent
block for a rug their creator or funder never earned. Drives the real
Bridge on temp dirs."""
import json
import os
import signal
import subprocess
import sys
import time

from v2.bridge import Bridge, CREATOR_DEATHS_BLOCK, FUNDER_RUGS_BLOCK

T0 = time.time() - 3600


def _launch(mint, creator, funder, outcome, dt):
    return json.dumps({"mint": mint, "creator": creator, "funder": funder,
                       "outcome": outcome, "t": T0 + dt})


def _setup(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    rows = [_launch("L1", "C1", "FUND", "rugged", 1),   # funder: 1 rug
            _launch("L2", "C2", None, "faded", 2),      # creator C2: 1 death
            _launch("L3", "C2", None, "faded", 3)]      # creator C2: 2 deaths
    (data / "launches.jsonl").write_text("\n".join(rows) + "\n")
    return data, tmp_path / "state"


def test_restart_replay_does_not_inflate_lineage(tmp_path):
    assert FUNDER_RUGS_BLOCK >= 2 and CREATOR_DEATHS_BLOCK >= 3
    data, state = _setup(tmp_path)
    b1 = Bridge(str(data), str(state))
    b1.drain_once()
    b1.snapshot_light()          # the 60s cadence: lineage.json, NOT the cursor
    assert not os.path.exists(state / "bridge-cursor.json")
    assert b1.lineage["funders"]["FUND"] == 1
    assert b1.lineage["creators"]["C2"]["deaths"] == 2

    # process dies without a final snapshot; new process replays the file
    b2 = Bridge(str(data), str(state))
    b2.drain_once()
    assert b2.lineage["funders"]["FUND"] == 1, "restart double-counted rugs"
    assert b2.lineage["creators"]["C1"]["rugs"] == 1
    assert b2.lineage["creators"]["C2"]["deaths"] == 2

    # a NEW launch by that funder / creator arrives: must not be blocked
    with open(data / "launches.jsonl", "a") as fh:
        fh.write(_launch("L4", "C9", "FUND", None, 10) + "\n")
        fh.write(_launch("L5", "C2", None, None, 11) + "\n")
    b2.drain_once()
    assert "L4" not in b2.blocked_map()
    assert "L5" not in b2.blocked_map()


def test_second_restart_and_new_outcomes_still_count_once(tmp_path):
    data, state = _setup(tmp_path)
    b1 = Bridge(str(data), str(state))
    b1.drain_once()
    b1.snapshot_light()
    b2 = Bridge(str(data), str(state))
    b2.drain_once()
    b2.snapshot_light()
    # a genuinely new outcome for the same funder counts
    with open(data / "launches.jsonl", "a") as fh:
        fh.write(_launch("L6", "C3", "FUND", "rugged", 12) + "\n")
    b2.drain_once()
    b2.snapshot_light()
    b3 = Bridge(str(data), str(state))
    b3.drain_once()
    assert b3.lineage["funders"]["FUND"] == 2
    assert b3.lineage["creators"]["C3"]["rugs"] == 1


def test_sigterm_snapshots_cursor_before_exit(tmp_path):
    """The unit stops the bridge with KillSignal=15: the process must save
    its cursor (with the book) before it exits, so a deploy restart does
    not replay the last 15 minutes of launches."""
    data, state = _setup(tmp_path)
    Bridge(str(data), str(state))             # state dir exists
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    proc = subprocess.Popen(
        [sys.executable, "-m", "v2.bridge", "--data", str(data),
         "--state", str(state), "--interval", "0.05"],
        cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(
                state / "lineage.json"):
            time.sleep(0.05)
        time.sleep(0.3)                       # let the drain run
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert os.path.exists(state / "bridge-cursor.json"), (
        "bridge exited on SIGTERM without saving its cursor")
    b2 = Bridge(str(data), str(state))
    assert b2.drain_once() == 0               # nothing replays after a clean stop
    assert b2.lineage["funders"]["FUND"] == 1
