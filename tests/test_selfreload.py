"""Viewer self-reload: mtime detection, debounce, and the top-only guard."""
import inspect
import os
import sys

import memehound.app as A
import memehound.selfreload as sr


# ---------------------------------------------------------------- pure logic

def test_changed_files_detects_bump_add_remove():
    base = {"a.py": 100.0, "b.py": 50.0}
    assert sr.changed_files(base, {"a.py": 100.0, "b.py": 50.0}) == []
    assert sr.changed_files(base, {"a.py": 101.0, "b.py": 50.0}) == ["a.py"]
    # file appeared / vanished both count as change
    assert sr.changed_files(base, {"a.py": 100.0}) == ["b.py"]
    assert sr.changed_files(base, {**base, "c.py": 7.0}) == ["c.py"]


def test_reload_due_debounce():
    base = {"a.py": 100.0}
    fresh = {"a.py": 200.0}
    assert not sr.reload_due(base, base, now=999.0)          # nothing changed
    assert not sr.reload_due(base, fresh, now=201.0)         # change only 1s old
    assert not sr.reload_due(base, fresh, now=202.9)         # still inside 3s
    assert sr.reload_due(base, fresh, now=203.0)             # settled
    # burst: two files, the NEWEST governs the debounce
    burst = {"a.py": 200.0, "b.py": 205.0}
    assert not sr.reload_due({"a.py": 1.0, "b.py": 1.0}, burst, now=206.0)
    assert sr.reload_due({"a.py": 1.0, "b.py": 1.0}, burst, now=208.0)


def test_reload_due_missing_file_never_settles():
    # a changed-but-missing file (rename mid-flight, -1.0 sentinel) holds
    # the reload: exec'ing into a half-deleted tree would crash the child
    base = {"a.py": 100.0}
    assert not sr.reload_due(base, {"a.py": -1.0}, now=99999.0)
    # once it comes back with a settled mtime, reload fires
    assert sr.reload_due(base, {"a.py": 200.0}, now=300.0)


def test_watcher_polls_debounces_and_rebaselines(tmp_path):
    f = tmp_path / "mod.py"
    f.write_text("x = 1\n")
    w = sr.SourceWatcher(files=[str(f)], poll=5.0, debounce=3.0,
                         monotonic=0.0)
    mt = os.path.getmtime(str(f))
    # inside the poll interval: never even stats
    assert not w.due(monotonic=4.9, wall=mt + 100)
    # unchanged file: due() False at poll time
    assert not w.due(monotonic=5.0, wall=mt + 100)
    # bump the file; next poll inside debounce -> holds
    f.write_text("x = 2\n")
    os.utime(str(f), (mt + 10, mt + 10))
    assert not w.due(monotonic=10.0, wall=mt + 11.0)
    # after the change sits 3s -> fires
    assert w.due(monotonic=15.0, wall=mt + 14.0)
    # failed-exec path: rebaseline spends the burst
    w.rebaseline()
    assert not w.due(monotonic=20.0, wall=mt + 100)


# --------------------------------------------------------- viewer-only guard

def test_is_top_invocation():
    assert sr.is_top_invocation(["python3", "run.py", "top"])
    assert sr.is_top_invocation(["run.py", "top"])  # sys.argv shape
    assert sr.is_top_invocation(
        ["/usr/bin/python3", "/home/x/memehound/run.py", "top", "--page", "2"])
    assert not sr.is_top_invocation(["python3", "run.py", "watch"])
    assert not sr.is_top_invocation(["python3", "run.py"])
    assert not sr.is_top_invocation(["python3", "-m", "pytest", "top"])
    assert not sr.is_top_invocation([])


def test_reexec_refuses_outside_top(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "argv", ["run.py", "watch"])
    monkeypatch.setattr(os, "execv", lambda *a: calls.append(a))
    err = sr.reexec()
    assert "refused" in err
    assert not calls  # execv never reached in a non-top process


def test_reexec_failure_reports_and_rolls_back_generation(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run.py", "top"])
    monkeypatch.delenv(sr.GENERATION_ENV, raising=False)

    def boom(*_a):
        raise OSError("nope")

    monkeypatch.setattr(os, "execv", boom)
    err = sr.reexec()
    assert "nope" in err
    # the pre-exec generation bump was rolled back on failure
    assert sr.generation() == 0


def test_reexec_passes_same_argv_and_bumps_generation(monkeypatch):
    seen = {}

    def fake_execv(exe, argv):
        seen["exe"], seen["argv"] = exe, list(argv)

    monkeypatch.setattr(sys, "argv", ["run.py", "top", "--page", "3"])
    monkeypatch.setattr(os, "execv", fake_execv)
    monkeypatch.delenv(sr.GENERATION_ENV, raising=False)
    sr.reexec()
    assert seen["exe"] == sys.executable
    assert seen["argv"] == [sys.executable, "run.py", "top", "--page", "3"]
    assert os.environ[sr.GENERATION_ENV] == "1"


# ------------------------------------------------------------------- wiring

def test_reload_wired_only_into_the_top_viewer():
    top_src = inspect.getsource(A.cmd_top)
    assert "selfreload.SourceWatcher" in top_src
    assert "selfreload.reexec" in top_src
    assert "_ReloadRequested" in top_src
    # the daemon path must have no reload machinery at all
    watch_src = inspect.getsource(A.App.watch)
    assert "selfreload" not in watch_src
    assert "_ReloadRequested" not in watch_src
    assert "execv" not in watch_src
    # exactly one exec call site in the whole app module: cmd_top's
    app_src = inspect.getsource(A)
    assert app_src.count("selfreload.reexec(") == 1
    assert app_src.count("SourceWatcher(") == 1
