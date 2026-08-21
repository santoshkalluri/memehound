"""Dashboard responsiveness: the fixes behind the 2026-07-11 lag hunt.

Measured on live data before the fixes, one `run.py top` tick cost ~2.3 s
against a 1 s cadence (screen updated every ~3.7 s):
  - diagnostics._dir_size walk           ~2180 ms  (covered in test_diagnostics)
  - daemon_pid via pgrep, 2x per tick      ~36 ms each
  - Trader() reparse of trader_state.json  ~20 ms, every tick + per keypress
  - recent_close_rows ledger re-read       ~12 ms every tick
These tests pin the caching behavior that removed the per-tick cost.
"""
import json
import os
from types import SimpleNamespace


def test_daemon_pid_reuses_verified_pid_without_pgrep(tmp_path, monkeypatch):
    from memehound import app as app_mod

    data = tmp_path / "data"
    data.mkdir()
    (data / "watch.pid").write_text("4242\n")
    monkeypatch.setattr(app_mod, "_pid_is_watch", lambda pid: pid == 4242)

    def no_pgrep(*_a, **_k):
        raise AssertionError("pgrep must not run while the pid is cached")

    monkeypatch.setattr("subprocess.run", no_pgrep)
    app_mod._daemon_pid_cache.clear()
    try:
        assert app_mod.daemon_pid(str(data)) == 4242
        # systemd case: no pid file at all — the cached pid still answers
        (data / "watch.pid").unlink()
        assert app_mod.daemon_pid(str(data)) == 4242
    finally:
        app_mod._daemon_pid_cache.clear()


def test_daemon_pid_drops_cached_pid_once_it_dies(tmp_path, monkeypatch):
    from memehound import app as app_mod

    data = tmp_path / "data"
    data.mkdir()
    (data / "watch.pid").write_text("4242\n")
    alive = {4242}
    monkeypatch.setattr(app_mod, "_pid_is_watch", lambda pid: pid in alive)
    monkeypatch.setattr(
        "subprocess.run",
        lambda *_a, **_k: SimpleNamespace(stdout="", returncode=1))
    app_mod._daemon_pid_cache.clear()
    try:
        assert app_mod.daemon_pid(str(data)) == 4242
        (data / "watch.pid").unlink()
        alive.clear()                      # daemon exits
        assert app_mod.daemon_pid(str(data)) is None
        assert str(data) not in app_mod._daemon_pid_cache
    finally:
        app_mod._daemon_pid_cache.clear()


def test_passive_trader_cache_rebuilds_only_on_file_change(cfg):
    from memehound.app import _PassiveTraderCache

    data = cfg.data_dir
    os.makedirs(data, exist_ok=True)
    cache = _PassiveTraderCache(cfg, data)

    t1 = cache.get()
    assert cache.get() is t1               # nothing changed on disk

    with open(os.path.join(data, "trader_state.json"), "w",
              encoding="utf-8") as f:
        json.dump({"positions": {}, "closed": [],
                   "equity": [[1.0, 2.0]]}, f)

    t2 = cache.get()
    assert t2 is not t1                    # daemon wrote state → rebuilt
    assert t2.equity == [[1.0, 2.0]]       # fresh parse sees the new file
    assert cache.get() is t2               # and is cached again


def test_passive_trader_cache_never_reconciles_or_writes_daemon_state(cfg):
    """Regression: `top` must not become a second trader-state writer.

    An unresolved close is deliberately left for the watch daemon.  Loading
    that state for display must change neither the snapshot nor the intent.
    """
    from memehound.app import _PassiveTraderCache
    from memehound.models import Position

    data = cfg.data_dir
    os.makedirs(data, exist_ok=True)
    mint = "VIEWER-RACE"
    pos = Position(mint=mint, symbol="RACE", entry_price=1.0, qty=10.0,
                   sol_in=0.1, usd_in=10.0, opened=1.0, reason="test")
    state_path = os.path.join(data, "trader_state.json")
    intent_path = os.path.join(data, "close-intents.jsonl")
    ledger_path = os.path.join(data, "ledger.jsonl")
    with open(state_path, "w", encoding="utf-8") as fh:
        json.dump({"positions": {mint: pos.as_dict()}, "closed": []}, fh)
    with open(intent_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": "close-1", "mint": mint, "t": 2.0})
                 + "\n")
    with open(ledger_path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"kind": "close", "close_id": "close-1",
                             "mint": mint, "symbol": "RACE",
                             "fraction": 1.0, "price": 2.0,
                             "pnl_usd": 10.0, "t": 2.0,
                             "reason": "test-close"}) + "\n")
    with open(state_path, "rb") as fh:
        state_before = fh.read()
    with open(intent_path, "rb") as fh:
        intent_before = fh.read()

    shown = _PassiveTraderCache(cfg, data).get()

    assert shown.persist is False
    assert mint in shown.positions
    with open(state_path, "rb") as fh:
        assert fh.read() == state_before
    with open(intent_path, "rb") as fh:
        assert fh.read() == intent_before


def test_top_keyboard_pending_sees_input_without_consuming_it():
    from memehound.app import _TopKeyboard

    kb = _TopKeyboard()
    assert kb.pending() is False           # no tty attached → never pending

    r, w = os.pipe()
    try:
        kb.fd = r
        assert kb.pending() is False
        os.write(w, b"2")
        assert kb.pending() is True
        assert kb.read_key() == "2"        # pending() consumed nothing
        assert kb.pending() is False
    finally:
        kb.fd = None
        os.close(r)
        os.close(w)
