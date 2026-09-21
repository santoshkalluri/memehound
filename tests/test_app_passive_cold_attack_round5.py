"""Cold attack round 4 → build round 5 (2026-09-21, record L §C1-F):

F4.1 `passive` was decided from the process table ONCE, at App
construction, for every command but `watch`. memehound.service restarts
15 s after a crash, so a viewer built in that window (`brief` from the
autopsy timer, `report`, the operator's `status`/`top` during exactly
such an incident) was a full writer for life: cursor store attached to
wallet-cursors.json (row W forgotten and flushed), audit rows into
decisions.jsonl + memehound.db with retention armed. Pure viewers are
passive unconditionally now; scan/scout/grade (writers when they run
alone) take the systemd unit's state as a second witness.

F4.2 gmgn_cache had no read-only flag and a _ROOT-absolute STATE_PATH:
a passive check/scan with the network up flushed its stale snapshot over
the daemon's real gmgn-rug-cache.json.

F4.3 cohort.ensure_marker ran for a passive App (marker = the cohort
study's verdict clock).

Modelled on f4_1_passive_race.py and f4_2_gmgn_cache_passive_write.py."""
import json
import os
import time

from memehound import app as app_mod
from memehound import cohort, gmgn_cache, walletcache

W_OLD, W_NEW = "W" * 44, "X" * 44
DAEMON_FILES = ("wallet-cursors.json", "decisions.jsonl", "memehound.db",
                "plan-deploy-marker.json", "gmgn-rug-cache.json")


def _arm(cfg):
    cfg._d.setdefault("recovery", {})["wallet_cursor_persist"] = True
    cfg._d.setdefault("audit", {}).update({
        "enabled": True, "db_enabled": True, "db_retention_enabled": True,
        "db_retention_max_rows": 1000})
    cfg._d.setdefault("event_bus", {}).update({
        "enabled": True, "raw_archive_enabled": False, "flush_interval_s": 0.05})
    cfg._d.setdefault("scout", {})["cohort_tagging"] = True
    cfg._d.setdefault("gmgn", {}).update({"rug_cache_enabled": True,
                                          "rug_cache_ttl_h": 168})


def _seed(cfg):
    data = cfg.data_dir
    os.makedirs(data, exist_ok=True)
    now = time.time()
    json.dump({W_OLD: {"label": "roster"}, W_NEW: {"label": "roster"}},
              open(os.path.join(data, "tracked.json"), "w"))
    json.dump({"v": 1, "wallets": {
        W_OLD: {"sig": "old-sig", "block_time": now - 8 * 3600, "generation": 1,
                "updated_at": now - 7 * 3600, "recent": [], "owed": ["owed-1"]},
        W_NEW: {"sig": "new-sig", "block_time": now - 60, "generation": 1,
                "updated_at": now - 60, "recent": ["r1"], "owed": []}}},
              open(os.path.join(data, "wallet-cursors.json"), "w"))
    open(os.path.join(data, "decisions.jsonl"), "w").write(
        '{"t": 1, "stage": "daemon", "action": "row"}\n')
    json.dump({"mints": {"A": [0.1, 1.0]}, "creators": {}},
              open(os.path.join(data, "gmgn-rug-cache.json"), "w"))


def _snap(cfg):
    out = {}
    for n in DAEMON_FILES:
        p = os.path.join(cfg.data_dir, n)
        out[n] = open(p, "rb").read() if os.path.exists(p) else None
    return out


def _restart_window(monkeypatch):
    """No daemon in the process table — 15 s after every crash."""
    app_mod._daemon_pid_cache.clear()
    monkeypatch.setattr(app_mod, "daemon_pid", lambda _d: None)


def _build(cfg, passive):
    app = app_mod.App(cfg, passive=passive)
    try:
        app.audit.flush()
        time.sleep(0.3)
    finally:
        app.audit.close()
    return app


# ---------------------------------------------------------------- F4.1

def test_f4_1_every_pure_viewer_is_passive_whatever_the_process_table_says(
        monkeypatch):
    monkeypatch.setattr(app_mod, "_daemon_unit_state", lambda: "inactive")
    assert app_mod.passive_for_command("watch") is False
    for cmd in ("check", "wallet", "report", "brief", "hold", "status",
                "trade-watchdog", "top"):
        assert app_mod.passive_for_command(cmd) is True, cmd
    # writers-when-alone: the App decides (process table, or the unit)
    for cmd in ("scan", "scout", "grade"):
        assert app_mod.passive_for_command(cmd) is None, cmd
    # the unit's crash window (auto-restart) means it owns the data dir
    for state in ("activating", "active", "deactivating", "reloading"):
        monkeypatch.setattr(app_mod, "_daemon_unit_state", lambda s=state: s)
        assert app_mod.daemon_unit_owns_data_dir() is True, state
    for state in ("inactive", "failed", "unknown", ""):
        monkeypatch.setattr(app_mod, "_daemon_unit_state", lambda s=state: s)
        assert app_mod.daemon_unit_owns_data_dir() is False, state
    # the twelve subcommands of run.py that the passive tracer drives:
    # eleven build an App (above); `pulse` builds none by construction
    assert app_mod.passive_for_command("pulse") is None


def test_f4_1_a_viewer_built_in_the_restart_window_writes_no_daemon_file(
        cfg, monkeypatch):
    _arm(cfg)
    _seed(cfg)
    _restart_window(monkeypatch)
    before = _snap(cfg)
    app = _build(cfg, passive=app_mod.passive_for_command("status"))
    assert app.passive is True
    assert app.tracker.cursor_store is None
    assert app.audit.path.endswith("decisions-passive.jsonl")
    assert app.audit.db_enabled is False
    assert walletcache.READ_ONLY is True and gmgn_cache.READ_ONLY is True
    changed = sorted(n for n in before if before[n] != _snap(cfg)[n])
    assert changed == [], f"a viewer in the restart window rewrote {changed}"
    rows = json.load(open(os.path.join(cfg.data_dir, "wallet-cursors.json")))
    assert set(rows["wallets"]) == {W_OLD, W_NEW}


def test_f4_1_passive_none_in_the_restart_window_asks_the_unit(
        cfg, monkeypatch):
    """The exact shape the attacker showed: App(passive=None) with no
    daemon in the table. The unit is auto-restarting: a viewer, nothing
    written. The unit is inactive (the operator stopped it): a writer,
    as scan/scout/grade must be when they run alone."""
    _arm(cfg)
    _seed(cfg)
    _restart_window(monkeypatch)
    monkeypatch.setattr(app_mod, "_daemon_unit_state", lambda: "activating")
    before = _snap(cfg)
    app = _build(cfg, passive=None)
    assert app.passive is True
    changed = sorted(n for n in before if before[n] != _snap(cfg)[n])
    assert changed == [], f"a viewer in the restart window rewrote {changed}"
    monkeypatch.setattr(app_mod, "_daemon_unit_state", lambda: "inactive")
    monkeypatch.setattr(walletcache, "READ_ONLY", False)
    monkeypatch.setattr(gmgn_cache, "READ_ONLY", False)
    alone = _build(cfg, passive=None)
    assert alone.passive is False
    changed = sorted(n for n in before if before[n] != _snap(cfg)[n])
    assert "wallet-cursors.json" in changed


# ---------------------------------------------------------------- F4.3

def test_f4_3_a_passive_app_never_writes_the_cohort_marker(cfg, monkeypatch):
    _arm(cfg)
    _seed(cfg)
    marker = os.path.join(cfg.data_dir, "plan-deploy-marker.json")
    assert not os.path.exists(marker)
    app_mod._daemon_pid_cache.clear()
    monkeypatch.setattr(app_mod, "daemon_pid", lambda _d: 4242)
    app = _build(cfg, passive=None)
    assert app.passive is True
    assert not os.path.exists(marker), "a viewer wrote the verdict clock"
    assert cohort.read_marker(cfg) is None
    # the daemon still writes it once
    daemon = _build(cfg, passive=False)
    assert daemon.passive is False
    assert cohort.read_marker(cfg) is not None


# ---------------------------------------------------------------- F4.2

def test_f4_2_read_only_gmgn_cache_never_flushes_over_the_daemons_file(
        tmp_path, monkeypatch):
    path = str(tmp_path / "gmgn-rug-cache.json")
    monkeypatch.setattr(gmgn_cache, "STATE_PATH", path)
    json.dump({"mints": {"A": [0.1, 1.0]}, "creators": {}}, open(path, "w"))
    gmgn_cache.configure(True, 168, read_only=True)      # what a passive App sets
    assert gmgn_cache.lookup_bad("A") is None            # the viewer loads its snapshot
    json.dump({"mints": {"A": [0.1, 1.0], "B": [0.9, 2.0]}, "creators": {}},
              open(path, "w"))                           # the daemon learned B
    gmgn_cache.note("C", 0.5)                            # one GMGN fetch in the viewer
    gmgn_cache.flush()
    now = json.load(open(path))
    assert "B" in now["mints"] and "C" not in now["mints"], (
        "the viewer's flush erased what the daemon learned")
    # the viewer still remembers C for its own verdicts (RAM)
    assert gmgn_cache.lookup_bad("C")[0] == 0.5
    # the daemon's own process keeps flushing
    gmgn_cache.configure(True, 168, read_only=False)
    gmgn_cache.note("D", 0.7)
    gmgn_cache.flush()
    assert "D" in json.load(open(path))["mints"]
    # the belt: a process that flipped the wallet cache read-only (only a
    # passive App does) is a viewer for this module too, even when nobody
    # told the module itself — the attacker's script's exact shape
    monkeypatch.setattr(walletcache, "READ_ONLY", True)
    gmgn_cache.note("E", 0.8)
    gmgn_cache.flush()
    assert "E" not in json.load(open(path))["mints"]


def test_f4_2_cache_paths_follow_the_data_dir(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMEHOUND_GMGN_CACHE_PATH", raising=False)
    monkeypatch.delenv("MEMEHOUND_AG_DRAIN_PATH", raising=False)
    d = str(tmp_path / "data")
    gmgn_cache.configure(True, 168, data_dir=d)
    assert gmgn_cache.STATE_PATH == os.path.join(d, "gmgn-rug-cache.json")
    assert gmgn_cache.AG_STATE_PATH == os.path.join(d, "ag-drain-cache.json")
    assert gmgn_cache.DATA_DIR == d
    assert gmgn_cache._state is None                     # re-read from the right file
    monkeypatch.setenv("MEMEHOUND_GMGN_CACHE_PATH", str(tmp_path / "env.json"))
    gmgn_cache.configure(True, 168, data_dir=d)
    assert gmgn_cache.STATE_PATH == str(tmp_path / "env.json")  # env still wins


def test_f4_2_passive_app_points_the_cache_under_its_data_dir_read_only(
        cfg, monkeypatch):
    _arm(cfg)
    _seed(cfg)
    monkeypatch.delenv("MEMEHOUND_GMGN_CACHE_PATH", raising=False)
    app_mod._daemon_pid_cache.clear()
    monkeypatch.setattr(app_mod, "daemon_pid", lambda _d: 4242)
    before = _snap(cfg)
    app = _build(cfg, passive=True)
    assert app.passive is True
    assert gmgn_cache.STATE_PATH == os.path.join(cfg.data_dir, "gmgn-rug-cache.json")
    assert gmgn_cache.READ_ONLY is True and gmgn_cache.ENABLED is True
    gmgn_cache.note("C", 0.5)                            # sources.py after a GMGN fetch
    gmgn_cache.flush()
    assert _snap(cfg)["gmgn-rug-cache.json"] == before["gmgn-rug-cache.json"]
    # make_passive() (scan/check/scout beside a daemon) flips it too
    monkeypatch.setattr(gmgn_cache, "READ_ONLY", False)
    app.make_passive()
    assert gmgn_cache.READ_ONLY is True
