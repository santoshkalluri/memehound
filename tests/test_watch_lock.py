import os
from types import SimpleNamespace

import pytest

from memehound import app as app_mod
from memehound.app import acquire_watch_lock, build_parser


def test_second_instance_refused(tmp_path):
    fd = acquire_watch_lock(str(tmp_path))
    try:
        with pytest.raises(SystemExit, match="refusing to double-trade"):
            acquire_watch_lock(str(tmp_path))
    finally:
        os.close(fd)


def test_lock_reacquirable_after_release(tmp_path):
    fd = acquire_watch_lock(str(tmp_path))
    os.close(fd)
    fd2 = acquire_watch_lock(str(tmp_path))
    os.close(fd2)


def test_lock_file_records_pid(tmp_path):
    fd = acquire_watch_lock(str(tmp_path))
    try:
        with open(tmp_path / "watch.lock", encoding="utf-8") as f:
            assert int(f.read().strip()) == os.getpid()
    finally:
        os.close(fd)


def test_live_state_maintenance_commands_are_explicitly_confirmed():
    init = build_parser().parse_args([
        "live-state-init", "--wallet", "WALLET", "--yes"])
    acknowledge = build_parser().parse_args([
        "state-acknowledge", "--yes"])

    assert init.wallet == "WALLET" and init.yes is True
    assert acknowledge.yes is True


def test_watch_main_acquires_lock_before_app_construction(tmp_path,
                                                          monkeypatch):
    events = []
    cfg = SimpleNamespace(data_dir=str(tmp_path))

    class FakeAudit:
        def close(self):
            events.append("audit-close")

    class FakeApp:
        def __init__(self, received, **_kwargs):
            assert received is cfg
            assert events == ["lock"]
            events.append("app")
            self.audit = FakeAudit()

        async def watch(self, _minutes):
            events.append("watch")

    async def close_http():
        events.append("http-close")

    def acquire(_data_dir):
        events.append("lock")
        return os.open(os.devnull, os.O_RDONLY)

    monkeypatch.setattr(app_mod.config, "load", lambda _path: cfg)
    monkeypatch.setattr(app_mod, "acquire_watch_lock", acquire)
    monkeypatch.setattr(app_mod, "App", FakeApp)
    monkeypatch.setattr(app_mod.HTTP, "close", close_http)

    app_mod.main(["--config", "unused", "watch", "--minutes", "0"])

    assert events[:3] == ["lock", "app", "watch"]


def test_live_state_init_lock_refusal_preserves_every_state_byte(
        tmp_path, monkeypatch):
    names = ("trader_state.json", "live-state-integrity.json",
             "live-state-recovery.json", "live-operations.jsonl")
    for index, name in enumerate(names):
        (tmp_path / name).write_bytes(f"original-{index}".encode())
    before = {name: (tmp_path / name).read_bytes() for name in names}
    cfg = SimpleNamespace(data_dir=str(tmp_path))
    monkeypatch.setattr(app_mod.config, "load", lambda _path: cfg)
    fd = acquire_watch_lock(str(tmp_path))
    try:
        with pytest.raises(SystemExit, match="refusing to double-trade"):
            app_mod.main(["--config", "unused", "live-state-init",
                          "--wallet", "WALLET", "--yes"])
    finally:
        os.close(fd)

    assert {name: (tmp_path / name).read_bytes() for name in names} == before


def test_watch_main_returns_in_process_without_os_exit(tmp_path,
                                                       monkeypatch):
    """main() must never end the interpreter itself: the bounded hard exit
    belongs to run.py (the real process entry). Before 2026-09-10 the
    in-process `watch --minutes 0` above killed pytest with exit 0 at ~92%,
    hiding every test collected after this file. os._exit is trapped so
    that regression fails loudly instead of silently ending the run."""
    cfg = SimpleNamespace(data_dir=str(tmp_path))

    class FakeAudit:
        def close(self):
            pass

    class FakeApp:
        def __init__(self, received, **_kwargs):
            self.audit = FakeAudit()

        async def watch(self, _minutes):
            return None

    async def close_http():
        pass

    def trapped_exit(code):
        raise AssertionError(f"main() called os._exit({code!r})")

    monkeypatch.setattr(app_mod.config, "load", lambda _path: cfg)
    monkeypatch.setattr(app_mod, "App", FakeApp)
    monkeypatch.setattr(app_mod.HTTP, "close", close_http)
    monkeypatch.setattr(os, "_exit", trapped_exit)

    result = app_mod.main(["--config", "unused", "watch", "--minutes", "0"])

    assert result is None or isinstance(result, int)
    assert app_mod.daemon_exit_pending() is True
    # the lock was released on the way out: a fresh acquire succeeds
    fd = acquire_watch_lock(str(tmp_path))
    os.close(fd)
