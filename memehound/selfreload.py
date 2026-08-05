"""Self-reload for the read-only `top` viewer.

The daemon restarts on every deploy; the owner's viewer process never
did — it kept rendering with whatever code it loaded at launch, for days.
This module lets the viewer notice that its own source files changed and
re-exec itself in place.

Viewer-only by construction, twice over: nothing here is imported
anywhere but `cmd_top`, and `reexec()` refuses to run unless the process
argv is a `run.py top` invocation — so even a future mis-wire into the
watch daemon is a no-op with an error string, never an exec.

The mtime/debounce logic is pure functions over plain dicts so it is
unit-testable without touching the filesystem clock.

Exec is gated by `health_check()`: a subprocess import probe of the
on-disk source. Broken/mid-edit code fails the probe and the viewer
holds the running version instead of exec'ing into a crash.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

POLL_SECONDS = 5.0        # mtime sweep cadence inside the viewer tick
DEBOUNCE_SECONDS = 10.0   # a change burst must sit still this long —
                          # sized for a human mid-edit in another session
                          # (half-written windows run longer than agent
                          # commit bursts; 3s was not enough headroom)
HEALTH_TIMEOUT_SECONDS = 10.0  # hard cap on the pre-exec import probe
GENERATION_ENV = "MEMEHOUND_TOP_GENERATION"


def source_files() -> list[str]:
    """Every memehound/*.py of the package actually loaded, plus run.py."""
    pkg_dir = os.path.dirname(os.path.abspath(__file__))
    files = [os.path.join(pkg_dir, name)
             for name in sorted(os.listdir(pkg_dir))
             if name.endswith(".py")]
    run_py = os.path.join(os.path.dirname(pkg_dir), "run.py")
    if os.path.isfile(run_py):
        files.append(run_py)
    return files


def snapshot(paths) -> dict[str, float]:
    """mtime per path; a path that cannot be stat'ed maps to -1.0."""
    out: dict[str, float] = {}
    for p in paths:
        try:
            out[p] = os.path.getmtime(p)
        except OSError:
            out[p] = -1.0
    return out


def changed_files(baseline: dict[str, float],
                  current: dict[str, float]) -> list[str]:
    """Paths whose mtime differs between two snapshots (either direction)."""
    return sorted(p for p in set(baseline) | set(current)
                  if baseline.get(p) != current.get(p))


def reload_due(baseline: dict[str, float], current: dict[str, float],
               now: float, debounce: float = DEBOUNCE_SECONDS) -> bool:
    """True once a change burst has settled.

    Something changed AND the newest changed mtime is at least `debounce`
    seconds old — half-written files keep bumping their mtime, so they
    hold the reload until the writer goes quiet. A changed file that is
    currently *missing* (mtime -1.0, e.g. a rename mid-flight) never
    settles the burst: exec'ing into a half-deleted tree would only crash
    the fresh process, so we wait for the file to come back.
    """
    changed = changed_files(baseline, current)
    if not changed:
        return False
    if any(current.get(p, -1.0) < 0 for p in changed):
        return False
    newest = max(current[p] for p in changed)
    return now - newest >= debounce


class SourceWatcher:
    """Owns the baseline snapshot and the poll cadence for the viewer.

    One reload per burst falls out of the design: a successful exec starts
    a brand-new process with a fresh baseline. After a FAILED exec the
    caller calls `rebaseline()` so the same burst doesn't re-trigger on
    every poll.
    """

    def __init__(self, files: list[str] | None = None,
                 poll: float = POLL_SECONDS,
                 debounce: float = DEBOUNCE_SECONDS,
                 monotonic: float | None = None):
        self.files = source_files() if files is None else list(files)
        self.poll = poll
        self.debounce = debounce
        self.baseline = snapshot(self.files)
        now = time.monotonic() if monotonic is None else monotonic
        self._next_poll = now + poll

    def due(self, monotonic: float | None = None,
            wall: float | None = None) -> bool:
        """Rate-limited check; True when a settled change wants a reload."""
        now = time.monotonic() if monotonic is None else monotonic
        if now < self._next_poll:
            return False
        self._next_poll = now + self.poll
        return reload_due(self.baseline, snapshot(self.files),
                          time.time() if wall is None else wall,
                          self.debounce)

    def rebaseline(self) -> None:
        self.baseline = snapshot(self.files)


def health_check(timeout: float = HEALTH_TIMEOUT_SECONDS,
                 run=None) -> str | None:
    """Probe the on-disk source in a throwaway subprocess BEFORE exec'ing.

    Other sessions edit memehound/*.py interactively; exec'ing into a
    half-written module kills the viewer with a SyntaxError/ImportError it
    can never recover from (the old code is gone the moment execv runs).
    So first ask a fresh interpreter to `import memehound.app` — that
    byte-compiles and executes every module the viewer needs at import
    time, which is exactly the surface a broken edit crashes. ~1s when
    healthy; a hard `timeout` (default 10s) bounds the pathological case,
    and a timeout counts as FAIL — an import that slow is not code we
    want to exec into blind.

    Returns None when healthy, else a one-line reason for the status bar.
    The caller must NOT exec on a non-None return: hold the current
    viewer, warn once, and rebaseline so the burst retries only when the
    files change again.
    """
    runner = subprocess.run if run is None else run
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cmd = [sys.executable, "-c", "import memehound.app"]
    try:
        proc = runner(cmd, cwd=repo_root, capture_output=True, text=True,
                      timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"import probe timed out after {timeout:.0f}s"
    except OSError as exc:
        return f"import probe could not start: {exc}"
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()
        detail = tail[-1] if tail else f"exit {proc.returncode}"
        return detail
    return None


def is_top_invocation(argv: list[str] | None = None) -> bool:
    """True when argv is a `run.py top` command line (any interpreter path,
    any flags after the subcommand)."""
    argv = list(sys.argv) if argv is None else list(argv)
    for i, arg in enumerate(argv[:-1]):
        if os.path.basename(arg) == "run.py" and argv[i + 1] == "top":
            return True
    return False


def generation() -> int:
    """How many times this viewer process line has re-exec'd itself."""
    try:
        return int(os.environ.get(GENERATION_ENV, "0"))
    except ValueError:
        return 0


def reexec(health=None) -> str:
    """Replace this process with a fresh `run.py top` — same argv, same pid
    (execv swaps the process image; the pid never changes).

    Health-gated: `health_check()` must pass BEFORE execv. Exec destroys
    the current process image, so exec'ing into mid-edit/broken source is
    an unrecoverable crash — the probe fails instead, we return the
    status string, and the caller keeps the old viewer running and
    rebaselines the burst (both the auto path and the `r` key land in the
    same caller, so a manual reload on broken code warns, never dies).

    Touches no data files: the only state carried across is the
    generation counter env var, which the fresh process prints so a
    reload is visible and countable. Returns an error string instead of
    raising when exec is refused, unhealthy, or fails, so the caller
    keeps the old viewer running with a warning.
    """
    if not is_top_invocation():
        return "refused: not a `run.py top` process"
    unhealthy = (health_check() if health is None else health())
    if unhealthy is not None:
        return ("new code failing import — holding current version; "
                f"retrying on next change ({unhealthy})")
    gen = generation()
    os.environ[GENERATION_ENV] = str(gen + 1)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable] + list(sys.argv))
    except OSError as exc:
        os.environ[GENERATION_ENV] = str(gen)
        return f"execv failed: {exc}"
    return "execv returned"  # unreachable in practice
