#!/usr/bin/env python3
"""memehound entry point: python run.py <scan|check|wallet|scout|watch|report>"""
import sys
import traceback

from memehound import app

if __name__ == "__main__":
    # The bounded daemon exit lives HERE, not in app.main(): after a
    # `watch` run the interpreter would otherwise join hung executor
    # threads without bound (2026-09-09 23:52 stop, SIGKILL at 20 s).
    # main() never calls os._exit, so in-process callers (pytest) survive.
    try:
        code = app.main()
    except SystemExit as exc:
        if app.daemon_exit_pending():
            app._exit_daemon(exc.code)
        raise
    except BaseException:
        if app.daemon_exit_pending():
            traceback.print_exc()
            app._exit_daemon(1)
        raise
    if app.daemon_exit_pending():
        app._exit_daemon(code)
    sys.exit(code)
