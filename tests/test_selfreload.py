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


def test_debounce_sized_for_interactive_edits():
    # other sessions edit these files by hand: half-written windows run
    # longer than agent commit bursts, so the default debounce is 10s
    assert sr.DEBOUNCE_SECONDS == 10.0
    assert sr.HEALTH_TIMEOUT_SECONDS == 10.0


def test_reload_due_debounce():
    base = {"a.py": 100.0}
    fresh = {"a.py": 200.0}
    assert not sr.reload_due(base, base, now=999.0)          # nothing changed
    assert not sr.reload_due(base, fresh, now=201.0)         # change only 1s old
    assert not sr.reload_due(base, fresh, now=209.9)         # still inside 10s
    assert sr.reload_due(base, fresh, now=210.0)             # settled
    # burst: two files, the NEWEST governs the debounce
    burst = {"a.py": 200.0, "b.py": 205.0}
    assert not sr.reload_due({"a.py": 1.0, "b.py": 1.0}, burst, now=214.9)
    assert sr.reload_due({"a.py": 1.0, "b.py": 1.0}, burst, now=215.0)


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


# --------------------------------------------------- pre-exec health check

class _Proc:
    def __init__(self, returncode=0, stderr=""):
        self.returncode = returncode
        self.stderr = stderr


def test_health_check_probes_import_in_subprocess():
    seen = {}

    def fake_run(cmd, **kw):
        seen["cmd"], seen["kw"] = cmd, kw
        return _Proc(0)

    assert sr.health_check(run=fake_run) is None
    # the probe is the real interpreter importing the real entry module,
    # from the repo root, with a hard timeout
    assert seen["cmd"] == [sys.executable, "-c", "import memehound.app"]
    assert seen["kw"]["cwd"] == os.path.dirname(
        os.path.dirname(os.path.abspath(sr.__file__)))
    assert seen["kw"]["timeout"] == sr.HEALTH_TIMEOUT_SECONDS


def test_health_check_fail_reports_last_stderr_line():
    proc = _Proc(1, "Traceback (most recent call last):\n"
                    "  File \"x.py\", line 1\n"
                    "SyntaxError: invalid syntax\n")
    out = sr.health_check(run=lambda *a, **k: proc)
    assert out == "SyntaxError: invalid syntax"
    # no stderr at all still yields a reason, never None
    assert sr.health_check(run=lambda *a, **k: _Proc(2, "")) == "exit 2"


def test_health_check_timeout_counts_as_fail():
    import subprocess

    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    out = sr.health_check(timeout=10.0, run=hang)
    assert out is not None and "timed out" in out


def test_health_check_real_probe_passes_on_this_tree():
    # integration: the actual venv interpreter can import memehound.app
    # from the actual repo — the PASS path the viewer rides every reload
    assert sr.health_check() is None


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
    err = sr.reexec(health=lambda: None)
    assert "nope" in err
    # the pre-exec generation bump was rolled back on failure
    assert sr.generation() == 0


def test_reexec_health_pass_reloads(monkeypatch):
    seen = {}

    def fake_execv(exe, argv):
        seen["exe"], seen["argv"] = exe, list(argv)

    monkeypatch.setattr(sys, "argv", ["run.py", "top", "--page", "3"])
    monkeypatch.setattr(os, "execv", fake_execv)
    monkeypatch.delenv(sr.GENERATION_ENV, raising=False)
    sr.reexec(health=lambda: None)
    assert seen["exe"] == sys.executable
    assert seen["argv"] == [sys.executable, "run.py", "top", "--page", "3"]
    assert os.environ[sr.GENERATION_ENV] == "1"


def test_reexec_health_fail_holds_and_never_execs(monkeypatch):
    calls = []
    monkeypatch.setattr(sys, "argv", ["run.py", "top"])
    monkeypatch.setattr(os, "execv", lambda *a: calls.append(a))
    monkeypatch.delenv(sr.GENERATION_ENV, raising=False)
    err = sr.reexec(health=lambda: "SyntaxError: invalid syntax")
    # the status line the viewer shows, verbatim
    assert err.startswith("new code failing import — holding current "
                          "version; retrying on next change")
    assert "SyntaxError: invalid syntax" in err
    assert not calls                 # execv never reached on broken code
    assert sr.generation() == 0      # generation untouched — no exec happened


def test_reexec_gate_order_health_before_execv():
    # the probe must run BEFORE execv destroys the process image
    src = inspect.getsource(sr.reexec)
    assert src.index("health_check()") < src.index("os.execv")


# ------------------------------------------------------------------- wiring

def test_reload_wired_only_into_the_top_viewer():
    top_src = inspect.getsource(A.cmd_top)
    assert "selfreload.SourceWatcher" in top_src
    assert "selfreload.reexec" in top_src
    assert "_ReloadRequested" in top_src
    # a failed/unhealthy reload must rebaseline so the burst retries only
    # when the files change again — and the viewer keeps running
    assert "rebaseline" in top_src
    # the daemon path must have no reload machinery at all
    watch_src = inspect.getsource(A.App.watch)
    assert "selfreload" not in watch_src
    assert "_ReloadRequested" not in watch_src
    assert "execv" not in watch_src
    # exactly one exec call site in the whole app module: cmd_top's
    app_src = inspect.getsource(A)
    assert app_src.count("selfreload.reexec(") == 1
    assert app_src.count("SourceWatcher(") == 1
