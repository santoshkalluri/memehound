"""Cold attack round 3 (2026-09-21, record H §C1-F): a passive command
(`run.py check/grade/scout` beside the daemon) rewrote daemon-owned
files. F-1: App.__init__ -> refresh_watch_tier() exported watch-tier.json
and gmgn-watch-wallets.txt for every App; Store.save rewrote tracked.json /
sensors.json / slow-tracked.json from the passive snapshot; a passive
`grade` wrote graded.json / graded-history.jsonl. F-2: the passive Rpc
persisted rpc-calls-today.json at 200-call boundaries from a stale day
count (restart refunded 999 of 2,400 calls). Item 11: gmgn-spent.json is a
whole-file rewrite from a per-process snapshot (no lock, no merge), so a
passive `check` rolled the daemon's GMGN count back; jupiter-spent-v2.json
is locked + merge-on-flush and holds.

Drives the real App/Store/Rpc/gmgn_meter/jupiter_meter on a tmp data dir;
the daemon is simulated the way round 2 did it (pid file + _pid_is_watch)."""
import asyncio
import json
import os
import time

from memehound import app as app_mod
from memehound import gmgn_meter, jupiter_meter
from memehound.rpc import Rpc

DAEMON_FILES = ("watch-tier.json", "gmgn-watch-wallets.txt", "tracked.json",
                "sensors.json", "slow-tracked.json", "graded.json",
                "graded-history.jsonl", "rpc-calls-today.json")


def _daemon_runs(cfg, monkeypatch):
    """What daemon_pid() sees beside a live daemon (round-2 pattern)."""
    os.makedirs(cfg.data_dir, exist_ok=True)
    open(os.path.join(cfg.data_dir, "watch.pid"), "w").write("4242\n")
    monkeypatch.setattr(app_mod, "_pid_is_watch", lambda pid: pid == 4242)
    app_mod._daemon_pid_cache.clear()


def _seed(cfg):
    """A daemon's book: one roster wallet, one graded wallet good enough
    for a watch seat, an older watch-tier export naming a different
    wallet — so a recompute would change every export."""
    d = cfg.data_dir
    os.makedirs(d, exist_ok=True)
    cfg._d.setdefault("tracker", {})["watch_tier_max"] = 5
    cfg._d["rpc_day_call_budget"] = 210000
    now = time.time()
    files = {
        "tracked.json": {"W_ROSTER": {"net_sol": 9.0, "closed_trades": 12,
                                      "at": now, "label": "roster"}},
        "sensors.json": {},
        "slow-tracked.json": {},
        "graded.json": {"W_GRADED": {"net_sol": 5.0, "closed_trades": 10,
                                     "at": now, "passed": False}},
        "watch-tier.json": {"ts": 1.0, "watch": ["W_OLD"]},
        "rpc-calls-today.json": {"day": time.gmtime().tm_yday,
                                 "calls": 1000},
    }
    for name, payload in files.items():
        with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
    open(os.path.join(d, "gmgn-watch-wallets.txt"), "w").write("W_OLD\n")
    open(os.path.join(d, "graded-history.jsonl"), "w").write(
        '{"t": 1.0, "ev": "grade", "wallet": "W_GRADED"}\n')


def _bytes(cfg):
    out = {}
    for name in DAEMON_FILES:
        p = os.path.join(cfg.data_dir, name)
        out[name] = open(p, "rb").read() if os.path.exists(p) else None
    return out


def _changed(before, after):
    return sorted(n for n in before if before[n] != after[n])


# ---------------------------------------------------------------- F-1

def test_passive_app_never_rewrites_daemon_exports_or_rosters(cfg, monkeypatch):
    _seed(cfg)
    _daemon_runs(cfg, monkeypatch)
    before = _bytes(cfg)
    app = app_mod.App(cfg)
    try:
        assert app.passive is True
        assert _changed(before, _bytes(cfg)) == [], \
            "App() beside the daemon rewrote daemon files"
        app.refresh_watch_tier()                 # what scout/ear paths call
        assert _changed(before, _bytes(cfg)) == [], \
            "passive refresh_watch_tier() exported the watch tier"
        # what every grading path does after a verdict
        app.store.wallets["W_PASSIVE"] = {"net_sol": 1.0, "at": time.time()}
        app.store.graded["W_PASSIVE"] = {"net_sol": 1.0, "at": time.time()}
        app.store.history({"ev": "grade", "wallet": "W_PASSIVE"})
        app.store.save()
        assert _changed(before, _bytes(cfg)) == [], \
            "passive Store.save()/history() rewrote the daemon's book"
        # the passive process still computes the tier in RAM for its
        # own view — it just publishes nothing
        assert "W_GRADED" in app.watch_wallets
    finally:
        app.audit.close()


def test_daemon_app_still_publishes_the_watch_tier(cfg, monkeypatch):
    """The gate is passive-only: the daemon remains the export owner."""
    _seed(cfg)
    _daemon_runs(cfg, monkeypatch)            # table says so; flock made
    app = app_mod.App(cfg, passive=False)     # us the daemon anyway
    try:
        assert app.passive is False
        wt = json.load(open(os.path.join(cfg.data_dir, "watch-tier.json")))
        assert wt["watch"] == ["W_GRADED"]
        exported = open(os.path.join(
            cfg.data_dir, "gmgn-watch-wallets.txt")).read()
        assert "W_GRADED" in exported
        app.store.save()
        assert "W_ROSTER" in json.load(open(os.path.join(
            cfg.data_dir, "tracked.json")))
    finally:
        app.audit.close()


def test_passive_grade_refuses_before_touching_the_book(cfg, monkeypatch):
    _seed(cfg)
    _daemon_runs(cfg, monkeypatch)
    wallets = os.path.join(cfg.data_dir, "..", "wallets.txt")
    open(wallets, "w").write("W_IMPORT\n")

    async def never(*_a, **_k):
        raise AssertionError("passive grade reached grade_wallets()")
    monkeypatch.setattr(app_mod, "grade_wallets", never)
    before = _bytes(cfg)
    app = app_mod.App(cfg)
    try:
        assert app.passive is True
        rc = asyncio.run(app_mod.cmd_grade(app, wallets))
        assert rc not in (None, 0), "passive grade did not refuse"
        assert _changed(before, _bytes(cfg)) == []
    finally:
        app.audit.close()


def test_passive_grade_exits_non_zero_from_main(cfg, monkeypatch, tmp_path):
    """The CLI shape: `run.py grade wallets.txt` beside the daemon."""
    _seed(cfg)
    _daemon_runs(cfg, monkeypatch)
    yaml = tmp_path / "config.yaml"
    yaml.write_text(f"data_dir: {cfg.data_dir}\n"
                    f"tracker:\n  watch_tier_max: 5\n")
    wallets = tmp_path / "wallets.txt"
    wallets.write_text("W_IMPORT\n")

    async def never(*_a, **_k):
        raise AssertionError("passive grade reached grade_wallets()")
    monkeypatch.setattr(app_mod, "grade_wallets", never)
    before = _bytes(cfg)
    status = app_mod.main(["--config", str(yaml), "grade", str(wallets)])
    assert status not in (None, 0), f"main returned {status!r}"
    assert _changed(before, _bytes(cfg)) == []


# ---------------------------------------------------------------- F-2

def _drive(rpc, n):
    for _ in range(n):
        rpc._budgeted_url()


def _calls(path):
    return json.load(open(path))["calls"]


def test_passive_app_rpc_never_rewrites_the_daemons_budget_file(cfg, monkeypatch):
    """f2_2 with the passive Rpc built the way App builds it."""
    _seed(cfg)
    _daemon_runs(cfg, monkeypatch)
    app = app_mod.App(cfg)
    try:
        assert app.passive is True
        assert getattr(app.rpc, "read_only", False) is True, \
            "passive App's Rpc still persists rpc-calls-today.json"
        path = os.path.join(cfg.data_dir, "rpc-calls-today.json")
        assert app.rpc.persist_path == path      # still READS the budget
        os.remove(path)
        daemon = Rpc("https://primary.example/x",
                     fallback_url="https://fallback.example/x",
                     day_call_budget=210000, persist_path=path)
        passive = app.rpc
        _drive(daemon, 1000)
        assert _calls(path) == 1000
        _drive(passive, 200)
        _drive(daemon, 1000)
        _drive(passive, 200)
        assert _calls(path) == daemon._day_calls == 2000, \
            f"file says {_calls(path)}, daemon in RAM {daemon._day_calls}"
        restarted = Rpc("https://primary.example/x",
                        fallback_url="https://fallback.example/x",
                        day_call_budget=210000, persist_path=path)
        restarted._budgeted_url()
        assert restarted._day_calls == daemon._day_calls + 1   # no refund
        # the passive process loaded the daemon's count and respects it
        assert passive._day_calls >= 1000 + 400
    finally:
        app.audit.close()


def test_rpc_read_only_loads_but_never_persists(tmp_path):
    path = str(tmp_path / "rpc-calls-today.json")
    mk = lambda **kw: Rpc("https://p", fallback_url="https://fb",   # noqa: E731
                          day_call_budget=1000, persist_path=path, **kw)
    daemon = mk()
    _drive(daemon, 400)
    viewer = mk(read_only=True)
    _drive(viewer, 300)                       # crosses two 200 boundaries
    assert viewer._day_calls == 700           # loaded 400 + its own 300
    assert _calls(path) == 400                # untouched by the viewer
    _drive(daemon, 200)
    assert _calls(path) == 600
    viewer._persist_calls()                   # even a direct call is inert
    assert _calls(path) == 600


# ---------------------------------------------------------------- item 11

def _today():
    return time.gmtime().tm_yday


def test_passive_app_never_rewrites_the_daemons_gmgn_meter(cfg, monkeypatch):
    """gmgn_meter loads the file once, then rewrites the WHOLE file from its
    own snapshot at every flush (no lock, no merge) — the F-2 shape."""
    monkeypatch.setattr(gmgn_meter, "READ_ONLY_PATH", None, raising=False)
    path = gmgn_meter.STATE_PATH               # conftest: a tmp file
    json.dump({"day": _today(), "calls": 500, "weight": 500,
               "outcomes": {"ok": 500}}, open(path, "w"))
    _seed(cfg)
    _daemon_runs(cfg, monkeypatch)
    app = app_mod.App(cfg)
    try:
        assert app.passive is True
        # may_flush=False = the semaphore-held path: the write happens at
        # the next flush, after the daemon has moved the file on
        gmgn_meter.record(["token", "security"], "ok", 1,
                          may_flush=False)                # loads 500 -> 501
        json.dump({"day": _today(), "calls": 700, "weight": 700,
                   "outcomes": {"ok": 700}}, open(path, "w"))   # the daemon
        gmgn_meter.flush()
        assert json.load(open(path))["calls"] == 700, \
            "passive process rolled the daemon's GMGN count back"
        assert gmgn_meter.snapshot()["calls"] == 501   # its own view is fine
    finally:
        app.audit.close()


def test_daemon_gmgn_meter_still_persists(cfg, monkeypatch):
    monkeypatch.setattr(gmgn_meter, "READ_ONLY_PATH", None, raising=False)
    path = gmgn_meter.STATE_PATH
    _seed(cfg)
    app = app_mod.App(cfg, passive=False)
    try:
        gmgn_meter.record(["token", "security"], "ok", 1)
        gmgn_meter.flush()
        assert json.load(open(path))["calls"] == 1
    finally:
        app.audit.close()


def test_jupiter_meter_merges_a_passive_delta_into_the_daemons_total():
    """Evidence for the LEAVE verdict: locked + merge-on-flush, so a passive
    delta lands on top of whatever the daemon wrote meanwhile."""
    path = jupiter_meter.STATE_PATH            # conftest: a tmp file
    json.dump({"day": _today(), "calls": 500, "outcomes": {"ok": 500},
               "purposes": {"price": {"calls": 500, "ok": 500}}},
              open(path, "w"))
    jupiter_meter._ensure_owner()
    jupiter_meter._last_flush = time.monotonic()   # routine flush throttled
    jupiter_meter.record("price", "ok")        # delta = 1, still pending
    json.dump({"day": _today(), "calls": 700, "outcomes": {"ok": 700},
               "purposes": {"price": {"calls": 700, "ok": 700}}},
              open(path, "w"))                 # the daemon
    jupiter_meter.flush()                      # forced: lock, reload, add
    assert json.load(open(path))["calls"] == 701


# ------------------------------------------- F-1 residual: spare-key pool

def test_passive_app_never_claims_spare_keys_or_persists_rung_meters(
        cfg, monkeypatch):
    """A passive `scout` with grade.spare_keys > 0 still reached
    revalpool.for_cfg: it re-labelled keys in the daemon's
    rpc-keyring.json (read-modify-write) and built rationed Rpc rungs that
    persist reval-spare-<key>-spent.json — the F-2 clobber on the per-key
    files. Beside a daemon the pool must not exist at all."""
    from memehound import revalpool
    _seed(cfg)
    cfg._d.setdefault("grade", {})["spare_keys"] = 1
    keyring = os.path.join(cfg.data_dir, "rpc-keyring.json")
    with open(keyring, "w", encoding="utf-8") as fh:
        json.dump({"keys": {"spare1": {"provider": "helius", "key": "K1",
                                       "status": "alive-helius",
                                       "assigned_to": None}}}, fh)
    before = open(keyring, "rb").read()
    monkeypatch.setattr(revalpool, "_pool", None)
    monkeypatch.setattr(revalpool, "_pool_key", None)
    _daemon_runs(cfg, monkeypatch)
    app = app_mod.App(cfg)
    try:
        assert app.passive is True
        pool = revalpool.for_cfg(cfg)
        assert pool is None, "passive process built a spare-key pool"
        assert open(keyring, "rb").read() == before, \
            "passive process re-labelled keys in the daemon's rpc-keyring.json"
        for name, rung in (pool.rungs if pool else []):
            assert rung.persist_path is None
        assert not [f for f in os.listdir(cfg.data_dir)
                    if f.startswith("reval-spare-")]
    finally:
        app.audit.close()
    # the daemon's own process still claims (control)
    monkeypatch.setattr(revalpool, "_pool", None)
    monkeypatch.setattr(revalpool, "_pool_key", None)
    monkeypatch.setattr(revalpool, "READ_ONLY", False, raising=False)
    pool = revalpool.for_cfg(cfg)
    assert pool is not None and len(pool.rungs) == 1
    assert json.load(open(keyring))["keys"]["spare1"]["assigned_to"] == "reval-pool"
