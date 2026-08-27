"""Feed health: file heartbeats -> up/stale/down, and the pulse panel."""
import os
import json
import time

from memehound import feedhealth
from memehound.feedhealth import (age_fmt, snapshot, source_rows,
                                  worst_state)


def _touch(path, age_s, now):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("x")
    os.utime(path, (now - age_s, now - age_s))


def test_states_follow_each_sources_own_cadence(tmp_path, monkeypatch):
    now = time.time()
    d = str(tmp_path)
    _touch(os.path.join(d, "watch.log"), 10, now)              # ok
    _touch(os.path.join(d, "radar.json"), 250, now)            # stale
    _touch(os.path.join(d, "launches.jsonl"), 3000, now)       # stale (lax)
    _touch(os.path.join(d, "v2", "tokenbook.jsonl"), 9999, now)  # down
    # collector path is absolute: point it into the sandbox
    monkeypatch.setattr(feedhealth, "_FILE_SOURCES", tuple(
        (n, os.path.join(d, "collect.jsonl") if os.path.isabs(p) else p,
         o, w) for n, p, o, w in feedhealth._FILE_SOURCES))
    by = {r["name"]: r for r in source_rows(d, now)}
    assert by["daemon"]["state"] == "ok"
    assert by["scan"]["state"] == "stale"
    assert by["outcomes"]["state"] == "stale"   # 50m quiet: lax clock
    assert by["v2-brdg"]["state"] == "down"
    assert by["collect"]["state"] == "down" and by["collect"]["age_s"] is None
    assert by["launch"]["state"] == "down"      # no 🚀 lines at all
    assert worst_state(list(by.values())) == "down"
    snap = snapshot(d, now)
    assert snap["worst"] == "down" and len(snap["sources"]) == 12


def test_launch_tape_reads_rocket_lines(tmp_path):
    now = time.time()
    d = str(tmp_path)
    lt = time.localtime(now - 30)
    stamp = time.strftime("%H:%M:%S", lt)
    with open(os.path.join(d, "watch.log"), "w") as fh:
        fh.write("08:00:00 plain line no rocket\n")
        fh.write(f"{stamp} 🚀 launch: PEPE dev buy 5.00 SOL (watching 3)\n")
    by = {r["name"]: r for r in source_rows(d, now)}
    assert by["launch"]["state"] == "ok"
    assert 25 <= by["launch"]["age_s"] <= 40


def test_all_fresh_is_all_green(tmp_path, monkeypatch):
    now = time.time()
    d = str(tmp_path)
    monkeypatch.setattr(feedhealth, "_FILE_SOURCES", tuple(
        (n, os.path.join(d, "collect.jsonl") if os.path.isabs(p) else p,
         o, w) for n, p, o, w in feedhealth._FILE_SOURCES))
    for name, path, _, _ in feedhealth._FILE_SOURCES:
        _touch(path if os.path.isabs(path) else os.path.join(d, path),
               1, now)
    stamp = time.strftime("%H:%M:%S", time.localtime(now - 5))
    with open(os.path.join(d, "watch.log"), "w") as fh:
        fh.write(f"{stamp} 🚀 launch: X dev buy 1.00 SOL (watching 1)\n")
    with open(os.path.join(d, "gmgn-spent.json"), "w") as fh:
        json.dump({"last_ok": now - 1}, fh)
    rows = source_rows(d, now)
    assert all(r["state"] == "ok" for r in rows)
    assert worst_state(rows) == "ok"


def test_listener_heartbeat_write_and_health(tmp_path):
    from memehound.cielo_telegram_listener import write_heartbeat
    import json
    hb = tmp_path / "cielo-listener-heartbeat.json"
    write_heartbeat(hb)
    assert "t" in json.loads(hb.read_text())
    by = {r["name"]: r for r in source_rows(str(tmp_path), time.time())}
    assert by["cielo"]["state"] == "ok"          # fresh heartbeat = alive
    write_heartbeat(tmp_path / "no" / "such" / "dir" / "x.json")  # no crash


def test_age_fmt():
    assert age_fmt(None) == "—"
    assert age_fmt(45) == "45s"
    assert age_fmt(240) == "4m"
    assert age_fmt(7200) == "2.0h"


def test_sources_panel_renders(tmp_path):
    from rich.console import Console
    from memehound.config import Section
    from memehound.pulse import _sources
    console = Console(width=44, record=True)
    cfg = Section({"data_dir": str(tmp_path)})   # v2 gate off: dim OFF row
    console.print(_sources(str(tmp_path), cfg))  # empty dir: all down
    out = console.export_text()
    assert "SOURCES" in out and "daemon" in out and "v2-brdg" in out
    assert "—" in out                            # missing files show no age
    assert "v2 gate: OFF" in out                 # the gate row is permanent


def test_x_collector_has_a_pulse_row():
    """An X collector once crash-looped 91 restarts with nobody told: its
    output jsonl is the heartbeat (pulse doctrine — mtime, no systemctl),
    so it must be in the roster. 2026-08-04: the row follows the LIVE
    collector — gmgn-x-direct's jsonl, not the retired CDP mirror (which
    sat 'down' for 3 days while the real feed flowed). Cadence stays lax
    enough for ~2-min rate-limit blocks not to read as trouble."""
    by = {n: (o, w) for n, _, o, w in feedhealth._FILE_SOURCES}
    assert "x-cdp" not in by                     # retired feed: row gone
    assert "x-direct" in by
    ok_s, warn_s = by["x-direct"]
    assert ok_s >= 300 and warn_s > ok_s
    path = next(p for n, p, _, _ in feedhealth._FILE_SOURCES
                if n == "x-direct")
    assert os.path.isabs(path) and path.endswith("gmgn_x_direct_prod.jsonl")
