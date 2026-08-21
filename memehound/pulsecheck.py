"""pulsecheck — external JOB-liveness watchdog (the 3-day-zombie fix).

2026-08-17 22:19: a disk-full error killed the daemon's scan_loop.
systemd kept reporting the process "active" for 3 days while radar.json
froze, trader_state.json stopped saving, and trading stopped. Every
watchdog we had asked "is the process running?"; none asked "is the job
being done?". This one checks the job by its artifacts:

  HARD (alert + auto-restart, capped at one restart per hour):
    - data/radar.json mtime        (scanner writes it every ~45s)
    - data/trader_state.json mtime (trader saves continuously)
    - `systemctl --user is-active memehound.service`
  SOFT (alert only, at most one per 6h — never a restart):
    - newest kind=="close" row in data/ledger.jsonl older than 12h
      (a bear market may legitimately produce no trades)

It runs OUTSIDE the daemon as a systemd oneshot on a 5-minute timer
(memehound-pulse.timer) because the sick process cannot be trusted to
heal itself — the daemon's own health loops died with scan_loop.

Costs: file stats plus one bounded tail read of ledger.jsonl. The only
network side effect is the Discord alert row, and even that is a local
append (data/discord-alerts.jsonl) the discord pusher tails. Every
action is logged with ISO timestamps to data/pulse.log; restart-cap and
soft-alert dedupe state persists in data/pulse-state.json (corrupt or
missing state never crashes the check — the watchdog must outlive
exactly the kind of disk accident it exists to catch).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

SERVICE = "memehound.service"
STATE_FILE = "pulse-state.json"
LOG_FILE = "pulse.log"
ALERTS_FILE = "discord-alerts.jsonl"
LEDGER_FILE = "ledger.jsonl"
LEDGER_TAIL_BYTES = 512 * 1024   # plenty for hours of rows (~1KB each)

DEFAULT_RADAR_STALE_S = 10 * 60
DEFAULT_STATE_STALE_S = 15 * 60
DEFAULT_LEDGER_QUIET_S = 12 * 3600
DEFAULT_RESTART_CAP_S = 3600
DEFAULT_SOFT_CAP_S = 6 * 3600


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(
        timespec="seconds")


def _log(data_dir: str, now: float, msg: str) -> None:
    """Append one timestamped line; a full disk must not kill the check."""
    try:
        os.makedirs(data_dir, exist_ok=True)
        with open(os.path.join(data_dir, LOG_FILE), "a",
                  encoding="utf-8") as fh:
            fh.write(f"{_iso(now)} {msg}\n")
    except OSError:
        pass


def _file_age(path: str, now: float) -> float | None:
    """Seconds since last write, None if the file is missing/unstatable."""
    try:
        return max(0.0, now - os.stat(path).st_mtime)
    except OSError:
        return None


def _newest_close_t(ledger_path: str) -> float | None:
    """Newest kind=="close" timestamp in the tail of the ledger.

    Bounded read (last LEDGER_TAIL_BYTES): if no close row lives in that
    window the newest close is old enough to count as quiet anyway."""
    try:
        size = os.stat(ledger_path).st_size
        with open(ledger_path, "rb") as fh:
            offset = max(0, size - LEDGER_TAIL_BYTES)
            fh.seek(offset)
            blob = fh.read()
    except OSError:
        return None
    lines = blob.split(b"\n")
    if offset > 0 and lines:
        lines = lines[1:]                # partial first line after the seek
    newest = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("kind") != "close":
            continue
        try:
            t = float(row.get("t") or 0)
        except (TypeError, ValueError):
            continue
        if newest is None or t > newest:
            newest = t
    return newest


def _load_state(path: str) -> dict:
    """pulse-state.json; corrupt or missing is an empty state, never a crash."""
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(path: str, state: dict) -> None:
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _alert(data_dir: str, row: dict) -> bool:
    """Append one Discord row (same append shape as unitdeploy's drift
    alert: sorted keys, fsync). Failure to alert must never block the
    restart — on the original incident the disk was FULL."""
    try:
        os.makedirs(data_dir, exist_ok=True)
        path = os.path.join(data_dir, ALERTS_FILE)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return True
    except OSError:
        return False


def _service_active(service: str, runner) -> bool:
    try:
        proc = runner(["systemctl", "--user", "is-active", service],
                      capture_output=True, text=True, timeout=30)
        return proc.returncode == 0
    except Exception:
        return False                     # can't ask systemd == not healthy


def _restart(service: str, runner) -> bool:
    try:
        proc = runner(["systemctl", "--user", "restart", service],
                      capture_output=True, text=True, timeout=120)
        return proc.returncode == 0
    except Exception:
        return False


def _fmt_age(age: float | None) -> str:
    return "missing" if age is None else f"{age / 60:.1f}m old"


def run_check(data_dir: str, *,
              now: float | None = None,
              runner=subprocess.run,
              radar_stale_s: float = DEFAULT_RADAR_STALE_S,
              state_stale_s: float = DEFAULT_STATE_STALE_S,
              ledger_quiet_s: float = DEFAULT_LEDGER_QUIET_S,
              restart_cap_s: float = DEFAULT_RESTART_CAP_S,
              soft_cap_s: float = DEFAULT_SOFT_CAP_S,
              service: str = SERVICE) -> dict:
    """One pulse. Returns {"failures", "soft_failures", "action", "alerted"}.

    action: "none" | "restart" | "restart-failed" | "restart-capped"
            | "alert-only" (soft) | "soft-capped" (soft, deduped)."""
    now = time.time() if now is None else now
    state_path = os.path.join(data_dir, STATE_FILE)
    state = _load_state(state_path)

    failures: list[str] = []
    detail: dict[str, str] = {}

    # HARD 1+2: the job's artifacts. Missing counts as stale — a file the
    # scanner rewrites every ~45s that does not exist is a dead job too.
    age = _file_age(os.path.join(data_dir, "radar.json"), now)
    if age is None or age > radar_stale_s:
        failures.append("radar-stale")
        detail["radar-stale"] = (f"radar.json {_fmt_age(age)} "
                                 f"(limit {radar_stale_s / 60:.0f}m)")
    age = _file_age(os.path.join(data_dir, "trader_state.json"), now)
    if age is None or age > state_stale_s:
        failures.append("state-stale")
        detail["state-stale"] = (f"trader_state.json {_fmt_age(age)} "
                                 f"(limit {state_stale_s / 60:.0f}m)")

    # HARD 3: the process itself.
    if not _service_active(service, runner):
        failures.append("service-inactive")
        detail["service-inactive"] = f"{service} is not active"

    result = {"failures": failures, "soft_failures": [], "action": "none",
              "alerted": False}
    state["last_run_at"] = now

    if failures:
        last_restart = float(state.get("last_restart_at") or 0)
        capped = (now - last_restart) < restart_cap_s
        if capped:
            action = "restart-capped"
        else:
            action = ("restart" if _restart(service, runner)
                      else "restart-failed")
            # a failed restart attempt still burns the cap slot — hammering
            # systemctl every 5 minutes fixes nothing the alarm won't
            state["last_restart_at"] = now
        result["action"] = action
        result["alerted"] = _alert(data_dir, {
            "kind": "pulse", "status": "hard", "at": now,
            "failures": failures, "detail": detail, "action": action})
        for name in failures:
            _log(data_dir, now, f"HARD {name}: {detail[name]}")
        _log(data_dir, now,
             {"restart": f"restarted {service}",
              "restart-failed": f"systemctl restart {service} FAILED — "
                                "alarm raised, operator needed",
              "restart-capped": "restart capped (last restart "
                                f"{_iso(last_restart)}) — alarm only",
              }[action] + ("" if result["alerted"]
                           else " (discord append failed)"))
        _save_state(state_path, state)
        return result

    # SOFT: only judged when the hard checks pass — a stale radar already
    # explains a quiet ledger, and the restart above is the cure.
    newest = _newest_close_t(os.path.join(data_dir, LEDGER_FILE))
    if newest is None or (now - newest) > ledger_quiet_s:
        result["soft_failures"] = ["ledger-quiet"]
        quiet = ("no close row on file" if newest is None
                 else f"newest close {(now - newest) / 3600:.1f}h ago")
        msg = f"{quiet} (warn limit {ledger_quiet_s / 3600:.0f}h)"
        last_soft = float(state.get("last_soft_alert_at") or 0)
        if (now - last_soft) >= soft_cap_s:
            result["action"] = "alert-only"
            result["alerted"] = _alert(data_dir, {
                "kind": "pulse", "status": "soft", "at": now,
                "failures": ["ledger-quiet"],
                "detail": {"ledger-quiet": msg}, "action": "alert-only"})
            state["last_soft_alert_at"] = now
            _log(data_dir, now, f"SOFT ledger-quiet: {msg} — alert only, "
                                "no restart")
        else:
            result["action"] = "soft-capped"
            _log(data_dir, now, f"SOFT ledger-quiet: {msg} — already "
                                f"alerted {_iso(last_soft)}, holding")
    else:
        _log(data_dir, now, "ok")
    _save_state(state_path, state)
    return result


def main(argv: list[str] | None = None) -> int:
    from . import config
    parser = argparse.ArgumentParser(
        description="memehound job-liveness pulse (external watchdog)")
    parser.add_argument("--data", default=None,
                        help="data dir (default: config data_dir)")
    args = parser.parse_args(argv)
    cfg = config.load()
    pc = cfg.pulsecheck
    data_dir = args.data or cfg.data_dir
    result = run_check(
        data_dir,
        radar_stale_s=float(pc.radar_stale_min) * 60,
        state_stale_s=float(pc.state_stale_min) * 60,
        ledger_quiet_s=float(pc.ledger_quiet_h) * 3600,
        restart_cap_s=float(pc.restart_cap_min) * 60,
        soft_cap_s=float(pc.soft_alert_cap_h) * 3600,
        service=str(pc.service))
    print(json.dumps(result, sort_keys=True))
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
