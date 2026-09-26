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
    - trading-dead (2026-09-21, knob pulsecheck.trading_dead_enabled,
      default OFF): the loop is alive but NO host has answered an HTTP
      request for trading_dead_min — the nine-day phantom-pool signature
      every check above stayed green through. Judged from the daemon's
      http block in data/discovery-health.json (or the market sources'
      last success for an older daemon); missing/unreadable/stale
      evidence carries the previous verdict, never "healthy".
    - evidence-unavailable (cold attack D-2, 2026-09-21): verdict memory
      LOST (pulse-state.json missing/corrupt) AND discovery-health.json
      present but unreadable — HARD, alert-only, never a restart.
    The 1/hour cap is the newest of pulse-state.json's last_restart_at,
    systemd's ActiveEnterTimestamp and a tmpfs stamp under
    RESTART_STAMP_DIR (cold attack D-1, 2026-09-21): a full disk cannot
    save the state file; the other two survive it.
    A HARD row that cannot be appended is POSTed to the Discord webhook
    directly (config discord.webhook_url) and said on stderr.
  SOFT (alert only, at most one per 6h — never a restart):
    - newest kind=="close" row in data/ledger.jsonl older than 12h
      (a bear market may legitimately produce no trades)
  HEALTH (alert only, knob pulsecheck.health_alerts_enabled, default OFF;
  transition-based — one row when the set of findings changes, a re-alert
  at most every 6h while a finding persists, one row when it clears):
    - discovery-source-stale   data/discovery-health.json sources: N
                               consecutive failures, or last success older
                               than 3x the source interval
    - discovery-health-stale   that file itself not rewritten (daemon side)
    - health-snapshot-invalid  that file has no valid generated_at (missing,
                               NaN, non-numeric, non-positive): not evidence
    - discovery-health-clock-skew  the file's stamp, or a source's last
                               success/attempt, is > clock_skew_s (60s) in
                               the FUTURE: never read as fresh (2026-09-09;
                               diagnostics.py already rejects such a file)
    - discovery-inbox-pressure inbox lost more than inbox_lost_delta_alert
                               items inside inbox_lost_window_min (the total
                               only ever grows, so "grew since last tick"
                               was a standing alert), inbox saturated,
                               oldest pending > 12h, pending >= 0.8 x
                               max_items — lost_total stays in the message
    - wallet-ws-silent         discovery-health.json wallet_ws block says
                               connected but no frame received for more
                               than wallet_ws_silent_s (600s): an open but
                               dead stream never fires a disconnect, so the
                               gap ledger alone cannot see it (2026-09-09)
    - fomo-dead                data/category2-health.json fomo block: the
                               Fomo HTTP collector reports auth-error, or
                               the WS feed has had 0 connected sockets for
                               more than fomo_dead_s (15 min). Alert only:
                               a restart cannot log in — the Fomo units
                               are the owner's to re-login (record AD,
                               2026-09-24). Carried while that file is
                               missing, unreadable, stale or has no fomo
                               block.
    - feed-gap:<id>            a gap in data/feed-gaps.json is open or
                               recovery-pending: one row when the id first
                               shows up, holding after (#42, 2026-09-21)
    - feed-gap-ended:<id>      that gap reached a terminal state (or left
                               the ledger): said once, with its reason,
                               never announced as "cleared"
    - feed-gap                 irrecoverable_total grew since last tick
    - feed-gaps-corrupt        the ledger found its snapshot corrupt at
                               boot, quarantined it and rebuilt itself
                               from the WAL mirror (P2, 2026-09-10)
    - discovery-health-block-missing  a valid health file without the
                               probe's block (or an empty one) while that
                               probe's findings are active: evidence
                               unavailable, carried (P1, 2026-09-10)
    - inbox-rows-rejected      rows the inbox validator set aside at load
                               (sidecar), said once per load (P8)
    - unit-failed              `systemctl --user list-units --state=failed`
                               non-empty for memehound*/gmgn*
    - disk-low                 free space on the data/ filesystem < 100 GB
                               (disk-full killed the daemon 08-17, 08-24/26)
    - memory-high              main pid RSS of memehound.service or the v2
                               bridge > 6 GB (the bridge sat at 8.7 GB)
  EVIDENCE RULE (P1, 2026-09-10): every probe that reads
    discovery-health.json carries its prior findings whenever the file
    is missing, unreadable, future-dated, stale, or lacks the probe's
    block — clearing needs a valid, fresh, complete snapshot, never its
    absence.
  Every HEALTH probe runs inside its own try/except and the whole stage
  inside another, AFTER the hard verdict is settled, so a broken probe can
  neither hide a dead job nor trigger anything. The health code never
  references the restart helper (tests pin this statically and by fault
  injection).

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
import glob
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import calendar
import time
import urllib.request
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
# HARD trading-dead (2026-09-21, audit record A): loop alive, market
# unreachable. Judged from the daemon's http block in discovery-health.json
# (newest response per host, or the process start for a young daemon), or
# for an older daemon from these market sources' last success.
DEFAULT_TRADING_DEAD_S = 15 * 60
DEFAULT_TRADING_DEAD_SOURCES = ("dex-lists", "gecko-lists")
# cold attack D1 (2026-09-21): the http block is judged on MARKET hosts
# only (a rugcheck or RPC answer says nothing about the market), and a
# host counts only when it answered 2xx (http.py stamps nothing else)
DEFAULT_TRADING_DEAD_MARKET_HOSTS = ("api.dexscreener.com",
                                     "api.geckoterminal.com",
                                     "api.jup.ag", "lite-api.jup.ag")
DEFAULT_CLOCK_SKEW_S = 60.0
TRADING_DEAD_KEY = "trading_dead"          # pulse-state.json: last verdict
# cold attack D3.1 (2026-09-21, round 4): pulse-state.json: the start of
# the current no-market-success streak (the started_at of the FIRST young
# process in it). The young-daemon grace is judged against this, not
# against a started_at that every crash-restart resets.
MARKET_SILENT_KEY = "market_silent_since"
MARKET_SILENT_STAMP_PREFIX = "memehound-pulse-silent-"
# cold attack D3.2 (round 4): HARD rows neither the alerts file nor the
# webhook took wait here (tmpfs) and are appended at the next tick
ALERT_SPOOL_PREFIX = "memehound-pulse-spool-"
# re-attack V (2026-09-22, B2.5): when pulse-state.json cannot be saved
# the whole state (dedupe memory: which findings were said, which feed
# gaps were pending) waits on tmpfs and is loaded back while it is newer
# than the file, so a tick never re-announces what the last one said and
# the ended row of a pending gap is still said. The failure itself is
# logged every tick and told to the human once (this key remembers).
STATE_SPOOL_PREFIX = "memehound-pulse-state-"
STATE_UNSAVABLE_KEY = "state_unsavable_since"
# cold attack D-1 (2026-09-21), third evidence of the last restart: a tiny
# stamp on tmpfs, OUTSIDE the data dir, keyed by the data dir's absolute
# path. A full or read-only data disk (the 08-17 incident shape) does not
# touch tmpfs, so the 1/hour cap holds even when the state file cannot be
# saved and systemd answers nothing. Tests monkeypatch this to tmp_path.
RESTART_STAMP_DIR = os.environ.get("XDG_RUNTIME_DIR") or "/dev/shm"
RESTART_STAMP_PREFIX = "memehound-pulse-"
RESTART_STAMP_MAX_AGE_S = 2 * 86400        # prune older stamps on write

HEALTH_FILE = "discovery-health.json"
CATEGORY2_HEALTH_FILE = "category2-health.json"
# health baseline key: as-of stamp of the first snapshot that showed the
# Fomo feed with no connected socket (cleared when one is back)
FOMO_ZERO_SINCE_KEY = "fomo_sockets_zero_since"
GAPS_FILE = "feed-gaps.json"
GAP_DONE_STATES = ("recovered", "closed")
HEALTH_DEFAULTS = {
    "enabled": False,                 # pulsecheck.health_alerts_enabled
    "realert_s": 6 * 3600.0,          # pulsecheck.health_realert_h
    "source_fail_n": 3,               # pulsecheck.source_fail_n
    "source_stale_x": 3.0,            # pulsecheck.source_stale_x
    "source_stale_floor_s": 600.0,    # pulsecheck.source_stale_floor_min
    "health_file_stale_s": 1800.0,    # pulsecheck.health_file_stale_min
    "inbox_oldest_s": 12 * 3600.0,    # pulsecheck.inbox_oldest_h
    "inbox_pending_frac": 0.8,        # pulsecheck.inbox_pending_frac
    "inbox_lost_delta": 200,          # pulsecheck.inbox_lost_delta_alert
    "inbox_lost_window_s": 1800.0,    # pulsecheck.inbox_lost_window_min
    "clock_skew_s": 60.0,             # pulsecheck.clock_skew_s
    "wallet_ws_silent_s": 600.0,      # pulsecheck.wallet_ws_silent_s
    "fomo_dead_s": 900.0,             # no knob: 0 Fomo sockets this long
    "disk_min_free_gb": 100.0,        # pulsecheck.disk_min_free_gb
    "memory_max_gb": 6.0,             # pulsecheck.memory_max_gb
    "memory_services": ("memehound.service",
                        "memehound-v2-bridge.service"),
    "unit_patterns": ("memehound*", "gmgn*"),
}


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


_last_save_error = ""


def _save_state(path: str, state: dict) -> bool:
    """True when the state landed; False when it could not (the caller
    keeps its RAM copy and says so — cold attack D4.1, round 5). Never
    raises. The OS's reason is kept in ``_last_save_error`` for the log."""
    global _last_save_error
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True)
        os.replace(tmp, path)
        _last_save_error = ""
        return True
    except OSError as e:
        _last_save_error = f"{type(e).__name__}: {e}"
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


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


def _alert_hard(data_dir: str, now: float, row: dict) -> tuple[bool,
                                                                str | None]:
    """cold attack D-1 (2026-09-21): the HARD row, with a fallback. When
    the local append fails (full or read-only disk — the incident class,
    and the one time the human MUST be told) the row is POSTed to the
    Discord webhook directly; when that cannot happen either, it is said
    loudly on stderr (the journal) as well as pulse.log, which may sit on
    the same sick disk. Returns (alerted, fallback): fallback is None when
    the append worked, else "webhook" | "webhook-failed" | "no-webhook-url".
    Never raises into run_check."""
    if _alert(data_dir, row):
        return True, None
    posted, status = False, "no-webhook-url"
    try:
        try:
            from .discordbot import embed_alert
            embed = embed_alert(row)
        except Exception:
            embed = None
        payload = ({"embeds": [embed]} if embed else
                   {"content": "pulse HARD (fallback): "
                    + json.dumps(row, sort_keys=True)[:1900]})
        payload["allowed_mentions"] = {"parse": []}
        url = _webhook_url()
        if url:
            posted = bool(_post_webhook(url, payload))
            status = "webhook" if posted else "webhook-failed"
    except Exception as e:                 # the poster contract is "never
        status, error = "webhook-failed", f" ({type(e).__name__}: {e})"  # raises"
    else:
        error = ""
    spooled = ""
    if not posted:
        # cold attack D3.2 (round 4): both channels failed — the row
        # waits on tmpfs and lands at the next tick's start
        spooled = (" — spooled to tmpfs for the next tick"
                   if _spool_alert(data_dir, row)
                   else " — spool to tmpfs FAILED too; row lost past this log")
    msg = (f"discord append failed ({ALERTS_FILE} unwritable) — webhook "
           f"fallback {status}{error}{spooled}: failures={row.get('failures')} "
           f"action={row.get('action')} detail={row.get('detail')}")
    _log(data_dir, now, msg)
    print(f"pulsecheck {_iso(now)}: {msg}", file=sys.stderr, flush=True)
    return posted, status


def _parse_systemd_stamp(text: str) -> float | None:
    """cold attack D-1 (2026-09-21): `systemctl show -p ActiveEnterTimestamp
    --value` as epoch seconds, or None. Tolerant of the shapes systemd
    prints: "Mon 2026-09-21 08:58:12 UTC", "2026-09-21 08:58:12 CEST" (a
    local zone: read as the host's local time), "@1758445092"
    (--timestamp=unix), and the nothings: "", "n/a", "0"."""
    s = (text or "").strip()
    if not s or s.lower() in ("n/a", "0"):
        return None
    if s.startswith("@"):
        return _num(s[1:])
    parts = s.split()
    if parts and not parts[0][:1].isdigit():
        parts = parts[1:]                    # weekday
    if len(parts) < 2:
        return None
    try:
        naive = datetime.strptime(f"{parts[0]} {parts[1]}",
                                  "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    zone = parts[2].upper() if len(parts) > 2 else ""
    if zone in ("UTC", "GMT", "Z"):
        return naive.replace(tzinfo=timezone.utc).timestamp()
    try:
        return float(time.mktime(naive.timetuple()))
    except (OverflowError, ValueError):
        return None


def _unit_active_since(service: str, runner, now: float) -> float | None:
    """cold attack D-1 (2026-09-21): when the unit last became active, from
    systemd — evidence of the last (re)start that survives a full disk.
    None when systemd cannot say (empty/"n/a"/unparseable) or the stamp
    lies in the future beyond the clock-skew tolerance."""
    try:
        proc = runner(["systemctl", "--user", "show", "-p",
                       "ActiveEnterTimestamp", "--value", service],
                      capture_output=True, text=True, timeout=30)
        stamp = _parse_systemd_stamp(
            proc.stdout if proc.returncode == 0 else "")
    except Exception:
        return None
    if stamp is None or stamp > now + DEFAULT_CLOCK_SKEW_S:
        return None
    return stamp


def _webhook_url() -> str:
    """cold attack D-1 (2026-09-21): the URL the Discord pusher posts to,
    read the way discordbot.run_pusher reads it (config `discord.webhook_url`,
    config.py DEFAULTS; config.load() honours the same config.yaml the
    pulse timer runs with). Empty when unset or the config cannot load."""
    try:
        from . import config
        return str(config.load().discord.webhook_url or "").strip()
    except Exception:
        return ""


def _post_webhook(url: str, payload: dict) -> bool:
    """cold attack D-1 (2026-09-21): one direct POST (stdlib only, 5 s
    ceiling). Never raises — the caller is the watchdog's alert path."""
    try:
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json",
                     "User-Agent": "memehound-pulse/1"})
        with urllib.request.urlopen(req, timeout=5):
            return True
    except Exception:
        return False


def _restart_stamp_path(data_dir: str) -> str:
    """cold attack D-1 (2026-09-21): RESTART_STAMP_DIR/memehound-pulse-<sha1
    of the absolute data dir, 12 hex>.json — one stamp per data dir."""
    key = hashlib.sha1(os.path.abspath(data_dir).encode("utf-8")).hexdigest()
    return os.path.join(RESTART_STAMP_DIR,
                        f"{RESTART_STAMP_PREFIX}{key[:12]}.json")


def _read_restart_stamp(data_dir: str) -> float | None:
    """cold attack D-1 (2026-09-21): the tmpfs stamp's last_restart_at, or
    None when missing, unreadable, or written for another data dir."""
    try:
        with open(_restart_stamp_path(data_dir), encoding="utf-8") as fh:
            doc = json.load(fh)
        if (not isinstance(doc, dict)
                or doc.get("data_dir") != os.path.abspath(data_dir)):
            return None
        return _num(doc.get("last_restart_at"))
    except (OSError, ValueError):
        return None


def _write_restart_stamp(data_dir: str, now: float) -> None:
    """cold attack D-1 (2026-09-21): best-effort (never raises) tmpfs stamp
    of this restart attempt; stamps older than RESTART_STAMP_MAX_AGE_S in
    the same directory are pruned so test runs do not litter."""
    path = _restart_stamp_path(data_dir)
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"last_restart_at": now,
                       "data_dir": os.path.abspath(data_dir)}, fh)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return
    try:
        cutoff = time.time() - RESTART_STAMP_MAX_AGE_S
        for other in glob.glob(os.path.join(
                RESTART_STAMP_DIR, f"{RESTART_STAMP_PREFIX}*.json")):
            if other != path and os.stat(other).st_mtime < cutoff:
                os.unlink(other)
    except OSError:
        pass


def _stamp_key(data_dir: str) -> str:
    return hashlib.sha1(os.path.abspath(data_dir).encode("utf-8")
                        ).hexdigest()[:12]


def _market_silent_stamp_path(data_dir: str) -> str:
    return os.path.join(RESTART_STAMP_DIR,
                        f"{MARKET_SILENT_STAMP_PREFIX}{_stamp_key(data_dir)}.json")


def _read_market_silent_stamp(data_dir: str) -> float | None:
    """D3.1 belt: the streak start kept on tmpfs, for a data disk that
    cannot save pulse-state.json. None when missing or foreign."""
    try:
        with open(_market_silent_stamp_path(data_dir), encoding="utf-8") as fh:
            doc = json.load(fh)
        if (not isinstance(doc, dict)
                or doc.get("data_dir") != os.path.abspath(data_dir)):
            return None
        return _num(doc.get("since"))
    except (OSError, ValueError):
        return None


def _write_market_silent_stamp(data_dir: str, since: float | None) -> None:
    """Best effort, never raises. None removes the stamp (a success)."""
    path = _market_silent_stamp_path(data_dir)
    if since is None:
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        os.makedirs(RESTART_STAMP_DIR, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"since": since, "data_dir": os.path.abspath(data_dir)},
                      fh)
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _alert_spool_path(data_dir: str) -> str:
    return os.path.join(RESTART_STAMP_DIR,
                        f"{ALERT_SPOOL_PREFIX}{_stamp_key(data_dir)}.jsonl")


def _spool_alert(data_dir: str, row: dict) -> bool:
    """D3.2: keep a HARD row on tmpfs when neither the alerts file nor the
    webhook took it (full disk + DNS down, the 09-14 shape), so the next
    tick can append it once the disk is back. Never raises."""
    try:
        os.makedirs(RESTART_STAMP_DIR, exist_ok=True)
        with open(_alert_spool_path(data_dir), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(dict(row, spooled=True), sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def _replay_spooled_alerts(data_dir: str, now: float) -> int:
    """D3.2: at the start of every tick, append the spooled rows to the
    alerts file (the Discord pusher tails it by offset, so a late row is
    still pushed). Rows the append still refuses stay spooled. Returns
    how many landed."""
    path = _alert_spool_path(data_dir)
    try:
        with open(path, encoding="utf-8") as fh:
            lines = [ln for ln in fh.read().splitlines() if ln.strip()]
    except OSError:
        return 0
    if not lines:
        try:
            os.unlink(path)
        except OSError:
            pass
        return 0
    landed, kept = 0, []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue                          # a torn spool line is dropped
        if not isinstance(row, dict):
            continue
        if _alert(data_dir, row):
            landed += 1
        else:
            kept.append(line)
    try:
        if kept:
            tmp = f"{path}.tmp-{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(kept) + "\n")
            os.replace(tmp, path)
        else:
            os.unlink(path)
    except OSError:
        pass
    if landed:
        _log(data_dir, now, f"appended {landed} spooled HARD row(s) from "
                            f"{path} (both channels had failed)")
    return landed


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


# ---------------------------------------------------------------------------
# HEALTH probes — soft, alert-only. Each takes one ctx dict
# {data_dir, now, runner, opts, baseline} and returns {kind: message}.
# They are looked up through HEALTH_CHECKS at call time (tests swap one for
# a bomb) and never touch the daemon.
# ---------------------------------------------------------------------------

def _state_spool_path(data_dir: str) -> str:
    return os.path.join(RESTART_STAMP_DIR,
                        f"{STATE_SPOOL_PREFIX}{_stamp_key(data_dir)}.json")


def _write_state_spool(data_dir: str, state: dict,
                       saved_at: float | None = None) -> bool:
    """Re-attack V (B2.5): the state on tmpfs, for a data disk that cannot
    take pulse-state.json. Never raises; False when tmpfs refused too."""
    path = _state_spool_path(data_dir)
    tmp = f"{path}.tmp-{os.getpid()}"
    try:
        os.makedirs(RESTART_STAMP_DIR, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"saved_at": (time.time() if saved_at is None
                                    else saved_at),
                       "data_dir": os.path.abspath(data_dir),
                       "state": state}, fh, sort_keys=True)
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def _read_state_spool(data_dir: str) -> tuple[dict, float] | None:
    """(state, saved_at) from tmpfs, or None when missing, unreadable,
    malformed or written for another data dir."""
    try:
        with open(_state_spool_path(data_dir), encoding="utf-8") as fh:
            doc = json.load(fh)
        if (not isinstance(doc, dict)
                or doc.get("data_dir") != os.path.abspath(data_dir)
                or not isinstance(doc.get("state"), dict)):
            return None
        saved_at = _num(doc.get("saved_at"))
        if saved_at is None:
            return None
        return doc["state"], saved_at
    except (OSError, ValueError):
        return None


def _drop_state_spool(data_dir: str) -> None:
    try:
        os.unlink(_state_spool_path(data_dir))
    except OSError:
        pass


def _load_state_with_spool(data_dir: str, state_path: str) -> dict:
    """The newer of pulse-state.json and its tmpfs spool. A successful
    save deletes the spool, so a spool that exists is normally the
    newer copy; the timestamps decide when both are there."""
    state = _load_state(state_path)
    spooled = _read_state_spool(data_dir)
    if spooled is None:
        return state
    try:
        file_at = os.stat(state_path).st_mtime
    except OSError:
        file_at = None
    spool_state, saved_at = spooled
    if file_at is None or saved_at >= file_at:
        return spool_state
    return state


def _settle_state(data_dir: str, now: float, state_path: str,
                  state: dict) -> bool:
    """Re-attack V (2026-09-22, B2.5): save the state, and when the disk
    refuses, do not drop it on the floor — run_check ignored the False
    and every tick then loaded the OLD state: each pending feed gap was
    "new" again (one soft row per tick, all gaps re-announced), the
    was-pending memory never persisted so the ended row was never said,
    and nothing named the failure. Now: the state is spooled to tmpfs
    (loaded back by the next tick while it is newer than the file), the
    log names the failure every tick, and the human hears it once — one
    soft row when it starts, one clear row when the file saves again.
    Returns True when pulse-state.json itself landed."""
    since = _num(state.pop(STATE_UNSAVABLE_KEY, None))
    if _save_state(state_path, state):
        _drop_state_spool(data_dir)
        if since is not None:
            msg = (f"{STATE_FILE} saved again after "
                   f"{max(0.0, now - since) / 60:.0f}m unsavable")
            _log(data_dir, now, "pulse-state-unsavable cleared: " + msg)
            _alert(data_dir, {
                "kind": "pulse", "status": "clear", "at": now,
                "failures": ["pulse-state-unsavable"],
                "detail": {"pulse-state-unsavable": msg},
                "action": "alert-only"})
        return True
    first = since is None
    since = now if first else since
    state[STATE_UNSAVABLE_KEY] = since
    spooled = _write_state_spool(data_dir, state)
    error = _last_save_error or "unknown error"
    msg = (f"{STATE_FILE} could not be saved ({error}); dedupe memory "
           + ("kept on tmpfs" if spooled
              else "LOST (tmpfs write failed too: findings may repeat)")
           + f" — unsavable since {_iso(since)}")
    _log(data_dir, now, "pulse-state-unsavable: " + msg)
    if first:
        # said once; the spooled state remembers that it was said. Plain
        # append, no webhook fallback: when the whole data dir is
        # unwritable (the D-1 shape) the HARD row already reaches the
        # human by webhook, and this row is the same sick disk
        _alert(data_dir, {
            "kind": "pulse", "status": "soft", "at": now,
            "failures": ["pulse-state-unsavable"],
            "detail": {"pulse-state-unsavable": msg},
            "action": "alert-only"})
    return False


def health_options(**over) -> dict:
    opts = dict(HEALTH_DEFAULTS)
    opts.update(over)
    return opts


def health_options_from_config(pc) -> dict:
    """Map the pulsecheck.* knobs (config.py) onto the probe options."""
    return health_options(
        enabled=bool(pc.health_alerts_enabled),
        realert_s=float(pc.health_realert_h) * 3600,
        source_fail_n=int(pc.source_fail_n),
        source_stale_x=float(pc.source_stale_x),
        source_stale_floor_s=float(pc.source_stale_floor_min) * 60,
        health_file_stale_s=float(pc.health_file_stale_min) * 60,
        inbox_oldest_s=float(pc.inbox_oldest_h) * 3600,
        inbox_pending_frac=float(pc.inbox_pending_frac),
        inbox_lost_delta=int(pc.inbox_lost_delta_alert),
        inbox_lost_window_s=float(pc.inbox_lost_window_min) * 60,
        clock_skew_s=float(pc.clock_skew_s),
        wallet_ws_silent_s=float(pc.wallet_ws_silent_s),
        disk_min_free_gb=float(pc.disk_min_free_gb),
        memory_max_gb=float(pc.memory_max_gb),
        memory_services=tuple(str(x) for x in pc.memory_services),
        unit_patterns=tuple(str(x) for x in pc.failed_unit_patterns))


def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _read_json_status(path: str) -> tuple[dict | None, str]:
    """(doc, status): "ok", "missing" (no file: the feature is off, nothing
    to judge) or "unreadable" (present but not a JSON object: a torn write,
    a corrupt stamp, a half-rotated file). The two Nones are different
    evidence (1E, 2026-09-09): missing judges nothing; unreadable is a
    finding of its own and clears nothing."""
    if not os.path.exists(path):
        return None, "missing"
    doc = _read_json(path)
    return (doc, "ok") if doc is not None else (None, "unreadable")


def _carry(ctx: dict, *keys: str) -> dict:
    """Prior findings re-asserted (same wording, same `since`) when the
    evidence that could clear them is unavailable: clearing requires a
    valid, fresh snapshot — never its absence."""
    active = ctx.get("active") or {}
    return {k: str((active.get(k) or {}).get("detail") or "carried")
            for k in keys if k in active}


# findings that only a valid, fresh discovery-health.json may clear
_DISCOVERY_FILE_FINDINGS = ("discovery-source-stale",
                            "discovery-health-clock-skew",
                            "discovery-health-stale")


def _discovery_evidence(ctx: dict, *carry_keys: str) -> tuple[dict | None,
                                                               dict]:
    """P1 (2026-09-10): ONE evidence rule for every probe that reads
    discovery-health.json. Returns (doc, carried): doc is None whenever
    nothing in the file may clear a finding — missing, unreadable,
    unstamped (review 2026-09-22, 1E: a missing, NaN, non-numeric or
    non-positive generated_at has no age, so nothing in it is known to
    be fresh), future-dated or stale — and ``carried`` re-asserts the
    caller's prior findings. The named file findings (missing/
    unreadable/invalid/skew/stale) are owned by check_discovery_sources:
    one row, not four."""
    opts, now = ctx["opts"], ctx["now"]
    doc, _status = _read_json_status(
        os.path.join(ctx["data_dir"], HEALTH_FILE))
    if doc is None:
        return None, _carry(ctx, *carry_keys)
    generated = _num(doc.get("generated_at"))
    if (generated is None or generated <= 0
            or generated > now + float(opts["clock_skew_s"])
            or now - generated > float(opts["health_file_stale_s"])):
        return None, _carry(ctx, *carry_keys)
    return doc, {}


def _block_or_carry(ctx: dict, doc: dict, name: str, *carry_keys: str,
                    empty_is_missing: bool = True) -> tuple[dict | None,
                                                            dict]:
    """The probe's own block, or (None, carried findings) when a valid
    file simply lacks it (older daemon, partial doc): its absence is
    evidence unavailable, never recovery. Silent when nothing was active.
    An EMPTY block (``sources: {}``, ``inbox: {}``) is missing too: the
    daemon never writes one, and it cannot clear a finding about a
    member or a field it no longer lists."""
    block = doc.get(name)
    if isinstance(block, dict) and (block or not empty_is_missing):
        return block, {}
    carried = _carry(ctx, *carry_keys)
    if not carried:
        return None, {}
    absent = ctx.setdefault("_blocks_missing", [])
    if name not in absent:
        absent.append(name)
    return None, {"discovery-health-block-missing":
                  f"{HEALTH_FILE} has no {', '.join(absent)} block while "
                  "findings from it are active — evidence unavailable, "
                  "nothing is cleared until a complete snapshot lands",
                  **carried}


def _num(value) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None      # NaN guard


def _free_gb(path: str) -> float | None:
    """Free gigabytes on the filesystem holding path (statvfs)."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize / 1e9


def _rss_gb(pid: int) -> float | None:
    """Resident set of one pid from /proc, in GB; None if unreadable."""
    try:
        with open(f"/proc/{int(pid)}/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return float(line.split()[1]) * 1024 / 1e9
    except (OSError, ValueError, IndexError):
        return None
    return None


def check_discovery_sources(ctx: dict) -> dict:
    opts, now = ctx["opts"], ctx["now"]
    doc, status = _read_json_status(
        os.path.join(ctx["data_dir"], HEALTH_FILE))
    if doc is None:
        if status == "missing":
            # 1E (2026-09-10): "missing" is "monitoring off" ONLY when
            # nothing ever proved the feature ran. A prior successful read
            # (baseline stamp) or a prior finding from this probe means the
            # evidence was LOST — its own finding, and the prior findings
            # are carried, exactly like the unreadable case.
            carried = _carry(ctx, *_DISCOVERY_FILE_FINDINGS)
            seen = _num((ctx.get("baseline") or {}).get(
                "discovery_health_seen_at"))
            prior = any((v or {}).get("probe") == "discovery-sources"
                        for v in (ctx.get("active") or {}).values())
            if not carried and seen is None and not prior:
                return {}                # never enabled: nothing to judge
            return {"discovery-health-missing":
                    f"{HEALTH_FILE} is gone after it was read before "
                    f"(last valid read "
                    f"{(now - seen) / 60:.1f}m ago) — discovery health "
                    "evidence is lost, not off; nothing is cleared until "
                    "a valid snapshot lands"
                    if seen is not None else
                    f"{HEALTH_FILE} is gone while discovery findings were "
                    "active — evidence lost, not off; nothing is cleared "
                    "until a valid snapshot lands",
                    **carried}
        return {"discovery-health-unreadable":
                f"{HEALTH_FILE} is present but not readable as a JSON "
                "object (torn write or corrupt file) — discovery health is "
                "unknown; nothing is cleared until a valid snapshot lands",
                **_carry(ctx, *_DISCOVERY_FILE_FINDINGS)}
    generated = _num(doc.get("generated_at"))
    if generated is None or generated <= 0:
        # review 2026-09-22 (1E): a snapshot without a valid stamp has no
        # age, so nothing in it is known to be fresh: it is not evidence.
        # A missing, NaN or non-numeric stamp used to pass every age test
        # (None compares with nothing) and a healthy-looking block then
        # cleared live source / inbox / wallet-ws alarms. Its own soft
        # finding; the prior findings carry.
        raw = doc.get("generated_at")
        return {"health-snapshot-invalid":
                f"{HEALTH_FILE} has no valid generated_at stamp "
                f"({str(raw)[:40]!r}) — its age is unknowable, so nothing "
                "in it is fresh evidence; nothing is cleared until a valid, "
                "fresh snapshot lands",
                **_carry(ctx, *_DISCOVERY_FILE_FINDINGS)}
    ctx["baseline"]["discovery_health_seen_at"] = now   # a valid read
    limit = float(opts["health_file_stale_s"])
    skew = float(opts["clock_skew_s"])
    if generated > now + skew:
        # a snapshot stamped in the future is a lie about freshness: every
        # age computed from it would come out negative (= "healthy"), so
        # nothing in it is judged at all (diagnostics.py rejects the same
        # file for the same reason)
        return {"discovery-health-clock-skew":
                f"{HEALTH_FILE} stamped {(generated - now) / 60:.1f}m in "
                f"the future (tolerance {skew:.0f}s) — clock skew between "
                "the daemon and this timer, or a corrupt stamp; nothing in "
                "the file is trusted as fresh",
                **_carry(ctx, "discovery-source-stale")}
    if now - generated > limit:
        return {"discovery-health-stale":
                f"{HEALTH_FILE} {(now - generated) / 60:.1f}m old "
                f"(limit {limit / 60:.0f}m) — the daemon stopped "
                "publishing discovery health",
                **_carry(ctx, "discovery-source-stale")}
    # P1 (2026-09-10): a valid file WITHOUT the sources block is not a
    # statement that every source is fine
    sources, missing = _block_or_carry(ctx, doc, "sources",
                                       *_DISCOVERY_FILE_FINDINGS)
    if sources is None:
        return missing
    fail_n = int(opts["source_fail_n"])
    stale_x = float(opts["source_stale_x"])
    floor = float(opts["source_stale_floor_s"])
    bad = []
    skewed = []
    for name in sorted(sources):
        src = sources[name] or {}
        failures = int(_num(src.get("failures")) or 0)
        if failures >= fail_n:
            bad.append(f"{name}: {failures} failures in a row")
            continue
        last_ok = _num(src.get("last_success_at"))
        attempt = _num(src.get("last_attempt_at"))
        lead = max((t - now for t in (last_ok, attempt) if t is not None),
                   default=0.0)
        if lead > skew:
            # a completed observation cannot lie in the future: this
            # source is NOT fresh — its age is unknowable, not zero
            skewed.append(f"{name}: last success/attempt stamped "
                          f"{lead / 60:.1f}m in the future")
            continue
        if last_ok is None:
            continue                     # never succeeded yet: young source
        due = _num(src.get("next_due_at"))
        interval = (due - attempt if attempt is not None and due is not None
                    and due > attempt else 0.0)
        allowed = max(stale_x * interval, floor)
        age = now - last_ok
        if age > allowed:
            bad.append(f"{name}: last success {age / 60:.1f}m ago "
                       f"(limit {allowed / 60:.0f}m)")
    out = {}
    if skewed:
        out["discovery-health-clock-skew"] = (
            "; ".join(skewed) + f" (tolerance {skew:.0f}s) — clock skew, "
            "not fresh")
    if bad:
        out["discovery-source-stale"] = "; ".join(bad)
    return out


def check_inbox(ctx: dict) -> dict:
    opts, now, baseline = ctx["opts"], ctx["now"], ctx["baseline"]
    # P1 (2026-09-10): missing / unreadable / stale / future-dated file,
    # or a file without the inbox block, clears nothing here (the rule
    # used to cover the sources probe only: a stale file with a healthy-
    # looking inbox block cleared a locked-inbox alarm)
    doc, carried = _discovery_evidence(
        ctx, "discovery-inbox-pressure", "discovery-inbox-locked")
    if doc is None:
        return carried
    inbox, missing = _block_or_carry(
        ctx, doc, "inbox", "discovery-inbox-pressure",
        "discovery-inbox-locked")
    if inbox is None:
        return missing
    out = {}
    # P8 (2026-09-10): rows that failed validation at load were set
    # aside in a sidecar and counted — said once per load stamp
    rejected = int(_num(inbox.get("rows_rejected_at_load")) or 0)
    rejected_at = _num(inbox.get("rejected_at"))
    if (rejected > 0 and rejected_at
            and rejected_at != _num(baseline.get("inbox_rejected_at"))):
        baseline["inbox_rejected_at"] = rejected_at
        out["inbox-rows-rejected"] = (
            f"{rejected} inbox row(s) failed validation at load and were "
            f"set aside in {str(inbox.get('rejected_rows_file') or '?')[:128]}"
            " — not pending, not silently dropped; inspect the sidecar")
    # K3 (2026-09-10): a store that cannot load or cannot persist is a
    # LOCKED inbox — every nomination refused or held in RAM only — and
    # it was invisible here (the file kept saying pending 0, lost 0).
    locked = []
    if inbox.get("load_error"):
        locked.append(f"load error: {str(inbox['load_error'])[:120]}")
    if inbox.get("persistence_error"):
        locked.append(
            f"persist error: {str(inbox['persistence_error'])[:120]}")
    if inbox.get("persistence_dirty") is True:
        locked.append("unsaved rows held in memory (dirty)")
    if locked:
        out["discovery-inbox-locked"] = (
            "; ".join(locked) + " — the durable inbox is mutation-locked: "
            "nominations are refused or RAM-only until it persists again")
    # a corrupt file the store quarantined and rebuilt at load: said once
    quarantined_at = _num(inbox.get("quarantined_at"))
    if (quarantined_at
            and quarantined_at != _num(baseline.get("inbox_quarantined_at"))):
        baseline["inbox_quarantined_at"] = quarantined_at
        out["discovery-inbox-rebuilt"] = (
            f"inbox file was corrupt and moved to "
            f"{str(inbox.get('quarantined') or '?')[:128]}; "
            f"{int(_num(inbox.get('salvaged_rows')) or 0)} rows salvaged, "
            "the store rebuilt itself — inspect the quarantined file")
    parts = []
    oldest = _num(inbox.get("oldest_age_s"))
    limit = float(opts["inbox_oldest_s"])
    if oldest is not None and oldest > limit:
        parts.append(f"oldest pending {oldest / 3600:.1f}h "
                     f"(limit {limit / 3600:.0f}h)")
    pending = _num(inbox.get("pending"))
    max_items = _num(inbox.get("max_items"))
    if (pending is not None and max_items and max_items > 0
            and pending >= float(opts["inbox_pending_frac"]) * max_items):
        parts.append(f"pending {int(pending)}/{int(max_items)}")
    if inbox.get("saturated") is True:
        parts.append("saturated")
    lost = _num(inbox.get("lost_total"))
    if lost is not None:
        # 2026-09-09: lost_total is monotonic (3,009 live, ~+10 per tick),
        # so "grew since last tick" fired every 5 minutes forever. Judge
        # the RATE: items lost inside the window, from a bounded ring of
        # (t, lost_total) samples kept in the pulse state.
        window = float(opts["inbox_lost_window_s"])
        threshold = float(opts["inbox_lost_delta"])
        samples = baseline.get("lost_samples")
        if not isinstance(samples, list):
            samples = []
        samples = [s for s in samples
                   if isinstance(s, list) and len(s) == 2
                   and _num(s[0]) is not None and _num(s[1]) is not None
                   and now - float(s[0]) <= window]
        oldest = min(samples, key=lambda s: float(s[0])) if samples else None
        delta = (lost - float(oldest[1])) if oldest is not None else 0.0
        if delta >= threshold and threshold > 0:
            parts.append(f"lost +{int(delta)} in {window / 60:.0f}m "
                         f"(limit {threshold:.0f})")
        samples.append([now, lost])
        baseline["lost_samples"] = samples[-max(2, int(window // 240) + 1):]
        baseline["lost_total"] = lost
        if parts:
            parts.append(f"lost_total {int(lost)}")
    if parts:
        out["discovery-inbox-pressure"] = ", ".join(parts)
    return out


GAP_PENDING_STATES = ("open", "recovery-pending")
_FEED_GAP_ENDED_MEMORY = 400          # gap ids whose end was already said


def _feed_gap_keys(ctx: dict) -> tuple[str, ...]:
    """The probe's carry set: its aggregate keys plus every per-gap
    pending key still active (the one-shot ended keys are never carried
    — they were said once, on purpose)."""
    active = ctx.get("active") or {}
    return ("feed-gap", "feed-gaps-corrupt",
            *sorted(k for k in active if k.startswith("feed-gap:")))


def check_feed_gaps(ctx: dict) -> dict:
    """Contract attack 2026-09-21 (record T, #42): the finding used to
    fire only when the ALL-states "unrecovered" count rose; the 200-row
    ledger is pinned by partial rows (every partial counted), so a new
    gap evicted an old partial row and the count never moved — no
    wallet-ws outage since 09-11 reached the human. Now the finding is
    per gap id, by transition: ``feed-gap:<id>`` while a gap is open or
    recovery-pending (one SOFT row when it first appears, holding after,
    carried while the ledger is unreadable), and ``feed-gap-ended:<id>``
    exactly once when a gap this probe reported pending reaches a
    terminal state (with the reason) or leaves the ledger. Both are
    event keys: their disappearance is never a "health-clear" row. The
    irrecoverable total still alerts on a rise, under ``feed-gap``."""
    baseline = ctx["baseline"]
    now = float(ctx.get("now") or time.time())
    doc, status = _read_json_status(
        os.path.join(ctx["data_dir"], GAPS_FILE))
    if doc is None:
        if status == "unreadable":
            return _carry(ctx, *_feed_gap_keys(ctx))
        # K9 (2026-09-10): the same rule as the health file — "missing"
        # is "monitoring off" ONLY when nothing ever proved the ledger
        # existed; after a prior read (baseline) or a prior finding the
        # evidence was LOST, and a lost ledger clears nothing.
        carried = _carry(ctx, *_feed_gap_keys(ctx))
        seen = ("unrecovered_gaps" in baseline
                or "irrecoverable_total" in baseline)
        if not carried and not seen:
            return {}
        return {"feed-gaps-missing":
                f"{GAPS_FILE} is gone after it was read before — feed-gap "
                "evidence is lost, not off; nothing is cleared until a "
                "valid ledger lands", **carried}
    out = {}
    marker = doc.get("quarantined")
    if isinstance(marker, dict):
        # P2 (2026-09-10): the ledger found its snapshot corrupt at boot,
        # moved it aside and rebuilt itself (WAL mirror + salvage); the
        # marker rides every snapshot this process writes — standing
        # until a daemon restart on a clean file
        out["feed-gaps-corrupt"] = (
            f"{GAPS_FILE} was corrupt at load "
            f"({str(marker.get('reason') or '?')[:80]}) and moved to "
            f"{str(marker.get('file') or '(no file)')[:128]}; "
            f"{int(_num(marker.get('salvaged_rows')) or 0)} rows salvaged "
            f"from the torn text, {int(_num(marker.get('rows')) or 0)} "
            "rows live after the WAL replay — inspect the quarantined file")
    gaps = [g for g in (doc.get("gaps") or [])
            if isinstance(g, dict) and g.get("id") is not None]
    by_id = {str(g.get("id")): g for g in gaps}
    pending = {gid: g for gid, g in by_id.items()
               if str(g.get("state")) in GAP_PENDING_STATES}
    events = ctx.setdefault("events", set())
    for gid, g in sorted(pending.items()):
        started = _num(g.get("started_at"))
        age = (f"{max(0.0, now - started) / 60:.0f}m ago"
               if started is not None else "start unknown")
        boundary = g.get("boundary") if isinstance(
            g.get("boundary"), dict) else {}
        behind = _num(boundary.get("wallets"))
        key = f"feed-gap:{gid}"
        out[key] = (
            f"{str(g.get('feed') or '?')[:32]} gap {gid[:96]} "
            f"({str(g.get('shard') or '?')[:48]}) is "
            f"{str(g.get('state'))[:24]}, started {age}"
            + (f", {int(behind)} wallets behind" if behind is not None
               else "")
            + " — replay owed until a terminal state is recorded")
        events.add(key)
    # gaps this probe once reported pending that are pending no more:
    # said once, terminal reason and all, then never again
    was_pending = baseline.get("feed_gap_pending")
    was_pending = [str(x) for x in was_pending] if isinstance(
        was_pending, list) else []
    ended_said = baseline.get("feed_gap_ended")
    ended_said = [str(x) for x in ended_said] if isinstance(
        ended_said, list) else []
    for gid in was_pending:
        if gid in pending or gid in ended_said:
            continue
        key = f"feed-gap-ended:{gid}"
        g = by_id.get(gid)
        if g is None:
            out[key] = (f"gap {gid[:96]} left the ledger while it was "
                        "still pending — no terminal state was recorded "
                        "for it (evicted or rewritten)")
        else:
            rows = int(_num(g.get("recovered_rows")) or 0)
            started = _num(g.get("started_at"))
            took = (f" after {max(0.0, now - started) / 3600:.1f}h"
                    if started is not None else "")
            out[key] = (
                f"{str(g.get('feed') or '?')[:32]} gap {gid[:96]} ended "
                f"{str(g.get('state'))[:24]}/"
                f"{str(g.get('reason') or '-')[:64]}{took}, "
                f"{rows} rows replayed")
        events.add(key)
        ended_said.append(gid)
    baseline["feed_gap_pending"] = sorted(pending)
    baseline["feed_gap_ended"] = ended_said[-_FEED_GAP_ENDED_MEMORY:]
    baseline["unrecovered_gaps"] = len(pending)
    irrecoverable = int(_num(doc.get("irrecoverable_total")) or 0)
    prev = _num(baseline.get("irrecoverable_total"))
    if prev is not None and irrecoverable > prev:
        out["feed-gap"] = (f"irrecoverable {int(prev)}->{irrecoverable} "
                           f"(of {len(gaps)} gaps on file)")
    baseline["irrecoverable_total"] = irrecoverable
    return out


def check_failed_units(ctx: dict) -> dict:
    patterns = list(ctx["opts"]["unit_patterns"])
    proc = ctx["runner"](
        ["systemctl", "--user", "list-units", *patterns, "--state=failed",
         "--no-legend", "--plain"], capture_output=True, text=True,
        timeout=30)
    names = [line.split()[0] for line in (proc.stdout or "").splitlines()
             if line.strip()]
    if not names:
        return {}
    return {"unit-failed": f"{len(names)} failed: " + ", ".join(names)}


def check_disk(ctx: dict) -> dict:
    free = _free_gb(ctx["data_dir"])
    limit = float(ctx["opts"]["disk_min_free_gb"])
    if free is None or free >= limit:
        return {}
    return {"disk-low": f"{free:.1f} GB free on the data/ filesystem "
                        f"(limit {limit:.0f} GB)"}


def check_memory(ctx: dict) -> dict:
    limit = float(ctx["opts"]["memory_max_gb"])
    over = []
    for service in ctx["opts"]["memory_services"]:
        proc = ctx["runner"](
            ["systemctl", "--user", "show", service, "-p", "MainPID",
             "--value"], capture_output=True, text=True, timeout=30)
        try:
            pid = int((proc.stdout or "0").strip() or 0)
        except ValueError:
            pid = 0
        if pid <= 0:
            continue
        rss = _rss_gb(pid)
        if rss is not None and rss > limit:
            over.append(f"{service} {rss:.1f} GB")
    if not over:
        return {}
    return {"memory-high": f"RSS over {limit:.0f} GB: " + ", ".join(over)}


def check_wallet_ws(ctx: dict) -> dict:
    """An OPEN wallet socket that pushes nothing (2026-09-09, 1E): the
    daemon writes its liveness into the health snapshot; connected with
    no frame past wallet_ws_silent_s is a dead stream the gap ledger
    cannot see (no disconnect ever fires). The age in the file is as-of
    its stamp, so the file's own age is added."""
    opts, now = ctx["opts"], ctx["now"]
    # P1 (2026-09-10): the same evidence rule as every other probe
    doc, carried = _discovery_evidence(ctx, "wallet-ws-silent")
    if doc is None:
        return carried
    block, missing = _block_or_carry(ctx, doc, "wallet_ws",
                                     "wallet-ws-silent")
    if block is None:
        return missing                   # absent (older daemon / ws off):
                                         # carries, never invents
    if block.get("connected") is not True:
        return {}                        # disconnected: the gap path's job
    # K4 (2026-09-10): liveness is DATA (logsNotification pushes); an
    # ack/error-only stream reads as silent. Older snapshots carry only
    # last_message_age_s, which the daemon now stamps on pushes too.
    age = _num(block.get("last_push_age_s"))
    if age is None:
        age = _num(block.get("last_message_age_s"))
    if age is None:
        return {}                        # just connected, nothing to age yet
    generated = _num(doc.get("generated_at"))
    if generated is not None and now > generated:
        age += now - generated
    limit = float(opts["wallet_ws_silent_s"])
    if limit <= 0 or age <= limit:
        return {}
    return {"wallet-ws-silent":
            f"wallet WS connected (generation "
            f"{int(_num(block.get('generation')) or 0)}, "
            f"{int(_num(block.get('notifications')) or 0)} pushes) but no "
            f"data push for {age / 60:.1f}m (limit {limit / 60:.0f}m) — an open "
            "but silent stream; polling is the only wallet coverage"}


def check_fomo(ctx: dict) -> dict:
    """Cat-2 recheck 2026-09-24 (record AD): the Fomo sidecars log in
    themselves; the daemon only reads their files and relays the
    collector's own authentication reading and the feed's socket count
    into category2-health.json. A collector on auth-error, or a feed
    with no connected socket for longer than fomo_dead_s, is a dead
    evidence source that bouncing a unit cannot fix (a bounce cannot log
    in): alert only, by transition, and the prior finding carries while
    the file is missing, unreadable, unstamped, future-dated, stale or
    has no fomo block — clearing needs a valid, fresh reading."""
    opts, now, baseline = ctx["opts"], ctx["now"], ctx["baseline"]
    doc, _status = _read_json_status(
        os.path.join(ctx["data_dir"], CATEGORY2_HEALTH_FILE))
    if doc is None:
        return _carry(ctx, "fomo-dead")
    generated = _num(doc.get("generated_at"))
    if (generated is None or generated <= 0
            or generated > now + float(opts["clock_skew_s"])
            or now - generated > float(opts["health_file_stale_s"])):
        return _carry(ctx, "fomo-dead")
    block = doc.get("fomo")
    if not isinstance(block, dict) or not block:
        return _carry(ctx, "fomo-dead")     # flag dark / older daemon
    file_age = max(0.0, now - generated)
    auth = block.get("fomo_auth")
    auth = auth if isinstance(auth, dict) else {}
    auth_status = auth.get("status")
    sockets = _num(block.get("feed_connected_sockets"))
    reasons = []
    if auth_status == "auth-error":
        age = _num(auth.get("age_s"))
        said = (f" (its reading {(age + file_age) / 60:.1f}m old)"
                if age is not None else "")
        reasons.append("the HTTP collector reports auth-error" + said)
    if sockets is not None and sockets <= 0:
        since = _num(baseline.get(FOMO_ZERO_SINCE_KEY))
        if since is None or since > generated:
            since = generated
            baseline[FOMO_ZERO_SINCE_KEY] = since
        zero_for = now - since
        limit = float(opts["fomo_dead_s"])
        if limit > 0 and zero_for > limit:
            reasons.append(
                f"the WS feed has 0 connected sockets for "
                f"{zero_for / 60:.1f}m (limit {limit / 60:.0f}m)")
    elif sockets is not None:
        baseline.pop(FOMO_ZERO_SINCE_KEY, None)   # a socket was SEEN
    # record AE (2026-09-24): a null socket count (feed snapshot missing)
    # leaves the zero-since clock alone — an outage's age never restarts
    # because one tick could not count
    if not reasons:
        # record AE: a fresh file with a fomo block can still say nothing
        # about the units — collector reading "unknown" (its health file
        # missing / torn) or absent, or a null socket count. Recovery is
        # only confirmed by a full reading: login ok / auth-error AND a
        # numeric socket count. Anything less carries the prior finding.
        if auth_status not in ("ok", "auth-error") or sockets is None:
            return _carry(ctx, "fomo-dead")
        return {}
    store = block.get("store") if isinstance(block.get("store"), dict) \
        else {}
    newest = _num(store.get("newest_row_age_s"))
    tail = (f"; newest store row {(newest + file_age) / 3600:.1f}h old"
            if newest is not None else "")
    return {"fomo-dead":
            "Fomo evidence is dead: " + "; ".join(reasons) + tail
            + " — alert only, bouncing a unit cannot log in; the Fomo "
            "units need the owner's re-login"}


HEALTH_CHECKS = {
    "discovery-sources": check_discovery_sources,
    "inbox": check_inbox,
    "wallet-ws": check_wallet_ws,
    "fomo": check_fomo,
    "feed-gaps": check_feed_gaps,
    "units": check_failed_units,
    "disk": check_disk,
    "memory": check_memory,
}


def run_health_checks(data_dir: str, *, now: float, runner, state: dict,
                      opts: dict) -> dict:
    """Run every probe (each in its own try/except), then decide what to say
    by transition against state["health"]. Pure apart from mutating state;
    the rows it returns are for the caller to append. Never touches systemd
    beyond read-only list/show calls."""
    hstate = state.get("health")
    if not isinstance(hstate, dict):
        hstate = {}
        state["health"] = hstate
    baseline = hstate.get("baseline")
    if not isinstance(baseline, dict):
        baseline = {}
        hstate["baseline"] = baseline
    active = hstate.get("active")
    if not isinstance(active, dict):
        active = {}
    ctx = {"data_dir": data_dir, "now": now, "runner": runner, "opts": opts,
           "baseline": baseline, "active": active,
           # #42 (2026-09-21): keys a probe names here are EVENTS — said
           # when they appear, never announced as "cleared" when they go
           "events": set()}
    findings: dict[str, str] = {}
    errors: dict[str, str] = {}
    owner: dict[str, str] = {}
    for name, probe in HEALTH_CHECKS.items():
        try:
            out = probe(ctx) or {}
        except Exception as e:           # one broken probe, not the stage
            errors[name] = f"{type(e).__name__}: {e}"
            # 1E (2026-09-09): a probe that could not run is missing
            # evidence, not recovery — its own prior findings stand
            out = {k: str((v or {}).get("detail") or "carried")
                   for k, v in active.items()
                   if (v or {}).get("probe") == name}
        for k in out:
            owner.setdefault(k, name)
        findings.update(out)

    realert_s = float(opts["realert_s"])
    new = [k for k in findings if k not in active]
    due = [k for k in findings if k in active and
           now - float((active[k] or {}).get("last_alert_at") or 0)
           >= realert_s]
    events = set(ctx["events"])
    cleared = sorted(k for k in active if k not in findings
                     and not (active[k] or {}).get("event"))
    alert_kinds = sorted(new + due)
    rows = []
    if alert_kinds:
        rows.append({"kind": "pulse", "status": "soft", "at": now,
                     "failures": alert_kinds,
                     "detail": {k: findings[k] for k in alert_kinds},
                     "action": "alert-only", "health": True})
    if cleared:
        rows.append({"kind": "pulse", "status": "soft", "at": now,
                     "failures": ["health-clear"],
                     "detail": {"health-clear":
                                "cleared: " + ", ".join(cleared)},
                     "action": "alert-only", "health": True})
    next_active = {}
    for k, msg in findings.items():
        prev = active.get(k) or {}
        next_active[k] = {
            "since": prev.get("since", now),
            "last_alert_at": (now if k in alert_kinds
                              else prev.get("last_alert_at", now)),
            "detail": msg,
            "probe": owner.get(k, prev.get("probe"))}
        if k in events or prev.get("event"):
            next_active[k]["event"] = True
    hstate["active"] = next_active
    hstate["last_run_at"] = now
    return {"findings": findings, "errors": errors, "rows": rows,
            "new": sorted(new), "realerted": sorted(due), "cleared": cleared}


def _health_stage(data_dir: str, now: float, runner, state: dict,
                  opts: dict | None, result: dict) -> None:
    """Soft stage: runs after the hard verdict is final, writes alert rows
    and log lines, and can change nothing else — any exception ends up in
    result["health"]["errors"], never in the caller."""
    result["health"] = None
    if not opts or not opts.get("enabled"):
        return
    try:
        out = run_health_checks(data_dir, now=now, runner=runner,
                                state=state, opts=opts)
    except Exception as e:
        err = f"{type(e).__name__}: {e}"
        result["health"] = {"findings": {}, "errors": {"stage": err},
                            "alerted": 0, "new": [], "cleared": []}
        _log(data_dir, now, f"HEALTH stage error: {err}")
        return
    alerted = sum(1 for row in out["rows"] if _alert(data_dir, row))
    for kind, msg in out["findings"].items():
        tag = ("new" if kind in out["new"] else
               "re-alert" if kind in out["realerted"] else "holding")
        _log(data_dir, now, f"HEALTH {kind}: {msg} — {tag}, alert only")
    for kind in out["cleared"]:
        _log(data_dir, now, f"HEALTH {kind}: cleared")
    for name, err in out["errors"].items():
        _log(data_dir, now, f"HEALTH check {name} error: {err}")
    if not out["findings"] and not out["errors"]:
        _log(data_dir, now, "HEALTH ok")
    result["health"] = {"findings": out["findings"], "errors": out["errors"],
                        "alerted": alerted, "new": out["new"],
                        "cleared": out["cleared"]}


def preview_health(data_dir: str, *, now: float | None = None,
                   runner=subprocess.run, opts: dict | None = None) -> dict:
    """Run the probes against the live files and report — no state save, no
    alert row, no log line. For `--health-preview` and for eyeballing what
    the knob would say before flipping it."""
    now = time.time() if now is None else now
    state = json.loads(json.dumps(
        _load_state(os.path.join(data_dir, STATE_FILE))))    # deep copy
    out = run_health_checks(data_dir, now=now, runner=runner,
                            state=state, opts=health_options(
                                **{**(opts or {}), "enabled": True}))
    return {"findings": out["findings"], "errors": out["errors"],
            "would_alert": out["rows"], "cleared": out["cleared"],
            "baseline_after": state["health"].get("baseline", {})}


def _trading_dead(data_dir: str, now: float, state: dict, *,
                  dead_s: float, sources_wanted, skew_s: float,
                  market_hosts=DEFAULT_TRADING_DEAD_MARKET_HOSTS) -> tuple[
                      bool | None, str]:
    """HARD probe (2026-09-21, audit record A): the daemon loop is alive
    (radar/state fresh, unit active) but the MARKET has not answered for
    dead_s. That was the nine-day signature: 100 phantom connections in
    the shared pool, every call a PoolTimeout, every artifact fresh,
    every restart-capable check green.

    Evidence (cold attack D1, 2026-09-21): the verdict needs BOTH
      - a market host (market_hosts) with a 2xx success inside dead_s in
        discovery-health.json's `http` block, and
      - the market sources rule: one of sources_wanted succeeded inside
        dead_s (when a `sources` block lists any of them);
    either one failing = dead. An older daemon without an http block is
    judged by the sources rule alone. A young daemon (started less than
    dead_s ago) with no market success since it started gets grace ONLY
    while the previous verdict was not dead: a dead verdict from before a
    restart is carried until something on the market succeeds, so a
    crash-restart loop never hides a dead market (D1.9). Missing,
    unreadable, stale or future-dated evidence CARRIES the previous
    verdict (Cat-1 round 3, 1E) — it never reads as healthy, and a dead
    verdict is only cleared by a valid, fresh snapshot with a recent
    market success. Returns (dead, detail); dead is None for
    `evidence-unavailable` (cold attack D-2, below)."""
    prev = state.get(TRADING_DEAD_KEY)
    prev = prev if isinstance(prev, dict) else None
    prev_dead = bool(prev and prev.get("dead"))
    # cold attack D-2 (2026-09-21): an EMPTY state is verdict memory LOST
    # (pulse-state.json missing or corrupt), not "nothing was ever dead"
    # — a state file from a prior run that simply holds no verdict is
    # memory that says nothing was dead, and stays silent (pinned by
    # tests/test_pulse_trading_dead.py).
    memory_lost = not state

    def carry(why: str) -> tuple[bool, str]:
        if not prev_dead:
            return False, ""                 # nothing dead to carry
        return True, f"{prev.get('detail') or 'trading dead'} — carried: {why}"

    def judge(dead: bool, detail: str) -> tuple[bool, str]:
        state[TRADING_DEAD_KEY] = {"dead": dead, "detail": detail,
                                   "at": now,
                                   "since": ((prev or {}).get("since", now)
                                             if dead and prev_dead else now)}
        return dead, detail

    def silence(since: float | None) -> None:
        """D3.1: remember (or, on a success, forget) when the current
        no-market-success streak began — state file and tmpfs both."""
        if since is None:
            state.pop(MARKET_SILENT_KEY, None)
        else:
            state[MARKET_SILENT_KEY] = since
        _write_market_silent_stamp(data_dir, since)

    doc, status = _read_json_status(os.path.join(data_dir, HEALTH_FILE))
    if doc is None:
        if status == "unreadable" and memory_lost:
            # cold attack D-2 (2026-09-21): memory lost AND the evidence
            # unreadable = there is nothing to carry and nothing to judge;
            # the old rule read that as healthy. It is a HARD finding of
            # its own, evidence-unavailable: ALERT-ONLY, never a restart —
            # restarting on evidence nobody can read, with no dead verdict
            # on record, could loop a healthy daemon every hour.
            return None, (f"{HEALTH_FILE} is present but unreadable (torn "
                          f"write or corrupt file) and {STATE_FILE} holds no "
                          "verdict memory (missing or corrupt) — the trading "
                          "verdict cannot be carried or judged; nothing reads "
                          "as healthy until a valid snapshot lands")
        return carry(f"{HEALTH_FILE} {status}")
    generated = _num(doc.get("generated_at"))
    if generated is None:
        return carry(f"{HEALTH_FILE} has no generated_at stamp")
    if generated > now + skew_s:
        return carry(f"{HEALTH_FILE} stamped {(generated - now) / 60:.1f}m "
                     "in the future")
    if now - generated > dead_s:
        return carry(f"{HEALTH_FILE} {(now - generated) / 60:.1f}m old "
                     "(daemon stopped publishing)")

    # the sources rule (shared by both daemon shapes): None = the block
    # cannot judge (absent, or none of the wanted sources listed)
    sources = doc.get("sources")
    sources_ok: bool | None = None
    sources_why = ""
    if isinstance(sources, dict):
        wanted = [n for n in sources_wanted if n in sources]
        if wanted:
            stamps, per = [], []
            for name in wanted:
                t = _num((sources[name] or {}).get("last_success_at"))
                if t is None:
                    per.append(f"{name} never")
                else:
                    stamps.append(t)
                    per.append(f"{name} {(now - t) / 60:.1f}m ago")
            newest = max(stamps) if stamps else None
            if newest is not None and newest > now + skew_s:
                return carry("market source stamped in the future")
            sources_ok = newest is not None and now - newest < dead_s
            sources_why = (f"no market-source success for "
                           f"{((now - newest) if newest is not None else 0) / 60:.1f}m"
                           if newest is not None else
                           "no market-source success recorded"
                           ) + f": {', '.join(per)}"

    http = doc.get("http")
    if isinstance(http, dict) and http:
        hosts = http.get("hosts")
        hosts = hosts if isinstance(hosts, dict) else {}
        market = {h: t for h, t in ((str(h), _num(v))
                                    for h, v in hosts.items())
                  if t is not None and h in set(market_hosts)}
        started = _num(http.get("started_at"))
        all_stamps = [t for t in (_num(v) for v in hosts.values())
                      if t is not None] + ([started] if started else [])
        if not all_stamps:
            return carry("http block carries no time stamps")
        if max(all_stamps) > now + skew_s:
            return carry("http block stamped in the future")
        newest_market = max(market.values()) if market else None
        market_ok = newest_market is not None and now - newest_market < dead_s
        success_since_start = (started is not None
                               and newest_market is not None
                               and newest_market >= started)
        if market_ok or success_since_start:
            silence(None)                # the market answered this process
        if market_ok and sources_ok is not False:
            return judge(False, "")
        # not healthy. Grace for a young daemon: only while nothing on
        # the market has succeeded since it started AND the verdict it
        # inherited was not dead — a carried dead verdict stays dead
        # until a real success clears it (the restart cap governs).
        # cold attack D3.1 (round 4): "young" is judged against the START
        # OF THE STREAK, not this process's started_at. A daemon that
        # dies and is restarted by systemd every N < dead_s minutes reset
        # started_at every time and was granted grace forever; the human
        # was never told the market had not answered for hours. The
        # streak start is the earliest started_at seen with no success
        # since start, kept in pulse-state.json and on tmpfs (a full
        # disk cannot save the state file); a real success clears it.
        if started is not None and not success_since_start:
            since = _num(state.get(MARKET_SILENT_KEY))
            stamp = _read_market_silent_stamp(data_dir)
            candidates = [t for t in (since, stamp, started)
                          if t is not None and t <= now + skew_s]
            streak_since = min(candidates) if candidates else started
            if streak_since != since:
                silence(streak_since)
        else:
            streak_since = None
        young = (streak_since is not None
                 and 0 <= now - streak_since < dead_s)
        if young and not success_since_start and not prev_dead:
            return carry(f"daemon started {(now - started) / 60:.1f}m ago "
                         f"(no market success for "
                         f"{(now - streak_since) / 60:.1f}m across restarts), "
                         "no market success yet")
        rebuilds = int(_num(http.get("rebuilds")) or 0)
        parts = []
        if not market_ok:
            parts.append(
                (f"no 2xx from a market host for "
                 f"{(now - newest_market) / 60:.1f}m" if newest_market
                 else "no 2xx from any market host since start")
                + f" ({', '.join(sorted(market_hosts))})")
        if sources_ok is False:
            parts.append(sources_why)
        return judge(True, (
            f"{'; '.join(parts)} (limit {dead_s / 60:.0f}m; hosts answering "
            f"{', '.join(sorted(str(h) for h in hosts)) or 'none yet'}; "
            f"pool rebuilds {rebuilds}) while radar/state stay fresh — "
            "loop alive, market unreachable"))
    if not isinstance(sources, dict):
        return carry("no http block and no sources block")
    if sources_ok is None:
        return carry("none of the market sources "
                     f"({', '.join(sources_wanted)}) is listed")
    if sources_ok:
        return judge(False, "")
    if "never" in sources_why and " ago" not in sources_why:
        return carry("market sources carry no success stamp yet")
    return judge(True, (
        f"{sources_why} (limit {dead_s / 60:.0f}m) — older daemon "
        "without an http block; loop alive, market unreachable"))

# ---------------------------------------------------------------------------
# CAT-1 TRUTH (2026-09-21, after cold-attack round 5): the daily line the
# owner reads in ten seconds. Computed READ-ONLY from the running bot's own
# records for the last 24 h; every number names the file it came from.
# Sent once per local day on the first tick after CAT1_AFTER_LOCAL (the
# morning brief lands at 08:35), as a kind:"pulse" row the Discord pusher
# renders as "CAT-1 TRUTH — <date>", plus one pulse.log line and
# data/cat1-truth-latest.json (the only file it writes besides the alert
# row; the next day's block delta reads it). `--cat1-truth` prints the same
# line now and writes nothing.
#
# Verdict rules, one per area (the code below follows these comments):
#   wallet   LEAK  any irrecoverable (irrecoverable-sig, poll-gap
#                  irrecoverable), stale-window baseline, cursor-store
#                  reset, owed-overflow or baseline-no-cursor row > 0
#            WATCH poll-gap strikes, stale-event marks or
#                  transaction-process-error rows > 0
#            CLEAN otherwise
#   dupes    WATCH any trader duplicate-signature refusal > 0 (the guard
#                  held, but something upstream delivered twice)
#            CLEAN otherwise (never LEAK: a refusal is the guard working)
#   blocks   LEAK  a block reason outside the three earned classes
#                  (creator-rugged-Nx / creator-N-dead-launches /
#                  funder-backed-N-rugs) — an unearned refusal
#            WATCH blocked.json missing or unreadable (the gate fails
#                  open unseen), or the map SHRANK since the last snapshot
#            CLEAN otherwise
#   http     EVIDENCE-MISSING  discovery-health.json missing, unreadable,
#                  without an http block or older than CAT1_HEALTH_STALE_S,
#                  or pulse.log missing/unreadable (residual 1E,
#                  2026-09-22: a gone source used to count as zero and the
#                  area read CLEAN); the alerts file is written only when
#                  there is something to say, so its absence is a quiet day
#            LEAK  trading-dead fired (pulsecheck HARD or the trade
#                  watchdog), evidence-unavailable, spooled HARD rows
#                  replayed, or the watchdog's state-unsavable row
#            WATCH the layer healed itself: rebuilds, phantoms, timeouts
#                  or host saturation > 0
#            CLEAN otherwise
#   trading  LEAK  ledger.jsonl or trader_state.json missing/unreadable
#            WATCH no open in the window
#            CLEAN otherwise
#   budget   (Category 3 part 1, 2026-09-25) real calls vs charged calls
#                  per provider host for today's UTC day: real = the
#                  events table (one row per physical call), charged =
#                  the grading governor's per-host tally in
#                  grading-spent.json, written from the same publish path
#            EVIDENCE-MISSING  the book or the db unreadable, or the db
#                  holds no api row today (events writer dead)
#            WATCH any host's gap over CAT1_BUDGET_GAP_PCT; a book for
#                  another day; a book with no per-host tally (a governor
#                  built before this part)
#            CLEAN otherwise, and when there is no book at all (the
#                  governor is off: nothing to judge)
#   roster   (Category 3 part 3, 2026-09-25) one roster row per wallet:
#                  counts per tier, today's moves by rule name, leaks
#            LEAK  a wallet in a membership file (tracked / sensors /
#                  slow / watch-tier / own-ws / manual-wallets) or in the
#                  daemon's last leak check with no LIVE roster row;
#                  roster.json missing while membership files exist
#            WATCH any move today named "save-reconcile:*" (a tier change
#                  no site named — the safety net caught it)
#            EVIDENCE-MISSING roster.json unreadable
#            CLEAN otherwise, and when there is no roster and no
#                  membership file at all (nothing to judge)
#   discovery (Category 3 part 2, 2026-09-25) per source, today (UTC):
#                  proposals in = graded + benched + refused + dropped
#            LEAK  any source whose proposals did not all end (missing
#                  > 0), or ended more than once (missing < 0)
#            EVIDENCE-MISSING the tally unreadable
#            CLEAN otherwise, and when no proposal was made today
#   copy_grade (Category 3 part 4a/4b, 2026-09-25) the copy grade on the
#                  roster rows: leaders graded / passing / failing /
#                  small-sample, moves today by copy-grade rule (demoted,
#                  comebacks), demoted total; the week-after check: p60
#                  result of demoted leaders' shadow marks since their
#                  demotion vs kept leaders' live closes in the last 7 d
#            WATCH a failing grade still in the leader tier; or, with 10+
#                  on both sides, demoted leaders' shadow beating kept
#                  leaders' live closes (the grade would be wrong)
#            EVIDENCE-MISSING roster.json unreadable
#            CLEAN otherwise, and before the first grade (state off)
#   fomo_taps (Category 3 part 6, 2026-09-25; read from
#                  fomo-taps-stats.json, the taps' own day book)
#            LEAK  a decision taken on a Fomo price alone (fomo_only_opens
#                  > 0), or an exit whose firing mark came from Fomo while
#                  the mark tap was in shadow (shadow may never fire)
#            WATCH the band rejected more Fomo marks than it let win, or
#                  the day book is older than an hour while positions exist
#            CLEAN otherwise; off (CLEAN) while the file does not exist
#   overall  the worst area (LEAK > WATCH > CLEAN)
# ---------------------------------------------------------------------------

CAT1_AFTER_LOCAL = (8, 40)             # first tick at/after this LOCAL time
CAT1_WINDOW_S = 24 * 3600.0
CAT1_LATEST_FILE = "cat1-truth-latest.json"
CAT1_STATE_KEY = "cat1_truth"          # pulse-state.json: {"day", "at"}
CAT1_STAMP_PREFIX = "memehound-pulse-cat1-"   # tmpfs: the day sent
CAT1_DB_FILE = "memehound.db"
CAT1_DECISIONS_FILES = ("decisions.jsonl", "decisions.jsonl.old",
                        "decisions.jsonl.old.1")
CAT1_TAIL_BYTES = 64 * 1024 * 1024     # ledger / alerts bounded reads
CAT1_BUDGET_FILE = "grading-spent.json"    # the grading governor's day book
CAT1_BUDGET_GAP_PCT = 5.0                  # real vs charged: WATCH past this
CAT1_ROSTER_FILE = "roster.json"           # part 3: one row per wallet
CAT1_MEMBERSHIP_FILES = ("tracked.json", "sensors.json", "slow-tracked.json",
                         "watch-tier.json", "manual-wallets.json",
                         "v2/own-ws-wallets.txt")
# EVIDENCE-MISSING ranks ABOVE LEAK (audit 2026-09-21 finding 1E): the
# owner's rule is that missing evidence never reads CLEAN, and the overall
# word must never hide that the counts could not be read.
CAT1_RANK = {"CLEAN": 0, "WATCH": 1, "LEAK": 2, "EVIDENCE-MISSING": 3}
# the audit source must hold at least this share of the window (20 of 24 h)
CAT1_MIN_COVERAGE = 20.0 / 24.0
# residual 1E (2026-09-22): an http block the daemon has not rewritten for
# this long is not evidence for the day's http verdict (the daemon writes
# it every discovery tick; the watchdog's own stale limit is 30 min)
CAT1_HEALTH_STALE_S = 10 * 60.0
_CAT1_BLOCK_CLASSES = (
    ("creator-rugged", re.compile(r"^creator-rugged-\d+x$")),
    ("creator-dead-launches", re.compile(r"^creator-\d+-dead-launches$")),
    ("funder-backed-rugs", re.compile(r"^funder-backed-\d+-rugs$")),
)


def _cat1_due(now: float) -> bool:
    """True once the LOCAL wall clock has passed CAT1_AFTER_LOCAL today."""
    lt = time.localtime(now)
    return (lt.tm_hour, lt.tm_min) >= CAT1_AFTER_LOCAL


def _cat1_day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


def _short(wallet) -> str:
    return str(wallet or "")[:6]


def _cat1_block_class(reason) -> str:
    text = str(reason or "")
    for name, rx in _CAT1_BLOCK_CLASSES:
        if rx.match(text):
            return name
    return "other"


def _read_jsonl_tail(path: str, max_bytes: int = CAT1_TAIL_BYTES) -> list:
    """Rows from the last max_bytes of a jsonl file. A torn line, a NUL
    run (the 08-17 disk-full shape) or a non-dict row is skipped, never a
    crash. Missing file -> []."""
    try:
        size = os.stat(path).st_size
        with open(path, "rb") as fh:
            offset = max(0, size - max_bytes)
            fh.seek(offset)
            blob = fh.read()
    except OSError:
        return []
    lines = blob.split(b"\n")
    if offset > 0 and lines:
        lines = lines[1:]
    rows = []
    for line in lines:
        line = line.replace(b"\x00", b"").strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _cat1_audit_rows(data_dir: str, since: float, now: float,
                     stages: tuple, window_s: float = CAT1_WINDOW_S,
                     ) -> tuple[list, str, dict]:
    """Audit rows (t, stage, action, decision, reason, wallet) for the
    window. Source 1: the events table in memehound.db (indexed on
    (stage, t); holds the whole day; opened read-only, short timeout).
    Source 2: the decisions.jsonl generations (the file rotates every ~40
    min at production rate, so the fallback says how much of the window
    it covers). Returns (rows, source description, evidence) where
    evidence = {"ok", "covered_h", "reason", "db"}.

    Audit 2026-09-21 finding 1E: zero rows used to mean CLEAN. Evidence
    is NOT ok — and every area that counts rows says EVIDENCE-MISSING —
    when no source could be read, when what was read covers less than
    CAT1_MIN_COVERAGE of the window (the jsonl generations rotate away
    inside ~3 h; a fresh db holds only what it was given), or when the db
    is readable but holds no ingest row at all across the window (the
    bot writes poll-health rows every few seconds while it runs, so an
    empty day means the events writer was dead — the 08-17 disk-full
    shape — or the daemon was down; neither is a clean day). ``reason``
    names the source that failed and the hours covered."""
    window_h = window_s / 3600.0
    need_h = window_h * CAT1_MIN_COVERAGE
    db_path = os.path.join(data_dir, CAT1_DB_FILE)
    db_note = f"{CAT1_DB_FILE} missing"
    db_state = "missing"
    if os.path.exists(db_path):
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True,
                                  timeout=2.0)
            try:
                con.execute("pragma query_only=1")
                marks = ",".join("?" for _ in stages)
                cur = con.execute(
                    "select t, stage, action, decision, reason, wallet "
                    f"from events where stage in ({marks}) and t > ? "
                    "and t <= ?", (*stages, since, now))
                rows = [dict(zip(("t", "stage", "action", "decision",
                                  "reason", "wallet"), r))
                        for r in cur.fetchall()]
                oldest_row = con.execute(
                    "select min(t) from events where stage = 'ingest'"
                ).fetchone()
            finally:
                con.close()
            if any(r.get("stage") == "ingest" for r in rows):
                oldest = _num(oldest_row[0] if oldest_row else None)
                covered = (min(window_h, max(0.0, now - oldest) / 3600.0)
                           if oldest is not None else window_h)
                src = f"{CAT1_DB_FILE} events table"
                if covered < need_h:
                    return rows, src, {
                        "ok": False, "covered_h": round(covered, 1),
                        "db": "short",
                        "reason": (f"{src} covers {covered:.1f}h of "
                                   f"{window_h:.0f}h (need {need_h:.0f}h)")}
                return rows, src, {"ok": True,
                                   "covered_h": round(covered, 1),
                                   "db": "ok", "reason": None}
            # readable, but not one ingest row in the window: the events
            # writer was dead (or the daemon down). Fall through to the
            # jsonl generations so the counts still come from what
            # exists; the verdict stays EVIDENCE-MISSING either way.
            db_state = "empty"
            db_note = (f"{CAT1_DB_FILE} events table holds no ingest row "
                       f"in the window (events writer dead)")
        except (sqlite3.Error, OSError, ValueError) as exc:
            db_state = "unreadable"
            db_note = f"{CAT1_DB_FILE} unreadable ({exc})"
    rows, oldest, seen = [], None, []
    for name in CAT1_DECISIONS_FILES:
        path = os.path.join(data_dir, name)
        if not os.path.exists(path):
            continue
        seen.append(name)
        for row in _read_jsonl_tail(path):
            try:
                t = float(row.get("t") or 0)
            except (TypeError, ValueError):
                continue
            if t <= 0:
                continue
            oldest = t if oldest is None else min(oldest, t)
            if since < t <= now and row.get("stage") in stages:
                rows.append(row)
    if not seen:
        reason = f"{db_note}; decisions.jsonl missing"
        return [], (f"no audit source ({CAT1_DB_FILE} and decisions.jsonl "
                    "missing)"), {"ok": False, "covered_h": 0.0,
                                  "db": db_state, "reason": reason}
    covered = (min(window_h, max(0.0, now - oldest) / 3600.0)
               if oldest is not None else 0.0)
    src = (f"{'+'.join(seen)} (covers {covered:.1f}h of "
           f"{window_h:.0f}h)")
    ok = covered >= need_h and db_state != "empty"
    reason = None
    if not ok:
        reason = (f"{db_note}; {'+'.join(seen)} covers {covered:.1f}h of "
                  f"{window_h:.0f}h (need {need_h:.0f}h)")
    return rows, src, {"ok": ok, "covered_h": round(covered, 1),
                       "db": db_state, "reason": reason}


def _cat1_wallets(rows: list, key) -> list:
    """Up to three short wallet ids, most rows first."""
    counts: dict = {}
    for row in rows:
        w = _short(row.get("wallet"))
        if w:
            counts[w] = counts.get(w, 0) + 1
    return [w for w, _ in sorted(counts.items(),
                                 key=lambda kv: (-kv[1], kv[0]))[:3]]


def _evidence_verdict(verdict: str, evidence: dict | None) -> str:
    """The counting areas' rule (1E): when the rows could not be read,
    or cover too little of the window, the word is EVIDENCE-MISSING —
    never CLEAN, and ranked above LEAK so it is never hidden."""
    if evidence is not None and not evidence.get("ok", True):
        return "EVIDENCE-MISSING"
    return verdict


def _evidence_block(evidence: dict | None) -> dict:
    ev = evidence or {}
    return {"ok": bool(ev.get("ok", True)),
            "covered_h": ev.get("covered_h"),
            "reason": ev.get("reason")}


def _cat1_wallet_area(rows: list, src: str,
                      evidence: dict | None = None) -> dict:
    ing = [r for r in rows if r.get("stage") == "ingest"]

    def pick(pred):
        return [r for r in ing if pred(r)]

    irrecoverable = pick(lambda r: r.get("action") == "irrecoverable-sig"
                         or (r.get("action") == "miss"
                             and r.get("decision") == "irrecoverable"))
    stale_window = pick(lambda r: r.get("action") == "cursor-store"
                        and r.get("decision") == "baseline")
    reset = pick(lambda r: r.get("action") == "cursor-store"
                 and r.get("decision") == "reset")
    owed = pick(lambda r: r.get("action") == "cursor-store"
                and r.get("reason") == "owed-overflow")
    baseline_nc = pick(lambda r: r.get("action") == "gap-watch"
                       and r.get("reason") == "baseline-no-cursor")
    strikes = pick(lambda r: r.get("action") == "miss"
                   and r.get("decision") == "defer"
                   and r.get("reason") == "poll-gap-cursor-not-found")
    stale_ev = pick(lambda r: r.get("action") == "stale-event")
    proc_err = pick(lambda r: r.get("reason") == "transaction-process-error")
    anchors = pick(lambda r: r.get("reason") == "owed-overflow-anchor")
    leak = (len(irrecoverable) + len(stale_window) + len(reset) + len(owed)
            + len(baseline_nc))
    watch = len(strikes) + len(stale_ev) + len(proc_err)
    verdict = "LEAK" if leak else ("WATCH" if watch else "CLEAN")
    verdict = _evidence_verdict(verdict, evidence)
    return {
        "verdict": verdict, "src": src,
        "evidence": _evidence_block(evidence),
        "irrecoverable": len(irrecoverable),
        "stale_window": len(stale_window), "reset": len(reset),
        "owed_overflow": len(owed), "baseline_no_cursor": len(baseline_nc),
        "strikes": len(strikes), "stale_event": len(stale_ev),
        "process_error": len(proc_err), "owed_anchor_restores": len(anchors),
        "wallets": {
            "irrecoverable": _cat1_wallets(irrecoverable, None),
            "stale_window": _cat1_wallets(stale_window, None),
            "reset": _cat1_wallets(reset, None),
            "owed_overflow": _cat1_wallets(owed, None),
            "baseline_no_cursor": _cat1_wallets(baseline_nc, None),
            "strikes": _cat1_wallets(strikes, None),
            "stale_event": _cat1_wallets(stale_ev, None),
            "process_error": _cat1_wallets(proc_err, None),
        },
    }


def _cat1_dupes_area(rows: list, src: str,
                     evidence: dict | None = None) -> dict:
    dupes = [r for r in rows if r.get("stage") == "wallet"
             and r.get("reason") == "duplicate-signature"]
    verdict = _evidence_verdict("WATCH" if dupes else "CLEAN", evidence)
    return {"verdict": verdict, "src": src,
            "evidence": _evidence_block(evidence),
            "count": len(dupes), "wallets": _cat1_wallets(dupes, None)}


def _cat1_blocks_area(data_dir: str, rows: list, src: str,
                      prev: dict | None, now: float,
                      evidence: dict | None = None) -> dict:
    gate = [r for r in rows if r.get("stage") == "trade"
            and r.get("action") == "entry_blocked_lineage"]
    gate_by: dict = {}
    for r in gate:
        cls = _cat1_block_class(r.get("reason"))
        gate_by[cls] = gate_by.get(cls, 0) + 1
    blocked_path = os.path.join("v2", "blocked.json")
    map_total, by_class, map_state = None, {}, "ok"
    try:
        with open(os.path.join(data_dir, blocked_path), encoding="utf-8") as fh:
            blocked = json.load(fh)
        if not isinstance(blocked, dict):
            raise ValueError("not a map")
        map_total = len(blocked)
        for reason in blocked.values():
            cls = _cat1_block_class(reason)
            by_class[cls] = by_class.get(cls, 0) + 1
    except OSError:
        map_state = "missing"
    except ValueError:
        map_state = "unreadable"
    delta, delta_by, since_h = None, None, None
    pblocks = (prev or {}).get("blocks") if isinstance(prev, dict) else None
    if (map_total is not None and isinstance(pblocks, dict)
            and isinstance(pblocks.get("map_total"), int)):
        delta = map_total - int(pblocks["map_total"])
        pby = pblocks.get("map_by_class") or {}
        delta_by = {}
        for cls in set(by_class) | set(pby if isinstance(pby, dict) else {}):
            d = by_class.get(cls, 0) - int((pby or {}).get(cls, 0) or 0)
            if d:
                delta_by[cls] = d
        try:
            since_h = round((now - float(prev.get("at") or 0)) / 3600.0, 1)
        except (TypeError, ValueError):
            since_h = None
    if by_class.get("other"):
        verdict = "LEAK"
    elif map_state != "ok" or (delta is not None and delta < 0):
        verdict = "WATCH"
    else:
        verdict = "CLEAN"
    # the gate refusals are counted from the audit rows (1E): unreadable
    # rows make this area's count unknown too, whatever the map says
    verdict = _evidence_verdict(verdict, evidence)
    return {"verdict": verdict,
            "src": f"{src}; {blocked_path} (map, delta vs {CAT1_LATEST_FILE})",
            "evidence": _evidence_block(evidence),
            "gate_refusals": len(gate), "gate_by_class": gate_by,
            "map_state": map_state, "map_total": map_total,
            "map_by_class": by_class, "map_delta": delta,
            "map_delta_by_class": delta_by, "map_delta_since_h": since_h,
            # the bridge keeps these in RAM only (v2/bridge.py
            # lineage_stale_skipped, Tail.replay): no file exposes them
            "lineage_stale_skipped": None, "replay_flagged": None}


def _cat1_http_area(data_dir: str, since: float, now: float) -> dict:
    """Residual 1E (2026-09-22): the three http sources were read
    separately and a source that was gone counted as zero, so removing
    them turned LEAK into CLEAN. Each missing, unreadable or stale source
    is named in ``missing`` and the verdict is EVIDENCE-MISSING."""
    missing: list[str] = []
    health_path = os.path.join(data_dir, HEALTH_FILE)
    doc, status = _read_json_status(health_path)
    http: dict = {}
    if doc is None:
        missing.append(f"{HEALTH_FILE} {status}")
    else:
        block = doc.get("http")
        if isinstance(block, dict) and block:
            http = block
        else:
            missing.append(f"{HEALTH_FILE} has no http block")
        stamp = _num(doc.get("generated_at"))
        age = (now - stamp if stamp is not None
               else _file_age(health_path, now))
        if age is not None and age > CAT1_HEALTH_STALE_S:
            missing.append(f"{HEALTH_FILE} stale ({_fmt_age(age)} old, "
                           f"limit {_fmt_age(CAT1_HEALTH_STALE_S)})")

    def n(key):
        v = _num(http.get(key))
        return int(v) if v is not None else None

    rebuilds, phantoms = n("rebuilds"), n("phantoms")
    timeouts, saturated = n("total_timeouts"), n("host_saturated")
    # pulse.log: this watchdog's own lines, stamped ISO-8601 UTC
    dead = restarts = evidence = spooled = 0
    log_path = os.path.join(data_dir, LOG_FILE)
    try:
        with open(log_path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            fh.seek(max(0, size - 8 * 1024 * 1024))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        text = ""
        missing.append(f"{LOG_FILE} "
                       + ("unreadable" if os.path.exists(log_path)
                          else "missing"))
    for line in text.splitlines():
        stamp, _, msg = line.partition(" ")
        try:
            t = datetime.fromisoformat(stamp).timestamp()
        except ValueError:
            continue
        if not since < t <= now:
            continue
        if msg.startswith("HARD trading-dead:"):
            dead += 1
        elif msg.startswith("restarted "):
            restarts += 1
        elif msg.startswith("HARD evidence-unavailable:"):
            evidence += 1
        elif msg.startswith("appended ") and "spooled HARD row" in msg:
            try:
                spooled += int(msg.split()[1])
            except (IndexError, ValueError):
                spooled += 1
    wd_dead = wd_resumed = wd_unsavable = 0
    for row in _read_jsonl_tail(os.path.join(data_dir, ALERTS_FILE)):
        if row.get("kind") != "pulse" or row.get("source") != "trade-watchdog":
            continue
        try:
            t = float(row.get("at") or 0)
        except (TypeError, ValueError):
            continue
        if not since < t <= now:
            continue
        failures = row.get("failures") or []
        if "trading-dead" in failures:
            wd_dead += 1
        if "trading-resumed" in failures:
            wd_resumed += 1
        if "trade-watchdog-state-unsavable" in failures:
            wd_unsavable += 1
    if missing:
        verdict = "EVIDENCE-MISSING"
    elif dead or evidence or spooled or wd_dead or wd_unsavable:
        verdict = "LEAK"
    elif any((v or 0) > 0 for v in (rebuilds, phantoms, timeouts, saturated)):
        verdict = "WATCH"
    else:
        verdict = "CLEAN"
    return {"verdict": verdict,
            "src": f"{HEALTH_FILE} http block; {LOG_FILE}; {ALERTS_FILE} "
                   "trade-watchdog rows",
            "evidence": {"ok": not missing,
                         "reason": "; ".join(missing) or None},
            "http_block": bool(http),
            "rebuilds": rebuilds, "phantoms": phantoms, "timeouts": timeouts,
            "host_saturated": saturated,
            "trading_dead": dead, "restarts": restarts,
            "evidence_unavailable": evidence, "spooled_replayed": spooled,
            "watchdog_dead": wd_dead, "watchdog_resumed": wd_resumed,
            "watchdog_unsavable": wd_unsavable}


_CAT1_HOST_SHORT = {"mainnet.helius-rpc.com": "helius",
                    "solana-mainnet.g.alchemy.com": "alchemy",
                    "api.jup.ag": "jup"}


def _cat1_host_short(host: str) -> str:
    return _CAT1_HOST_SHORT.get(host, host.removeprefix("api."))


def _cat1_budget_area(data_dir: str, now: float) -> dict:
    """Category 3 part 1 (2026-09-25; scope fixed 09-26): calls actually
    sent versus calls charged for today's UTC day. The grading governor
    charges only the calls sent INSIDE grading walks, and every such
    call's api row carries the walk's line and key (``walk_line`` /
    ``walk_key`` in the row's payload), so the comparison that can be
    exact is the GOVERNED one: the book's total against the rows that
    carry any walk label, and each key's tally against the rows that
    carry that key. WATCH only when the grading total or a governed
    key differs from its rows by more than CAT1_BUDGET_GAP_PCT, or when
    calls were charged and no row carries a label at all (label not
    deployed, or dead). The per-host numbers (all api rows against the
    governor's lagging per-host tally of calls outside walks) are
    information only and never drive the verdict — comparing them was
    the 09-25 line's permanent WATCH (49-62% on every host). The
    grading spend against its day budget and the per-key spend ride
    along for the card. Read-only; never raises."""
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    day_start = float(calendar.timegm(time.strptime(day, "%Y-%m-%d")))
    out: dict = {
        "src": (f"{CAT1_BUDGET_FILE} total/keys/lines vs {CAT1_DB_FILE} "
                f"events table api rows carrying walk_line/walk_key "
                f"(hosts: information only), UTC day {day}"),
        "day_utc": day, "state": "on", "hosts": {}, "keys": {},
        "governed": None,
        "grading": None, "worst_gap_pct": None, "reason": None,
        "evidence": {"ok": True, "reason": None}}

    def _missing(reason: str) -> dict:
        out.update(verdict="EVIDENCE-MISSING", reason=reason,
                   evidence={"ok": False, "reason": reason})
        return out

    doc, status = _read_json_status(os.path.join(data_dir, CAT1_BUDGET_FILE))
    if doc is None and status == "missing":
        out.update(state="off", verdict="CLEAN",
                   reason=f"{CAT1_BUDGET_FILE} missing: the grading "
                          f"governor is off, nothing to judge")
        return out
    if doc is None:
        return _missing(f"{CAT1_BUDGET_FILE} unreadable")
    if doc.get("day") != day:
        out.update(verdict="WATCH",
                   reason=f"{CAT1_BUDGET_FILE} is for {doc.get('day')}, "
                          f"not {day}: no grading call sent today")
        return out
    total = _num(doc.get("total")) or 0
    budget = _num(doc.get("day_budget"))
    out["grading"] = {"spent": int(total),
                      "budget": int(budget) if budget else None,
                      "pct": (round(100.0 * total / budget, 2)
                              if budget else None)}
    keys = doc.get("keys") if isinstance(doc.get("keys"), dict) else {}
    for name, row in sorted(keys.items()):
        if isinstance(row, dict):
            out["keys"][str(name)] = {
                "calls": int(_num(row.get("calls")) or 0),
                "cap": int(_num(row.get("cap")) or 0)}
    hosts_book = doc.get("hosts")
    if not isinstance(hosts_book, dict):
        out.update(verdict="WATCH",
                   reason="no real-call tally in the book (a governor "
                          "built before Category 3 part 1)")
        return out
    charged = {str(h): int(_num(v) or 0) for h, v in hosts_book.items()}
    db_path = os.path.join(data_dir, CAT1_DB_FILE)
    if not os.path.exists(db_path):
        return _missing(f"{CAT1_DB_FILE} missing")
    real: dict[str, int] = {}                  # per host: every api row
    walked: dict[tuple, int] = {}              # (line, key): labelled rows
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True,
                              timeout=2.0)
        try:
            con.execute("pragma query_only=1")
            for host, n in con.execute(
                    "select reason, count(*) from events where stage = "
                    "'api' and t >= ? and t <= ? group by reason",
                    (day_start, now)).fetchall():
                real[str(host or "?")] = int(n or 0)
            for line, key, n in con.execute(
                    "select json_extract(payload_json, '$.walk_line'), "
                    "json_extract(payload_json, '$.walk_key'), count(*) "
                    "from events where stage = 'api' and t >= ? and t <= ? "
                    "and json_extract(payload_json, '$.walk_line') is not "
                    "null group by 1, 2", (day_start, now)).fetchall():
                walked[(str(line), None if key is None else str(key))] = \
                    int(n or 0)
        finally:
            con.close()
    except (sqlite3.Error, OSError, ValueError) as exc:
        return _missing(f"{CAT1_DB_FILE} unreadable ({exc})")
    if not real:
        return _missing(f"{CAT1_DB_FILE} events table holds no api row "
                        f"today (events writer dead)")

    def _gap(r: int, c: int) -> float:
        return round(100.0 * abs(r - c) / max(r, c, 1), 1)

    # hosts: information only (all rows vs the lagging outside-walk tally)
    for host in sorted(set(real) | set(charged)):
        r, c = real.get(host, 0), charged.get(host, 0)
        out["hosts"][host] = {"real": r, "charged": c, "gap_pct": _gap(r, c)}
    # governed: the grading total, each line, each key — row for row
    real_total = sum(walked.values())
    lines_real: dict[str, int] = {}
    keys_real: dict[str, int] = {}
    for (line, key), n in walked.items():
        lines_real[line] = lines_real.get(line, 0) + n
        if key is not None:
            keys_real[key] = keys_real.get(key, 0) + n
    book_lines = doc.get("lines") if isinstance(doc.get("lines"), dict) \
        else {}
    governed: dict = {
        "grading": {"real": real_total, "charged": int(total),
                    "gap_pct": _gap(real_total, int(total))},
        "lines": {}, "keys": {}}
    for line in sorted(set(lines_real) | set(book_lines)):
        governed["lines"][str(line)] = {
            "real": lines_real.get(line, 0),
            "charged": int(_num(book_lines.get(line)) or 0)}
    for key in sorted(set(keys_real) | set(out["keys"])):
        r = keys_real.get(key, 0)
        c = int((out["keys"].get(key) or {}).get("calls", 0))
        governed["keys"][key] = {
            "real": r, "charged": c,
            "cap": int((out["keys"].get(key) or {}).get("cap", 0)),
            "gap_pct": _gap(r, c)}
    out["governed"] = governed
    reasons = []
    worst = governed["grading"]["gap_pct"]
    if total > 0 and real_total == 0:
        reasons.append(f"{int(total):,} call(s) charged but no api row "
                       f"carries a walk label (label not deployed yet, or "
                       f"the label path is dead)")
    elif worst > CAT1_BUDGET_GAP_PCT:
        reasons.append(f"grading {real_total:,} labelled row(s) vs "
                       f"{int(total):,} charged")
    for key, v in governed["keys"].items():
        worst = max(worst, v["gap_pct"])
        if v["gap_pct"] > CAT1_BUDGET_GAP_PCT and real_total:
            reasons.append(f"{key} {v['real']:,} row(s) vs "
                           f"{v['charged']:,} charged")
    out["worst_gap_pct"] = worst
    out["verdict"] = "WATCH" if reasons else "CLEAN"
    out["reason"] = "; ".join(reasons) or None
    return out


def _cat1_membership(data_dir: str) -> dict[str, set]:
    """{file: wallets} for every membership file that exists."""
    out: dict[str, set] = {}
    for name in CAT1_MEMBERSHIP_FILES:
        path = os.path.join(data_dir, name)
        if not os.path.exists(path):
            continue
        if name.endswith(".txt"):
            try:
                with open(path, encoding="utf-8") as fh:
                    out[name] = {ln.strip() for ln in fh
                                 if ln.strip() and len(ln.strip()) > 30}
            except OSError:
                out[name] = set()
            continue
        doc = _read_json(path)
        if not isinstance(doc, dict):
            out[name] = set()
        elif name == "watch-tier.json":
            out[name] = {str(w) for w in (doc.get("watch") or [])}
        else:
            out[name] = {str(w) for w in doc}
    return out


def _cat1_roster_area(data_dir: str, now: float) -> dict:
    """Category 3 part 3: counts per tier, today's moves by rule, leaks.
    Leaks are read two ways: the membership files against the roster's
    live rows (this process), and the daemon's own last leak check
    against its in-RAM tracker (roster.json meta). Read-only."""
    from .roster import LIVE_TIERS, TIERS
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    day_start = float(calendar.timegm(time.strptime(day, "%Y-%m-%d")))
    out: dict = {"src": (f"{CAT1_ROSTER_FILE} rows and meta vs "
                         + ", ".join(CAT1_MEMBERSHIP_FILES)),
                 "day_utc": day, "state": "on", "counts": {},
                 "moves": {}, "moves_total": 0, "unnamed": 0,
                 "leaks": [], "leaks_total": 0, "daemon_leaks": 0,
                 "reason": None, "evidence": {"ok": True, "reason": None}}
    members = _cat1_membership(data_dir)
    doc, status = _read_json_status(os.path.join(data_dir, CAT1_ROSTER_FILE))
    if doc is None and status == "missing":
        tracked = set().union(*members.values()) if members else set()
        if not tracked:
            out.update(state="off", verdict="CLEAN",
                       reason=f"{CAT1_ROSTER_FILE} missing and no "
                              f"membership file: nothing to judge")
            return out
        out.update(verdict="LEAK", leaks=sorted(tracked)[:50],
                   leaks_total=len(tracked),
                   reason=f"{CAT1_ROSTER_FILE} missing: {len(tracked)} "
                          f"tracked wallet(s) without a roster row (run "
                          f"roster-migrate)")
        return out
    if doc is None or not isinstance(doc.get("wallets"), dict):
        out.update(verdict="EVIDENCE-MISSING",
                   reason=f"{CAT1_ROSTER_FILE} unreadable",
                   evidence={"ok": False,
                             "reason": f"{CAT1_ROSTER_FILE} unreadable"})
        return out
    rows = doc["wallets"]
    counts = {t: 0 for t in TIERS}
    live: set[str] = set()
    moves: dict[str, int] = {}
    unnamed = 0
    for w, row in rows.items():
        if not isinstance(row, dict):
            continue
        tier = row.get("tier")
        counts[tier] = counts.get(tier, 0) + 1
        if tier in LIVE_TIERS:
            live.add(str(w))
        for m in row.get("moves") or ():
            if not isinstance(m, dict) or float(m.get("ts") or 0) < day_start:
                continue
            rule = str(m.get("rule") or "?")
            moves[rule] = moves.get(rule, 0) + 1
            if rule.startswith("save-reconcile"):
                unnamed += 1
    leaks: set[str] = set()
    for name, ws in members.items():
        leaks |= {w for w in ws if w not in live}
    meta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
    daemon = meta.get("leak_check") if isinstance(meta.get("leak_check"),
                                                  dict) else {}
    daemon_leaks = [str(w) for w in (daemon.get("leaks") or [])]
    leaks |= set(daemon_leaks)
    out.update(counts=counts, moves=moves, moves_total=sum(moves.values()),
               unnamed=unnamed, leaks=sorted(leaks)[:50],
               leaks_total=len(leaks), daemon_leaks=len(daemon_leaks),
               daemon_check_at=daemon.get("ts"))
    if leaks:
        out.update(verdict="LEAK",
                   reason=f"{len(leaks)} tracked wallet(s) with no live "
                          f"roster row")
    elif unnamed:
        out.update(verdict="WATCH",
                   reason=f"{unnamed} tier change(s) no site named "
                          f"(save-reconcile)")
    else:
        out["verdict"] = "CLEAN"
    return out


CAT1_COPY_GRADE_RULE = "copy-grade:"
CAT1_COPY_GRADE_COMEBACK = "copy-grade:comeback"
CAT1_COPY_GRADE_LIVE_D = 7.0          # kept leaders' live closes, trailing
CAT1_COPY_GRADE_MIN_N = 10            # both sides need this many to judge


def _cat1_copy_grade_area(data_dir: str, now: float) -> dict:
    """Category 3 part 4a/4b: the copy grade as the roster rows hold it,
    today's copy-grade moves, and the week-after check — demoted leaders'
    shadow marks (p60 result since the demotion) against kept leaders'
    live closes (last 7 d). Kept must beat demoted, or the grade is
    wrong. Read-only."""
    from . import copygrade as cg
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    day_start = float(calendar.timegm(time.strptime(day, "%Y-%m-%d")))
    out: dict = {"src": (f"{CAT1_ROSTER_FILE} rows and moves; ledger.jsonl "
                         f"tail; {cg.SHADOW_SCORED_FILE} tail"),
                 "day_utc": day, "state": "on", "graded": 0, "passing": 0,
                 "failing": 0, "small_sample": 0, "demoted_today": 0,
                 "comebacks_today": 0, "demoted_total": 0, "rules_today": {},
                 "failing_wallets": [], "demoted_wallets": [],
                 "week_after": {"demoted": {"marks": 0, "pct_per_mark": None,
                                            "usd_per_close_eq": None},
                                "kept": {"closes": 0, "pct_per_close": None,
                                         "usd_per_close": None},
                                "kept_beats_demoted": None},
                 "reason": None, "evidence": {"ok": True, "reason": None}}
    doc, status = _read_json_status(os.path.join(data_dir, CAT1_ROSTER_FILE))
    if doc is None and status == "missing":
        out.update(state="off", verdict="CLEAN",
                   reason=f"{CAT1_ROSTER_FILE} missing: no copy grade yet")
        return out
    if doc is None or not isinstance(doc.get("wallets"), dict):
        out.update(verdict="EVIDENCE-MISSING",
                   reason=f"{CAT1_ROSTER_FILE} unreadable",
                   evidence={"ok": False,
                             "reason": f"{CAT1_ROSTER_FILE} unreadable"})
        return out
    rows = {str(w): r for w, r in doc["wallets"].items() if isinstance(r, dict)}
    if not any(isinstance(r.get("last_copy_grade"), dict) for r in rows.values()):
        out.update(state="off", verdict="CLEAN",
                   reason="no copy grade on any roster row yet (the bot "
                          "grades on its first hourly walk of the ledger)")
        return out
    demoted: dict[str, float] = {}
    kept: set[str] = set()
    for w, r in rows.items():
        tier = r.get("tier")
        g = r.get("last_copy_grade")
        if tier == "leader":
            kept.add(w)
            if isinstance(g, dict):
                out["graded"] += 1
                if g.get("passed") is True:
                    out["passing"] += 1
                elif g.get("passed") is False:
                    out["failing"] += 1
                    out["failing_wallets"].append(w)
                else:
                    out["small_sample"] += 1
        reason = str(r.get("reason") or "")
        if (tier == "sensor" and reason.startswith(CAT1_COPY_GRADE_RULE)
                and reason != CAT1_COPY_GRADE_COMEBACK):
            demoted[w] = float(r.get("since") or 0.0)
            out["demoted_wallets"].append(w)
        for m in r.get("moves") or ():
            if not isinstance(m, dict) or float(m.get("ts") or 0) < day_start:
                continue
            rule = str(m.get("rule") or "")
            if not rule.startswith(CAT1_COPY_GRADE_RULE):
                continue
            out["rules_today"][rule] = out["rules_today"].get(rule, 0) + 1
            if rule == CAT1_COPY_GRADE_COMEBACK:
                out["comebacks_today"] += 1
            elif m.get("to") == "sensor":
                out["demoted_today"] += 1
    out["demoted_total"] = len(demoted)
    out["failing_wallets"] = sorted(out["failing_wallets"])[:20]
    out["demoted_wallets"] = sorted(out["demoted_wallets"])[:20]
    # the week-after check
    wk = out["week_after"]
    ledger = _read_jsonl_tail(os.path.join(data_dir, "ledger.jsonl"))
    positions = cg.retired_positions(
        sorted((r for r in ledger if r.get("kind") in ("open", "close")),
               key=lambda r: float(r.get("t") or 0.0)))
    live_since = now - CAT1_COPY_GRADE_LIVE_D * 86400.0
    live = [p for p in positions if p["leader"] in kept
            and float(p.get("t_close") or 0.0) >= live_since]
    if live:
        pcts = [p["realized_usd"] / p["usd_in"] * 100.0 for p in live
                if p["usd_in"] > 0]
        wk["kept"] = {"closes": len(live),
                      "pct_per_close": (round(sum(pcts) / len(pcts), 2)
                                        if pcts else None),
                      "usd_per_close": round(sum(p["realized_usd"]
                                                 for p in live) / len(live), 2)}
    if demoted:
        marks = cg.shadow_marks(data_dir, demoted)
        allm = [x for xs in marks.values() for x in xs]
        stakes = [p["usd_in"] for p in positions if p["leader"] in demoted
                  and p["usd_in"] > 0]
        stake = sum(stakes) / len(stakes) if stakes else None
        pct = round(sum(allm) / len(allm), 2) if allm else None
        wk["demoted"] = {"marks": len(allm), "pct_per_mark": pct,
                         "usd_per_close_eq": (round(stake * pct / 100.0, 2)
                                              if stake is not None
                                              and pct is not None else None),
                         "per_wallet": {w[:6]: len(xs)
                                        for w, xs in marks.items()}}
    if (wk["kept"]["closes"] >= CAT1_COPY_GRADE_MIN_N
            and wk["demoted"]["marks"] >= CAT1_COPY_GRADE_MIN_N
            and wk["kept"]["pct_per_close"] is not None
            and wk["demoted"]["pct_per_mark"] is not None):
        wk["kept_beats_demoted"] = (wk["kept"]["pct_per_close"]
                                    > wk["demoted"]["pct_per_mark"])
    if out["failing"]:
        out.update(verdict="WATCH",
                   reason=f"{out['failing']} failing copy grade(s) still in "
                          f"the leader tier (demotion off or not yet run; "
                          f"the gate refuses them anyway)")
    elif wk["kept_beats_demoted"] is False:
        out.update(verdict="WATCH",
                   reason=f"demoted leaders' shadow "
                          f"({wk['demoted']['pct_per_mark']:+.1f}%/mark) beats "
                          f"kept leaders' live closes "
                          f"({wk['kept']['pct_per_close']:+.1f}%/close): the "
                          f"grade may be wrong")
    else:
        out["verdict"] = "CLEAN"
    return out


def _cat1_discovery_area(data_dir: str, now: float) -> dict:
    """Category 3 part 2: per source today, proposals in = graded +
    benched + refused + dropped; a difference is a leak with the source
    named. Read-only from the discovery tally."""
    from . import wallet_discovery as WD
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    out: dict = {"src": f"{WD.TALLY_FILE} (per source, UTC day {day}); "
                        f"rows in {WD.LEDGER_FILE}",
                 "day_utc": day, "state": "on", "sources": {}, "leaks": [],
                 "reason": None, "evidence": {"ok": True, "reason": None}}
    path = os.path.join(data_dir, WD.TALLY_FILE)
    doc, status = _read_json_status(path)
    if doc is None and status == "missing":
        out.update(state="off", verdict="CLEAN",
                   reason=f"{WD.TALLY_FILE} missing: no proposal recorded")
        return out
    if doc is None:
        out.update(verdict="EVIDENCE-MISSING",
                   reason=f"{WD.TALLY_FILE} unreadable",
                   evidence={"ok": False,
                             "reason": f"{WD.TALLY_FILE} unreadable"})
        return out
    counts = WD.day_counts(data_dir, day)
    out["sources"] = counts
    if not counts:
        out.update(verdict="CLEAN", reason="no proposal today")
        return out
    leaks = WD.leaks(counts)
    out["leaks"] = leaks
    out["line"] = WD.summary_line(counts)
    out["top_reasons"] = WD.top_reasons(counts)
    if leaks:
        out.update(verdict="LEAK",
                   reason="; ".join(f"{lk['source']} {lk['missing']:+d}"
                                    for lk in leaks))
    else:
        out["verdict"] = "CLEAN"
    return out


def _cat1_trading_area(data_dir: str, since: float, now: float) -> dict:
    ledger_path = os.path.join(data_dir, LEDGER_FILE)
    ledger_ok = os.path.exists(ledger_path)
    opens = closes = 0
    pnl = 0.0
    for row in _read_jsonl_tail(ledger_path):
        try:
            t = float(row.get("t") or 0)
        except (TypeError, ValueError):
            continue
        if not since < t <= now:
            continue
        kind = row.get("kind")
        if kind == "open":
            opens += 1
        elif kind == "close":
            closes += 1
            v = _num(row.get("pnl_usd"))
            pnl += v if v is not None else 0.0
    positions, state_ok = None, False
    st = _read_json(os.path.join(data_dir, "trader_state.json"))
    if isinstance(st, dict):
        state_ok = True
        pos = st.get("positions")
        positions = len(pos) if isinstance(pos, (dict, list)) else 0
    if not ledger_ok or not state_ok:
        verdict = "LEAK"
    elif opens == 0:
        verdict = "WATCH"
    else:
        verdict = "CLEAN"
    return {"verdict": verdict,
            "src": f"{LEDGER_FILE}; trader_state.json positions",
            "opens": opens, "closes": closes, "realized_usd": round(pnl, 2),
            "positions": positions, "ledger_readable": ledger_ok,
            "state_readable": state_ok}


def cat1_truth(data_dir: str, *, now: float | None = None,
               window_s: float = CAT1_WINDOW_S) -> dict:
    """The CAT-1 TRUTH report for the window ending at now. Read-only:
    nothing under data_dir is written. Never raises on a missing or
    broken file — each area degrades and says so."""
    now = time.time() if now is None else now
    since = now - window_s
    prev = _read_json(os.path.join(data_dir, CAT1_LATEST_FILE))
    rows, src, evidence = _cat1_audit_rows(
        data_dir, since, now, ("ingest", "wallet", "trade"),
        window_s=window_s)
    report = {
        "day": _cat1_day(now), "at": now, "window_h": window_s / 3600.0,
        # 1E: the audit-row evidence verdict every counting area obeys
        "evidence": {"src": src, **_evidence_block(evidence)},
        "wallet": _cat1_wallet_area(rows, src, evidence),
        "dupes": _cat1_dupes_area(rows, src, evidence),
        "blocks": _cat1_blocks_area(data_dir, rows, src,
                                    prev if isinstance(prev, dict) else None,
                                    now, evidence),
        "http": _cat1_http_area(data_dir, since, now),
        "trading": _cat1_trading_area(data_dir, since, now),
        "budget": _cat1_budget_area(data_dir, now),
        "roster": _cat1_roster_area(data_dir, now),
        "discovery": _cat1_discovery_area(data_dir, now),
        "copy_grade": _cat1_copy_grade_area(data_dir, now),
        "fomo_taps": _cat1_fomo_taps_area(data_dir, now),
    }
    report["overall"] = max(
        (report[a]["verdict"] for a in ("wallet", "dupes", "blocks", "http",
                                        "trading", "budget", "roster",
                                        "discovery", "copy_grade",
                                        "fomo_taps")),
        key=lambda v: CAT1_RANK.get(v, 2))
    return report


CAT1_FOMO_TAPS_STALE_S = 3600.0


def _cat1_fomo_taps_area(data_dir: str, now: float) -> dict:
    """Category 3 part 6: the two Fomo taps, from the taps' own day book
    (fomo-taps-stats.json). Per mode: mark age p50 on Fomo-slot coins
    (the mark that fired vs the freshest), Fomo wins and band
    rejections, exits by the source of the firing mark, nomination rows
    and lead-time p50 per feed, and decisions on a Fomo price alone
    (must be zero). Read-only."""
    from . import fomo_taps as FT
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    out: dict = {"src": f"{FT.STATS_FILE} (UTC day {day})", "day_utc": day,
                 "state": "on", "modes": {}, "mark_age_p50": {},
                 "mark_age": {}, "mark_samples": {}, "fomo_won": {},
                 "fomo_rejected": {}, "rejected_reasons": {}, "exits": {},
                 "nominations": {}, "nomination_lead_p50_s": {},
                 "nomination_lead_s": {}, "fomo_only_opens": 0,
                 "fomo_only_open_refused": 0, "written_age_s": None,
                 "reason": None, "evidence": {"ok": True, "reason": None}}
    path = os.path.join(data_dir, FT.STATS_FILE)
    doc, status = _read_json_status(path)
    if doc is None and status == "missing":
        out.update(state="off", verdict="CLEAN",
                   reason=f"{FT.STATS_FILE} missing: the taps have not "
                          "written a day book yet")
        return out
    if doc is None or not isinstance(doc.get("days"), dict):
        out.update(verdict="EVIDENCE-MISSING",
                   reason=f"{FT.STATS_FILE} unreadable",
                   evidence={"ok": False,
                             "reason": f"{FT.STATS_FILE} unreadable"})
        return out
    written = _num(doc.get("written_at"))
    out["written_age_s"] = (round(max(0.0, now - written), 1)
                            if written is not None else None)
    out["modes"] = {k: v for k, v in (doc.get("modes") or {}).items()
                    if v in ("shadow", "live")}
    today = doc["days"].get(day)
    if not isinstance(today, dict):
        out.update(verdict="CLEAN", reason="no tap activity today")
        return out
    for mode, b in (today.get("marks") or {}).items():
        if not isinstance(b, dict):
            continue
        out["mark_age_p50"][mode] = {
            "fired": FT.p50(b.get("fired_age")),
            "freshest": FT.p50(b.get("freshest_age"))}
        out["mark_age"][mode] = {
            "fired": FT.summary(b, "fired_age"),
            "freshest": FT.summary(b, "freshest_age")}
        out["mark_samples"][mode] = {
            "cycles": int(b.get("cycles") or 0),
            "slot_coins": int(b.get("slot_coins") or 0),
            "n": int(b.get("fired_age_n") or 0)}
        out["fomo_won"][mode] = int(b.get("fomo_won") or 0)
        out["fomo_rejected"][mode] = int(b.get("fomo_rejected") or 0)
        out["rejected_reasons"][mode] = dict(b.get("rejected_reasons") or {})
    out["exits"] = {m: {str(s): int(n) for s, n in (v or {}).items()}
                    for m, v in (today.get("exits") or {}).items()
                    if isinstance(v, dict)}
    for mode, b in (today.get("nominations") or {}).items():
        if not isinstance(b, dict):
            continue
        out["nominations"][mode] = {
            "rows": int(b.get("rows") or 0),
            "admitted": int(b.get("admitted") or 0),
            "rejected": int(b.get("rejected") or 0),
            "lead_unknown": int(b.get("lead_unknown") or 0),
            "by_feed": dict(b.get("by_feed") or {})}
        out["nomination_lead_p50_s"][mode] = FT.p50(b.get("lead"))
        out["nomination_lead_s"][mode] = FT.summary(b, "lead")
    out["fomo_only_opens"] = int(today.get("fomo_only_opens") or 0)
    out["fomo_only_open_refused"] = int(
        today.get("fomo_only_open_refused") or 0)
    shadow_fomo_exits = int((out["exits"].get("shadow") or {}).get("fomo", 0))
    reasons = []
    verdict = "CLEAN"
    if out["fomo_only_opens"] > 0:
        verdict = "LEAK"
        reasons.append(f"{out['fomo_only_opens']} decision(s) on a Fomo "
                       "price alone")
    if shadow_fomo_exits > 0:
        verdict = "LEAK"
        reasons.append(f"{shadow_fomo_exits} exit(s) fired from a Fomo "
                       "mark under shadow")
    if verdict == "CLEAN":
        for mode in out["fomo_rejected"]:
            if out["fomo_rejected"][mode] > out["fomo_won"].get(mode, 0) > 0 \
                    or (out["fomo_rejected"][mode] > 0
                        and out["fomo_won"].get(mode, 0) == 0):
                verdict = "WATCH"
                reasons.append(f"{mode}: band rejected "
                               f"{out['fomo_rejected'][mode]} vs won "
                               f"{out['fomo_won'].get(mode, 0)}")
        if out["written_age_s"] is not None \
                and out["written_age_s"] > CAT1_FOMO_TAPS_STALE_S \
                and any(v.get("cycles") for v in out["mark_samples"].values()):
            verdict = "WATCH"
            reasons.append(f"day book {out['written_age_s'] / 3600:.1f}h old")
    out["verdict"] = verdict
    out["reason"] = "; ".join(reasons) or None
    return out


def _fmt_n(v) -> str:
    return "n/a" if v is None else str(v)


def _with_wallets(count: int, wallets: list) -> str:
    return f"{count} ({','.join(wallets)})" if count and wallets else str(count)


_CAT1_WALLET_KEYS = (("irrecoverable", "irrecoverable"),
                     ("stale-window", "stale_window"), ("reset", "reset"),
                     ("owed-overflow", "owed_overflow"),
                     ("baseline-no-cursor", "baseline_no_cursor"),
                     ("strikes", "strikes"), ("stale-event", "stale_event"),
                     ("process-error", "process_error"))


def _by_class(d: dict | None, signed: bool = False) -> str:
    fmt = "{k} {v:+d}" if signed else "{k} {v}"
    return ", ".join(fmt.format(k=k, v=v) for k, v in sorted((d or {}).items()))


def cat1_area_lines(report: dict) -> dict:
    """{area: one compact line} — shared by the log line and the card."""
    w, d, b = report["wallet"], report["dupes"], report["blocks"]
    h, t = report["http"], report["trading"]
    ww = w.get("wallets") or {}
    wallet = " ".join(f"{label} {_with_wallets(w[key], ww.get(key) or [])}"
                      for label, key in _CAT1_WALLET_KEYS)
    dupes = ("duplicate-signature "
             f"{_with_wallets(d['count'], d.get('wallets') or [])}")
    if b.get("map_total") is None:
        map_part = f"map {b.get('map_state')}"
    else:
        if b.get("map_delta") is None:
            delta = "first snapshot"
        else:
            delta = (f"{b['map_delta']:+d} in "
                     f"{_fmt_n(b.get('map_delta_since_h'))}h: "
                     f"{_by_class(b.get('map_delta_by_class'), True) or 'no change'}")
        map_part = (f"map {b['map_total']} ({_by_class(b.get('map_by_class'))})"
                    f"; {delta}")
    blocks = (f"gate refusals {b['gate_refusals']} "
              f"({_by_class(b.get('gate_by_class')) or 'none'}); {map_part}; "
              f"lineage-stale-skipped {_fmt_n(b.get('lineage_stale_skipped'))}"
              f" replay-flagged {_fmt_n(b.get('replay_flagged'))}")
    http = (f"rebuilds {_fmt_n(h['rebuilds'])} phantoms {_fmt_n(h['phantoms'])}"
            f" timeouts {_fmt_n(h['timeouts'])} host-saturated "
            f"{_fmt_n(h['host_saturated'])}; pulse trading-dead "
            f"{h['trading_dead']} restarts {h['restarts']} "
            f"evidence-unavailable {h['evidence_unavailable']} "
            f"spooled-replayed {h['spooled_replayed']}; watchdog dead "
            f"{h['watchdog_dead']} resumed {h['watchdog_resumed']} "
            f"unsavable {h['watchdog_unsavable']}")
    trading = (f"opens {t['opens']} closes {t['closes']} realized "
               f"{t['realized_usd']:+.2f} USD positions "
               f"{_fmt_n(t['positions'])}")
    out = {"wallet": wallet, "dupes": dupes, "blocks": blocks,
           "http": http, "trading": trading,
           "budget": _cat1_budget_line(report.get("budget")),
           "roster": _cat1_roster_line(report.get("roster")),
           "discovery": _cat1_discovery_line(report.get("discovery")),
           "copy_grade": _cat1_copy_grade_line(report.get("copy_grade")),
           "fomo_taps": _cat1_fomo_taps_line(report.get("fomo_taps"))}
    # 1E: an area whose rows could not be read leads with WHY (which
    # source failed, hours covered) — the counts after it are what the
    # readable remainder held, not the day
    for area in ("wallet", "dupes", "blocks", "http"):
        block = report.get(area) or {}
        if block.get("verdict") == "EVIDENCE-MISSING":
            reason = ((block.get("evidence") or {}).get("reason")
                      or "audit rows unreadable")
            out[area] = f"evidence missing: {reason}; counts seen: {out[area]}"
    return out


def _cat1_budget_line(b) -> str:
    """real/charged for the governed grading total and each governed
    key, the day's spend against its budget, then the hosts as
    information — or why there is nothing to compare."""
    if not isinstance(b, dict):
        return "n/a"
    if b.get("state") == "off" or not b.get("hosts"):
        return str(b.get("reason") or "n/a")
    bits = []
    gov = b.get("governed") or {}
    gr = gov.get("grading")
    if gr:
        bits.append(f"grading {gr['real']:,}/{gr['charged']:,} "
                    f"({gr['gap_pct']:.1f}%)")
    for k, v in sorted((gov.get("keys") or {}).items()):
        bits.append(f"{k} {v['real']:,}/{v['charged']:,} "
                    f"({v['gap_pct']:.1f}%)"
                    + (f" cap {v['cap']:,}" if v.get("cap") else ""))
    spend = b.get("grading") or {}
    if spend:
        bits.append(f"day {spend['spent']:,}/{spend['budget']:,} "
                    f"({spend['pct']:.1f}%)" if spend.get("budget")
                    else f"day {spend['spent']:,}")
    hosts = "; ".join(f"{_cat1_host_short(h)} {v['real']:,}/{v['charged']:,}"
                      for h, v in sorted(b["hosts"].items()))
    line = "real/charged " + "; ".join(bits)
    if hosts:
        line += f"; hosts (info) {hosts}"
    if b.get("reason"):
        line += f"; {b['reason']}"
    return line


def _cat1_roster_line(b) -> str:
    """counts per tier; moves today by rule; leaks (named up to five)."""
    if not isinstance(b, dict):
        return "n/a"
    if b.get("state") == "off" or not b.get("counts"):
        return str(b.get("reason") or "n/a")
    c = b.get("counts") or {}
    tiers = " ".join(f"{t} {c.get(t, 0)}" for t in
                     ("leader", "sensor", "slow", "watch", "own-ws", "bench",
                      "retired"))
    mv = b.get("moves") or {}
    moves = ", ".join(f"{r} {n}" for r, n in sorted(mv.items(),
                                                   key=lambda kv: -kv[1])[:8])
    line = (f"{tiers}; moves today {b.get('moves_total', 0)}"
            + (f" ({moves})" if moves else "")
            + (f"; unnamed {b['unnamed']}" if b.get("unnamed") else "")
            + f"; leaks {b.get('leaks_total', 0)}")
    if b.get("leaks"):
        line += " (" + " ".join(w[:6] + "…" for w in b["leaks"][:5]) + ")"
    return line


def _cat1_copy_grade_line(b) -> str:
    """graded (pass / fail / small-sample); today's copy-grade moves;
    demoted total; the week-after: demoted shadow vs kept live."""
    if not isinstance(b, dict):
        return "n/a"
    if b.get("state") == "off":
        return str(b.get("reason") or "n/a")
    rules = b.get("rules_today") or {}
    moves = ", ".join(f"{r} {n}" for r, n in sorted(rules.items(),
                                                   key=lambda kv: -kv[1]))
    line = (f"graded {b.get('graded', 0)} (pass {b.get('passing', 0)}, "
            f"fail {b.get('failing', 0)}, small-sample "
            f"{b.get('small_sample', 0)}); demoted today "
            f"{b.get('demoted_today', 0)}, comebacks {b.get('comebacks_today', 0)}"
            + (f" ({moves})" if moves else "")
            + f"; demoted total {b.get('demoted_total', 0)}")
    if b.get("failing_wallets"):
        line += " failing (" + " ".join(w[:6] + "…" for w in
                                         b["failing_wallets"][:5]) + ")"
    wk = b.get("week_after") or {}
    dm, kp = wk.get("demoted") or {}, wk.get("kept") or {}

    def _pct(v):
        return "n/a" if v is None else f"{v:+.1f}%"

    def _usd(v):
        return "n/a" if v is None else f"{v:+.2f} USD"

    line += (f"; week-after: demoted shadow {dm.get('marks', 0)} marks "
             f"{_pct(dm.get('pct_per_mark'))}/mark "
             f"({_usd(dm.get('usd_per_close_eq'))}/close-eq) vs kept live "
             f"{kp.get('closes', 0)} closes {_pct(kp.get('pct_per_close'))}/close "
             f"({_usd(kp.get('usd_per_close'))}/close)")
    kb = wk.get("kept_beats_demoted")
    line += (" — kept beats demoted" if kb is True
             else " — DEMOTED BEATS KEPT" if kb is False
             else f" — under {CAT1_COPY_GRADE_MIN_N} on a side, no verdict")
    return line


def _cat1_fomo_taps_line(b) -> str:
    """per mode: mark age p50 fired/freshest on Fomo-slot coins, fomo
    won/rejected; exits by firing source; nominations and lead p50 per
    mode; fomo-only opens."""
    if not isinstance(b, dict):
        return "n/a"
    if b.get("state") == "off":
        return str(b.get("reason") or "n/a")

    def _s(v):
        return "n/a" if v is None else f"{v:.2f}s"

    def _pp(summary_or_p50):
        # p50/p90/max when the book carries the summary, else the p50
        if isinstance(summary_or_p50, dict):
            return (f"p50 {_s(summary_or_p50.get('p50'))} p90 "
                    f"{_s(summary_or_p50.get('p90'))} max "
                    f"{_s(summary_or_p50.get('max'))}")
        return f"p50 {_s(summary_or_p50)}"

    bits = []
    modes = b.get("modes") or {}
    for mode, ages in sorted((b.get("mark_age_p50") or {}).items()):
        n = (b.get("mark_samples") or {}).get(mode) or {}
        full = (b.get("mark_age") or {}).get(mode) or {}
        fired = full.get("fired") or ages.get("fired")
        freshest = full.get("freshest") or ages.get("freshest")
        bits.append(
            f"marks {mode}: slot coins age fired {_pp(fired)}"
            f" / freshest {_pp(freshest)} ({n.get('n', 0)} samples,"
            f" {n.get('cycles', 0)} cycles); fomo won "
            f"{(b.get('fomo_won') or {}).get(mode, 0)} rejected "
            f"{(b.get('fomo_rejected') or {}).get(mode, 0)}")
    if not bits:
        bits.append(f"marks {modes.get('marks') or 'shadow'}: no held coin "
                    "marked today")
    exits = b.get("exits") or {}
    if exits:
        bits.append("exits by firing mark " + "; ".join(
            f"{mode} " + ", ".join(f"{s} {n}" for s, n in sorted(v.items()))
            for mode, v in sorted(exits.items())))
    else:
        bits.append("exits by firing mark: none")
    noms = b.get("nominations") or {}
    for mode, v in sorted(noms.items()):
        lead = ((b.get("nomination_lead_s") or {}).get(mode)
                or (b.get("nomination_lead_p50_s") or {}).get(mode))
        feeds = ", ".join(f"{f} {n}" for f, n in sorted(
            (v.get("by_feed") or {}).items(), key=lambda kv: -kv[1])[:6])
        line = (f"nominations {mode}: {v.get('rows', 0)} rows, lead "
                f"{_pp(lead)}")
        if v.get("lead_unknown"):
            line += f" (lead unknown {v['lead_unknown']})"
        if mode == "live":
            line += (f" (admitted {v.get('admitted', 0)}, rejected "
                     f"{v.get('rejected', 0)})")
        if feeds:
            line += f" [{feeds}]"
        bits.append(line)
    if not noms:
        bits.append(f"nominations {modes.get('nominations') or 'shadow'}: "
                    "no live-feed arrival today")
    bits.append(f"fomo-only opens {b.get('fomo_only_opens', 0)} (refused "
                f"{b.get('fomo_only_open_refused', 0)})")
    if b.get("reason"):
        bits.append(str(b["reason"]))
    return "; ".join(bits)


def _cat1_discovery_line(b) -> str:
    if not isinstance(b, dict):
        return "n/a"
    if b.get("state") == "off" or not b.get("sources"):
        return str(b.get("reason") or "n/a")
    line = str(b.get("line") or "n/a")
    top = b.get("top_reasons") or []
    if top:
        line += "; top reasons " + ", ".join(top)
    return line


def format_cat1_line(report: dict) -> str:
    parts = cat1_area_lines(report)
    areas = ["wallet", "dupes", "blocks", "http", "trading"]
    for extra in ("budget", "roster", "discovery", "copy_grade"):
        if isinstance(report.get(extra), dict):
            areas.append(extra)
    return (f"CAT-1 TRUTH {report['day']} ({report['window_h']:.0f}h) — "
            + " | ".join(f"{a.upper()} {report[a]['verdict']}: {parts[a]}"
                         for a in areas)
            + f" | OVERALL {report['overall']}")


def cat1_alert_row(report: dict, *, now: float) -> dict:
    """The discord-alerts.jsonl row (kind pulse, rendered by discordbot
    as the titled card)."""
    return {"kind": "pulse", "status": "info", "at": now,
            "failures": ["cat1-truth"],
            "detail": {"cat1-truth": report}, "action": "alert-only",
            "source": "cat1-truth"}


def _cat1_stamp_path(data_dir: str) -> str:
    return os.path.join(RESTART_STAMP_DIR,
                        f"{CAT1_STAMP_PREFIX}{_stamp_key(data_dir)}")


def _cat1_sent_today(data_dir: str, state: dict, day: str) -> bool:
    """Three independent memories (round-5 pattern), any one suffices:
    the state file, the tmpfs stamp, and the alerts file's own tail (the
    row IS the evidence: if it landed, it is there)."""
    sent = state.get(CAT1_STATE_KEY)
    if isinstance(sent, dict) and sent.get("day") == day:
        return True
    try:
        with open(_cat1_stamp_path(data_dir), encoding="utf-8") as fh:
            if fh.read().strip() == day:
                return True
    except OSError:
        pass
    for row in _read_jsonl_tail(os.path.join(data_dir, ALERTS_FILE),
                                4 * 1024 * 1024):
        detail = row.get("detail")
        if (row.get("kind") == "pulse" and isinstance(detail, dict)
                and isinstance(detail.get("cat1-truth"), dict)
                and detail["cat1-truth"].get("day") == day):
            return True
    return False


def _cat1_stage(data_dir: str, now: float, state: dict, result: dict) -> None:
    """Runs AFTER the hard verdict is settled, inside its own try/except:
    a broken report can neither hide a dead job nor trigger anything.
    Never references the restart helper."""
    result["cat1_truth"] = None
    try:
        if not _cat1_due(now):
            return
        day = _cat1_day(now)
        if _cat1_sent_today(data_dir, state, day):
            return
        report = cat1_truth(data_dir, now=now)
        line = format_cat1_line(report)
        if not _alert(data_dir, cat1_alert_row(report, now=now)):
            # nothing landed, nobody was told: the next tick tries again
            _log(data_dir, now, f"CAT-1 TRUTH {day}: discord append failed "
                                f"({ALERTS_FILE} unwritable) — retry next tick")
            return
        _log(data_dir, now, line)
        state[CAT1_STATE_KEY] = {"day": day, "at": now}
        try:
            os.makedirs(RESTART_STAMP_DIR, exist_ok=True)
            with open(_cat1_stamp_path(data_dir), "w", encoding="utf-8") as fh:
                fh.write(day)
        except OSError:
            pass
        path = os.path.join(data_dir, CAT1_LATEST_FILE)
        tmp = f"{path}.tmp-{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(report, fh, sort_keys=True, indent=1)
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        result["cat1_truth"] = report["overall"]
    except Exception as e:
        _log(data_dir, now, f"CAT-1 TRUTH stage error: {type(e).__name__}: {e}")



def run_check(data_dir: str, *,
              now: float | None = None,
              runner=subprocess.run,
              radar_stale_s: float = DEFAULT_RADAR_STALE_S,
              state_stale_s: float = DEFAULT_STATE_STALE_S,
              ledger_quiet_s: float = DEFAULT_LEDGER_QUIET_S,
              restart_cap_s: float = DEFAULT_RESTART_CAP_S,
              soft_cap_s: float = DEFAULT_SOFT_CAP_S,
              service: str = SERVICE,
              health: dict | None = None,
              trading_dead_enabled: bool = False,
              trading_dead_s: float = DEFAULT_TRADING_DEAD_S,
              trading_dead_sources=DEFAULT_TRADING_DEAD_SOURCES,
              trading_dead_market_hosts=DEFAULT_TRADING_DEAD_MARKET_HOSTS,
              clock_skew_s: float = DEFAULT_CLOCK_SKEW_S,
              cat1_truth: bool = False) -> dict:
    """One pulse. Returns {"failures", "soft_failures", "action", "alerted",
    "health"}.

    action: "none" | "restart" | "restart-failed" | "restart-capped"
            | "alert-only" (soft, or the lone HARD evidence-unavailable)
            | "soft-capped" (soft, deduped).
    alert_fallback: None, or how the HARD row reached Discord when the
            local append failed (cold attack D-1): "webhook" |
            "webhook-failed" | "no-webhook-url".
    health: None unless the soft health stage is enabled (health_options
            with enabled=True); it never changes action or failures.
    cat1_truth: None, or the day's overall verdict when the once-a-day
            CAT-1 TRUTH row was sent on this tick (cat1_truth=True); the
            stage runs after the verdict and never changes it."""
    now = time.time() if now is None else now
    state_path = os.path.join(data_dir, STATE_FILE)
    state = _load_state_with_spool(data_dir, state_path)   # re-attack V
    _replay_spooled_alerts(data_dir, now)          # cold attack D3.2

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

    # HARD 4 (2026-09-21): loop alive but no HTTP response from any host.
    # Its own try/except: a broken probe must neither hide a dead job nor
    # invent one — it carries the last verdict, exactly like lost evidence.
    if trading_dead_enabled:
        try:
            dead, why = _trading_dead(
                data_dir, now, state, dead_s=float(trading_dead_s),
                sources_wanted=tuple(str(s) for s in trading_dead_sources),
                skew_s=float(clock_skew_s),
                market_hosts=tuple(str(h) for h in trading_dead_market_hosts))
        except Exception as e:
            prev = state.get(TRADING_DEAD_KEY)
            prev = prev if isinstance(prev, dict) else {}
            dead = bool(prev.get("dead"))
            why = (f"{prev.get('detail') or 'trading dead'} — carried: "
                   f"probe error {type(e).__name__}: {e}")
            _log(data_dir, now, f"HARD trading-dead probe error: "
                                f"{type(e).__name__}: {e}")
        if dead is None:
            # cold attack D-2 (2026-09-21): HARD, alert-only (see the probe)
            failures.append("evidence-unavailable")
            detail["evidence-unavailable"] = why
        elif dead:
            failures.append("trading-dead")
            detail["trading-dead"] = why

    result = {"failures": failures, "soft_failures": [], "action": "none",
              "alerted": False, "alert_fallback": None, "health": None,
              "cat1_truth": None}
    state["last_run_at"] = now

    if failures:
        restartable = [f for f in failures if f != "evidence-unavailable"]
        last_restart = float(state.get("last_restart_at") or 0)
        if not restartable:
            # cold attack D-2 (2026-09-21): evidence-unavailable alone
            # alarms and restarts nothing; alongside a real HARD failure
            # the restart below proceeds as before
            action = "alert-only"
        else:
            # cold attack D-1 (2026-09-21): the cap is the NEWEST of three
            # evidences — the state file's last_restart_at, systemd's
            # ActiveEnterTimestamp (asked through the same runner), and the
            # tmpfs stamp (RESTART_STAMP_DIR). On a full or read-only data
            # disk the state file cannot be saved, so it alone let every
            # 5-minute tick restart the daemon; systemd's stamp and tmpfs
            # both survive that disk. The systemd stamp counts only while
            # the unit is active: for an inactive unit it is the start of a
            # process that has since died, and starting it again is not
            # hammering. Still uncovered, plainly: tmpfs unwritable AND
            # systemd silent AND the data disk unsavable — three
            # independent failures at once (a reboot clears tmpfs, but a
            # reboot also restarts the daemon, and systemd then knows).
            if "service-inactive" not in failures:
                since = _unit_active_since(service, runner, now)
                if since is not None:
                    last_restart = max(last_restart, since)
            stamp = _read_restart_stamp(data_dir)
            if stamp is not None and stamp <= now + DEFAULT_CLOCK_SKEW_S:
                last_restart = max(last_restart, stamp)
            capped = (now - last_restart) < restart_cap_s
            if capped:
                action = "restart-capped"
            else:
                action = ("restart" if _restart(service, runner)
                          else "restart-failed")
                # a failed restart attempt still burns the cap slot —
                # hammering systemctl every 5 minutes fixes nothing the
                # alarm won't
                state["last_restart_at"] = now
                _write_restart_stamp(data_dir, now)      # cold attack D-1
        result["action"] = action
        # cold attack D-1 (2026-09-21): append, or POST the webhook directly
        result["alerted"], result["alert_fallback"] = _alert_hard(
            data_dir, now, {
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
              "alert-only": "evidence unavailable — alarm only, no restart "
                            "on evidence nobody can read",
              }[action] + ("" if result["alerted"]
                           else " (discord append failed)"))
        _health_stage(data_dir, now, runner, state, health, result)
        if cat1_truth:
            _cat1_stage(data_dir, now, state, result)
        result["state_saved"] = _settle_state(data_dir, now, state_path,
                                              state)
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
    _health_stage(data_dir, now, runner, state, health, result)
    if cat1_truth:
        _cat1_stage(data_dir, now, state, result)
    result["state_saved"] = _settle_state(data_dir, now, state_path, state)
    return result


def main(argv: list[str] | None = None) -> int:
    from . import config
    parser = argparse.ArgumentParser(
        description="memehound job-liveness pulse (external watchdog)")
    parser.add_argument("--data", default=None,
                        help="data dir (default: config data_dir)")
    parser.add_argument("--cat1-truth", action="store_true",
                        help="print the CAT-1 TRUTH line for the last 24h "
                             "from the live files now (read-only: no alert "
                             "row, no log line, no state) and exit")
    parser.add_argument("--json", action="store_true",
                        help="with --cat1-truth: also print the report")
    parser.add_argument("--health-preview", action="store_true",
                        help="run ONLY the soft health probes against the "
                             "live files and print the findings; writes "
                             "nothing, restarts nothing, ignores the knob")
    args = parser.parse_args(argv)
    cfg = config.load()
    pc = cfg.pulsecheck
    data_dir = args.data or cfg.data_dir
    health = health_options_from_config(pc)
    if args.cat1_truth:
        report = cat1_truth(data_dir)
        print(format_cat1_line(report))
        if args.json:
            print(json.dumps(report, sort_keys=True, indent=1))
        return 0
    if args.health_preview:
        print(json.dumps(preview_health(data_dir, opts=health),
                         sort_keys=True, indent=1))
        return 0
    result = run_check(
        data_dir,
        radar_stale_s=float(pc.radar_stale_min) * 60,
        state_stale_s=float(pc.state_stale_min) * 60,
        ledger_quiet_s=float(pc.ledger_quiet_h) * 3600,
        restart_cap_s=float(pc.restart_cap_min) * 60,
        soft_cap_s=float(pc.soft_alert_cap_h) * 3600,
        service=str(pc.service),
        health=health,
        trading_dead_enabled=bool(pc.trading_dead_enabled),
        trading_dead_s=float(pc.trading_dead_min) * 60,
        trading_dead_sources=tuple(str(s) for s in pc.trading_dead_sources),
        trading_dead_market_hosts=tuple(
            str(h) for h in getattr(pc, "trading_dead_market_hosts",
                                    DEFAULT_TRADING_DEAD_MARKET_HOSTS)),
        clock_skew_s=float(pc.clock_skew_s),
        # CAT-1 TRUTH daily line (2026-09-21): on unless the config says
        # pulsecheck.cat1_truth_enabled: false (no yaml edit needed)
        cat1_truth=bool(getattr(pc, "cat1_truth_enabled", True)))
    print(json.dumps(result, sort_keys=True))
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
