"""CLI, orchestrator, and dashboard — where all the pieces run together."""
from __future__ import annotations

import contextlib

import argparse
import asyncio
import json
import math
import os
import re
import sqlite3
import sys
import textwrap
import time
import warnings
from collections import Counter, deque

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import (__version__, bench as bench_mod, brief, cohort, config,
               confluence,
               diagnostics as diag_mod, gradegovernor, minerdrip, revalpool,
               roster as roster_mod, safety, scout as scout_mod, selfreload,
               sources as S, ui, wallet_control, walletcache)
from .audit import AuditTrail, token_snapshot
from .clusters import Clusters
from .discovery_work import (DiscoveryNomination, NominationResult,
                             is_policy_nomination)
from .eventbus import set_default_bus
from .http import HTTP
from .jupiter_priority import (
    DEVELOPER, FREE_CANDIDATES, FREE_DUST_A, FREE_DUST_B,
    developer_background_batches, prioritize_dust, prioritize_positions,
    record_quote_observation, select_position_quotes,
)
from .live import LiveExecutor, live_recovery_loop
from .live_integrity import (acknowledge_corrupt_state,
                             initialize_live_state)
from .logdb import db_file_size
from .maintenance import (
    LatestMaintenanceWorker,
    MaintenanceSnapshot,
    PriceObservation,
    wait_for_event_or_stop,
)
from .models import Token, WalletEvent
from .shadow_outcomes import PENDING, outcome_status
from .rpc import Rpc
from .scanner import Scanner, price_values
from .servicehealth import ServiceHealthMonitor
from .traderdb import TraderDB
from .tracker import Tracker, wallet_history
from .trader import Trader, trade_label
from .ws import WsFeed

console = Console()

# lines with these prefixes are pushed to the webhook (if configured)
ALERT_PREFIXES = ("🟩", "🟥", "💀", "🕸", "🛡", "🧠", "🟢", "⚡", "⛔")
TOP_REFRESH_PER_SECOND = 10
FEED_SCROLL_MAX = 500
FEED_SCROLL_PAGE = 10
TOP_INTEL_TAIL_BASE = 5000
TOP_INTEL_TAIL_MAX = 15000
MOUSE_ON = "\x1b[?1007s\x1b[?1007l\x1b[?1000h\x1b[?1002h\x1b[?1006h"
MOUSE_OFF = "\x1b[?1006l\x1b[?1002l\x1b[?1000l\x1b[?1007r"
MOUSE_SGR_RE = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])$")

RADAR_FILE = "radar.json"
LAUNCHES_LIVE_FILE = "launches_live.json"
GROWTH_TRACK_FILE = "growth-track.json"
UI_COMMANDS_FILE = "ui_commands.jsonl"
UI_REPLIES_FILE = "ui_replies.jsonl"    # daemon → viewer answers (search
                                        # cards, buy refusal reasons)

# Pool-WSS slots reserved for OPEN POSITIONS. The bag fast tier is added on
# top of this number, never carved out of it — measured 2026-08-05, a
# position pool sub streams 91.1 MB/day against 0.0-1.1 MB/day for a bag
# pool, so the position tier is both the money and essentially the whole
# byte bill; it is never the thing that gives way.
POOL_POSITION_SUBS = 12
INCREMENTAL_DISCOVERY_WAKE_S = 5.0


def _launch_involved(trader, prices) -> dict:
    """mint -> our action string for the launch pipeline (holding / exited)."""
    out = {}
    for mint, pos in getattr(trader, "positions", {}).items():
        pct = None
        try:
            cur = prices.get(mint) if prices else None
            entry = float(getattr(pos, "entry_price", 0) or 0)
            if cur and entry:
                pct = (float(cur) / entry - 1) * 100
        except (TypeError, ValueError, ZeroDivisionError):
            pct = None
        out[mint] = ("holding" if pct is None else f"holding {pct:+.0f}%")
    closes = getattr(trader, "recent_close_rows", None)
    for row in (closes(60) if callable(closes) else []):  # most-recent wins
        m = row.get("mint")
        if m and m not in out:
            pnl = row.get("pnl_usd")
            out[m] = (f"{row.get('reason', 'closed')}"
                      f"{'' if pnl is None else f' ${pnl:+.2f}'}")
    return out


def _stage_by_mint(launchlane, lcfg, ranked) -> dict:
    """Pipeline stage/verdict per still-active launch, indexed by mint."""
    from .launch import pipeline_rows
    launches = getattr(launchlane, "launches", None)
    if not launches:
        return {}
    radar_by_mint = {getattr(t, "mint", None):
                     {"verdict": getattr(t, "verdict", None),
                      "score": getattr(t, "score", None)}
                     for t in (ranked or [])}
    rows = pipeline_rows(launches, lcfg, radar_by_mint, limit=1000)
    return {r["mint"]: r for r in rows}
RADAR_KEYS = ("mint", "symbol", "price_usd", "score", "trend", "spark",
              "safety", "momentum", "liquidity_usd", "fdv",
              "market_cap_usd",
              "vol_m5", "vol_h1",
              "chg_m5", "chg_m30", "chg_h1", "chg_h24",
              "pair_created_ms", "pair_address", "dex", "seen_at",
              "roundtrip_pct", "in_roster", "in_watch",
              "mint_renounced", "freeze_renounced", "rug_score", "verdict",
              "boosts", "tape_organic", "inflow_dumb",
              "phase", "whale_net_sol", "dolphin_net_sol",
              "large_buyers", "flow_breadth", "gmgn_rank",
              "gmgn_hot_level", "gmgn_visiting_count",
              "gmgn_smart_degen_count", "gmgn_renowned_count",
              "gmgn_smart_buyers", "gmgn_kol_buyers",
              "gmgn_smart_buy_count", "gmgn_kol_buy_count",
              "gmgn_smart_buy_usd", "gmgn_kol_buy_usd",
              "gmgn_last_buy_at", "gmgn_holder_count",
              "gmgn_signal_count", "gmgn_rug_ratio",
              "gmgn_top10_holder_rate", "gmgn_bundler_rate",
              "gmgn_insider_rate", "gmgn_sniper_count",
              "gmgn_is_wash_trading", "gmgn_is_honeypot",
              "gmgn_creator_token_status", "gmgn_launchpad",
              "gmgn_kline_trend_pct", "gmgn_kline_volume_usd")
def dump_radar(path: str, ranked: list[Token], scans: int, scan_s: float,
               top_series=None, ws_mb: float = 0.0):
    """Publish the board so `top` can render it without running an engine."""
    rows = []
    from .field_provenance import snapshot_fields
    for t in ranked:
        row = {k: getattr(t, k) for k in RADAR_KEYS}
        row["gmgn_signal_types"] = sorted(t.gmgn_signal_types)
        row["sources"] = sorted(t.sources)
        row["smart"] = len(t.smart_buyers)
        # the actual wallet addresses, not just the count — the top viewer
        # splits the badge into copyable (🧠 roster) vs watch-only (👀), and
        # a bare count made that split impossible: every tracked buyer
        # rendered as watch-only in `top` (the operator's "brain" complaint)
        row["smart_wallets"] = sorted(str(w) for w in t.smart_buyers)
        row['field_provenance'] = snapshot_fields(t)
        rows.append(row)
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"t": time.time(), "scans": scans,
                       "scan_s": scan_s, "rows": rows, "ws_mb": ws_mb,
                       "top_series": top_series}, f)
        os.replace(tmp, path)
    except OSError:
        pass


def load_radar(path: str) -> tuple[list[Token], dict]:
    from .field_provenance import restore_fields
    try:
        with open(path, encoding="utf-8") as f:
            blob = json.load(f)
    except (OSError, ValueError):
        return [], {}
    toks = []
    for row in blob.get("rows", []):
        smart = row.pop("smart", 0)
        smart_wallets = row.pop("smart_wallets", None)
        srcs = row.pop("sources", [])
        sigs = row.pop("gmgn_signal_types", [])
        tok = Token(**{k: v for k, v in row.items() if k in RADAR_KEYS})
        tok.sources = set(srcs)
        tok.gmgn_signal_types = set(sigs)
        # real addresses when the daemon published them (needed for the
        # 🧠-vs-👀 roster split); count-only placeholder for old snapshots
        tok.smart_buyers = (set(smart_wallets) if smart_wallets is not None
                            else set(range(smart)))
        restore_fields(tok, row.get('field_provenance'))
        toks.append(tok)
    return toks, blob


def _watch_cmdline(argv: list[str]) -> bool:
    if not argv or "python" not in os.path.basename(argv[0]):
        return False
    for i, arg in enumerate(argv[:-1]):
        if os.path.basename(arg) == "run.py" and argv[i + 1] == "watch":
            return True
    return False


def _pid_is_watch(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [p.decode("utf-8", "ignore") for p in f.read().split(b"\0") if p]
    except OSError:
        return False
    return _watch_cmdline(argv)


# last verified pid per data_dir: under systemd there is no watch.pid, so
# every daemon_pid() fell through to a pgrep subprocess — measured 2026-07-11
# at ~36 ms per call, and the top viewer runs it on every render tick.  A pid
# we already found is re-verified via /proc (microseconds); pgrep only runs
# again once that pid is gone.
_daemon_pid_cache: dict[str, int] = {}


def daemon_pid(data_dir: str) -> int | None:
    """The running watch daemon's pid — via pid file (start.sh) or process
    table (systemd service), whichever answers."""
    cached = _daemon_pid_cache.get(data_dir)
    if cached is not None:
        if _pid_is_watch(cached):
            return cached
        del _daemon_pid_cache[data_dir]
    try:
        with open(os.path.join(data_dir, "watch.pid"), encoding="utf-8") as f:
            pid = int(f.read().split()[0])
        if pid != os.getpid() and _pid_is_watch(pid):
            _daemon_pid_cache[data_dir] = pid
            return pid
    except (OSError, ValueError):
        pass
    import subprocess
    try:
        out = subprocess.run(["pgrep", "-f", "[p]ython.*run.py watch"],
                             capture_output=True, text=True, timeout=5)
        pids = [int(p) for p in out.stdout.split() if p.strip()]
        pids = [p for p in pids if p != os.getpid() and _pid_is_watch(p)]
        if pids:
            _daemon_pid_cache[data_dir] = pids[0]
            return pids[0]
        return None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


# cold attack F4.1 (2026-09-21, round 5): which subcommands may write.
# `passive` used to be decided from the process table ONCE, at App
# construction, for every command but `watch`. memehound.service is
# Restart=on-failure with RestartSec=15s, so for 15 s after every crash
# (and the whole hour after a failed pulse restart) no daemon is in the
# table — and any viewer built then (`brief` from the autopsy timer,
# `report`, the operator's own `status`/`top` while the daemon crash-
# loops) was a full writer for its whole life: it rewrote
# wallet-cursors.json, decisions.jsonl and memehound.db with retention
# armed. A pure viewer is passive unconditionally now. scan/scout/grade
# legitimately write when they run ALONE (no daemon is meant to run);
# they keep the process-table rule with a second witness: the systemd
# unit's state — a unit that is active, activating (auto-restart) or on
# its way down owns the data dir, so the command is a viewer.
PASSIVE_VIEWER_COMMANDS = frozenset({
    "check", "wallet", "report", "brief", "hold", "status",
    "trade-watchdog", "top"})
WRITER_WHEN_ALONE_COMMANDS = frozenset({"scan", "scout", "grade"})
_DAEMON_OWNED_UNIT_STATES = frozenset({
    "active", "activating", "reloading", "deactivating"})


def _daemon_unit_state() -> str:
    """ActiveState of the daemon's user unit, or "unknown" when systemd
    cannot be asked (no systemd, a timeout, a dev box). Never raises."""
    import subprocess
    from .pulsecheck import SERVICE
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", SERVICE, "-p", "ActiveState",
             "--value"], capture_output=True, text=True, timeout=5)
        state = (out.stdout or "").strip().lower()
        return state or "unknown"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"


def daemon_unit_owns_data_dir() -> bool:
    """True when the daemon's unit is running, restarting or stopping —
    the crash window included. "inactive", "failed" and "unknown" say no."""
    return _daemon_unit_state() in _DAEMON_OWNED_UNIT_STATES


def passive_for_command(cmd: str) -> bool | None:
    """What main() passes as App(passive=...): False for the daemon, True
    for every pure viewer, None for the three writer-when-alone commands
    (App decides: the process table, or the unit owning the data dir)."""
    if cmd == "watch":
        return False
    if cmd in PASSIVE_VIEWER_COMMANDS:
        return True
    if cmd in WRITER_WHEN_ALONE_COMMANDS:
        return None             # App: process table or the unit's state
    return None


def acquire_watch_lock(data_dir: str) -> int:
    """Single-instance guard: hold an flock for the daemon's lifetime.

    Two watch daemons on one data_dir double-trade and double-book the
    ledger (happened 2026-07-11/12: a stray pre-systemd daemon ran beside
    the service). flock dies with the process, so a crash never leaves a
    stale lock; the pid inside the file is a courtesy note, not the guard.
    """
    import fcntl
    os.makedirs(data_dir, exist_ok=True)
    fd = os.open(os.path.join(data_dir, "watch.lock"),
                 os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        holder = daemon_pid(data_dir)
        raise SystemExit(
            f"another watch daemon already runs on {data_dir}"
            f" (pid {holder if holder else 'unknown'}) — refusing to"
            " double-trade; stop it first (systemctl --user stop memehound)")
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode())
    return fd


def activity_summary(data_dir: str) -> dict[str, int]:
    out = {
        "scans": 0,
        "launches": 0,
        "qualifiers": 0,
        "vetoes": 0,
        "wallet_events": 0,
        "paper_buys": 0,
        "paper_sells": 0,
        "scout_sweeps": 0,
        "new_wallets": 0,
        "new_sensors": 0,
    }
    try:
        with open(os.path.join(data_dir, "watch.log"), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return out
    start = 0
    for i, line in enumerate(lines):
        if "state saved. bye." in line:
            start = i + 1
    for line in lines[start:]:
        out["scans"] += int("📡 scan #" in line)
        out["launches"] += int("🚀 launch:" in line)
        out["qualifiers"] += int("🚀 qualifier:" in line)
        out["vetoes"] += int("💀 veto " in line)
        out["wallet_events"] += int("👁" in line
                                    and (" BUY " in line or " SELL " in line))
        out["paper_buys"] += int("PAPER BUY" in line)
        out["paper_sells"] += int("PAPER SELL" in line)
        out["scout_sweeps"] += int("auto-scout sweep" in line)
        out["new_wallets"] += int("new smart wallet earned tracking" in line)
        out["new_sensors"] += int("sensor wallet added" in line)
    return out


def tail_file_lines(path: str, n: int, block_size: int = 8192) -> list[str]:
    if n <= 0:
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            chunks: list[bytes] = []
            lines = 0
            while pos > 0 and lines <= n:
                step = min(block_size, pos)
                pos -= step
                f.seek(pos)
                chunk = f.read(step)
                chunks.append(chunk)
                lines += chunk.count(b"\n")
    except OSError:
        return []
    data = b"".join(reversed(chunks))
    return [ln.decode("utf-8", "replace").rstrip()
            for ln in data.splitlines()[-n:]]


def audit_status(cfg) -> tuple[str, str | None]:
    acfg = getattr(cfg, "audit", None)
    if acfg is not None and not getattr(acfg, "enabled", True):
        return "audit      - disabled", None
    path = os.path.join(cfg.data_dir, getattr(acfg, "file", "decisions.jsonl")
                        if acfg is not None else "decisions.jsonl")
    try:
        st = os.stat(path)
    except OSError:
        return "audit      ✗ no decisions.jsonl yet", "no audit"
    age = time.time() - st.st_mtime
    stale = age > 3 * float(cfg.scan_interval_s) + 60
    return (f"audit      {'✗' if stale else '✓'} decisions "
            f"({age:.0f}s ago, {st.st_size / 2**20:.1f} MB)",
            "audit stale" if stale else None)


def logdb_status(cfg) -> tuple[str, str | None]:
    acfg = getattr(cfg, "audit", None)
    if acfg is not None and not getattr(acfg, "db_enabled", True):
        return "log db     - disabled", None
    name = (getattr(acfg, "db_file", "memehound.db")
            if acfg is not None else "memehound.db")
    path = os.path.join(cfg.data_dir, name)
    try:
        from . import diagnostics as _diag
        size = db_file_size(path)
        events = _diag._cached_event_count(path)
    except (OSError, sqlite3.Error):
        return "log db     ✗ no memehound.db yet", "no log db"
    return f"log db     ✓ {events:,} events ({size / 2**20:.1f} MB)", None


def event_bus_status(bus) -> tuple[str, str | None]:
    if bus is None:
        return "event bus  - disabled", None
    stats = bus.stats()
    if not stats:
        return "event bus  - no subscribers", None
    issues = []
    parts = []
    for name, row in sorted(stats.items()):
        dropped = int(row.get("dropped") or 0)
        errors = int(row.get("errors") or 0)
        queued = int(row.get("queued") or 0)
        parts.append(f"{name} q{queued} d{dropped} e{errors}")
        if dropped or errors:
            issues.append(name)
    prefix = "✗" if issues else "✓"
    return (f"event bus  {prefix} " + " · ".join(parts),
            "event bus issues" if issues else None)


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _top_page_after_key(page: str | int | None,
                        key: str) -> tuple[str, bool]:
    """Return (page, quit_viewer) after one top-viewer keypress.

    Page 1 is the four-arrow hub: Left history, Right book, Up health and
    Down services.  The reverse arrow returns from each numbered spoke.
    Lists use j/k, PgUp/PgDn and the mouse wheel."""
    current = ui.page_key(page)
    if key in ("q", "Q"):
        return current, True
    numbers = {"1": "trade", "2": "ledger", "3": "book",
               "4": "diag", "5": "pulse"}
    if key in numbers:
        return numbers[key], False
    if key in ("s", "S"):
        return "trade", False               # Home, from anywhere
    if key in ("d", "D"):
        return "growth", False              # the growth board (letter-only)
    if key in ("e", "E"):
        return "wallets", False             # wallet intel (letter-only)
    if current == "trade":
        spokes = {"\x1b[D": "ledger", "\x1b[C": "book",
                  "\x1b[A": "diag", "\x1b[B": "pulse"}
        if key in spokes:
            return spokes[key], False
    reverse = {("ledger", "\x1b[C"), ("book", "\x1b[D"),
               ("diag", "\x1b[B"), ("pulse", "\x1b[A")}
    if (current, key) in reverse:
        return "trade", False
    # Preserve the existing arrow behavior of the two letter-only pages.
    if current in ("growth", "wallets"):
        letter_dest = {"\x1b[D": "ledger", "\x1b[C": "book",
                       "\x1b[A": "trade", "\x1b[B": "ledger"}
        if key in letter_dest:
            return letter_dest[key], False
    return current, False


# The four arrows, and nothing else, are page navigation. They are
# dispatched BEFORE every page-specific handler in both key loops (owner
# ruling 2026-08-05, re-affirmed after the pty trace below), so no page,
# book, command line or scroll offset can ever see them first:
#
#   page 2 with `/` open   ← → ↑ did nothing at all — the search line ate
#                            every key that was not printable
#   page 6 (trades)        ↑ and ↓ scrolled the columns instead of leaving
#   page 3 after enter     the sell prefill opened the search line, same
#                            swallow as `/`
#
# Row movement lives on j/k, PgUp/PgDn and the wheel, never on an arrow.
ARROW_KEYS = ("\x1b[A", "\x1b[B", "\x1b[C", "\x1b[D")


def _is_arrow(key: str) -> bool:
    return key in ARROW_KEYS


def _watch_trade_action_after_key(page: str | int | None, sell_pending: bool,
                                  key: str):
    """Return ((action, fraction, label), pending, handled) for trade controls.

    In page 1, `b` buys the best current radar candidate. `s` arms sell mode;
    the next fraction key sells the selected open position. Keeping sell as a
    two-key action makes accidental exits much harder than a single stray key.
    """
    if ui.page_key(page) != "trade":
        return None, sell_pending, False
    k = str(key or "")
    low = k.lower()
    if sell_pending:
        fractions = {
            "1": (0.25, "25"),
            "2": (0.50, "50"),
            "3": (1.0, "100"),
            "0": (1.0, "100"),
            "a": (1.0, "ALL"),
        }
        if low in fractions:
            fraction, label = fractions[low]
            return ("sell", fraction, label), False, True
        if low in {"s", "q", "\x1b"}:
            return None, False, True
        return None, True, True
    if low == "b":
        return ("buy", None, ""), False, True
    if low == "h":
        return ("hold", None, ""), False, True   # toggle HOLD on selection
    if low == "s":
        return None, True, True
    return None, sell_pending, False


def _top_feed_scroll_after_key(page: str | int | None, scroll: int,
                               key: str) -> tuple[int, bool]:
    """Return (scroll_offset, handled) for tape/feed page scrolling."""
    if ui.page_key(page) != "flow":
        return scroll, False
    if key in ("\x1b[A", "\x1b[B"):
        return scroll, False
    delta = _top_scroll_delta_after_key(key)
    if delta is None:
        return scroll, False
    return _scroll_offset(scroll, delta), True


def _top_tail_line_count(page: str | int | None, *scrolls: int) -> int:
    if ui.page_key(page) != "flow":
        return 40
    depth = max([0] + [int(s or 0) for s in scrolls])
    return min(TOP_INTEL_TAIL_MAX, TOP_INTEL_TAIL_BASE + depth * 40)


def _flow_panel_at_mouse(x: int, y: int, width: int,
                         height: int) -> str | None:
    """Map SGR mouse coordinates to the page-8 flow panel under the cursor."""
    if width <= 0 or height <= 0:
        return None
    if x < 1 or y < 1 or x > width:
        return None
    body_top = 4
    body_bottom = max(body_top, height - 2)
    if y < body_top or y > body_bottom:
        return None
    body_h = max(1, body_bottom - body_top + 1)
    upper_bottom = body_top + (body_h * 3 // 5)
    if y <= upper_bottom:
        return "feed" if x <= (width * 3 // 5) else "trades"
    return "memehound" if x <= (width // 2) else "wallets"


def _normal_flow_scrolls(scrolls) -> tuple[int, int, int, int]:
    vals = list(scrolls or ())
    vals = (vals + [0, 0, 0, 0])[:4]
    return tuple(max(0, int(v or 0)) for v in vals)


def _top_flow_scrolls_after_key(page: str | int | None, scrolls, key: str,
                                width: int,
                                height: int) -> tuple[tuple[int, int, int, int],
                                                      bool]:
    """Scroll offsets after one j/k, PgUp/PgDn or wheel event.

    - history (ledger): one shared offset (trades_scroll) scrolls both the
      winning and losing columns together,
    - growth: rides feed_scroll,
    - wallets: rides wallets_scroll.

    Every other page ignores it, and arrows are page navigation that never
    reach here. Returns (scrolls, handled)."""
    feed_scroll, trades_scroll, memehound_scroll, wallets_scroll = (
        _normal_flow_scrolls(scrolls)
    )
    pk = ui.page_key(page)
    delta = _top_scroll_delta_after_key(key)
    if delta is None or pk not in ("ledger", "growth", "wallets"):
        return (feed_scroll, trades_scroll, memehound_scroll,
                wallets_scroll), False
    if pk == "ledger":
        trades_scroll = _scroll_offset(trades_scroll, delta)
    elif pk == "growth":
        feed_scroll = _scroll_offset(feed_scroll, delta)
    else:                                   # wallets
        wallets_scroll = _scroll_offset(wallets_scroll, delta)
    return (feed_scroll, trades_scroll, memehound_scroll,
            wallets_scroll), True


def _top_scroll_delta_after_key(key: str) -> int | None:
    """List movement; arrows are reserved for global page navigation."""
    wheel = _mouse_wheel_delta(key)
    if wheel == 1:                    # wheel up → toward the top
        return -1
    if wheel == -1:                   # wheel down → further down
        return 1
    if key in ("k", "K"):
        return -1
    if key in ("j", "J"):
        return 1
    if key == "\x1b[5~":            # PgUp
        return -FEED_SCROLL_PAGE
    if key == "\x1b[6~":            # PgDn
        return FEED_SCROLL_PAGE
    return None


def _scroll_offset(scroll: int, delta: int) -> int:
    return max(0, min(FEED_SCROLL_MAX, scroll + delta))


def _mouse_wheel_event(key: str) -> tuple[int, int, int] | None:
    m = MOUSE_SGR_RE.match(key or "")
    if not m:
        return None
    code = int(m.group(1))
    if code == 64:
        delta = 1
    elif code == 65:
        delta = -1
    else:
        return None
    return delta, int(m.group(2)), int(m.group(3))


def _mouse_click_event(key: str) -> tuple[int, int] | None:
    m = MOUSE_SGR_RE.match(key or "")
    if not m:
        return None
    code = int(m.group(1))
    final = m.group(4)
    if final != "M" or code != 0:
        return None
    return int(m.group(2)), int(m.group(3))


def _mouse_wheel_delta(key: str) -> int | None:
    event = _mouse_wheel_event(key)
    return event[0] if event is not None else None


def _trade_panel_top(width: int, height: int, health_rows: int = 0) -> int | None:
    if width <= 0 or height <= 0:
        return None
    body_top = 4 + max(0, int(health_rows or 0))
    body_bottom = max(body_top, height - 2)
    if width >= ui.WIDE_AT:
        radar_rows = max(5, min(12, height - 18))
        return body_top + radar_rows + 4
    body_h = max(1, body_bottom - body_top + 1)
    return body_top + max(1, body_h * 3 // 5) + 1


def _trade_sell_fraction_at_x(x: int) -> tuple[float, str]:
    rel = max(0, x)
    if rel < 8:
        return 0.25, "25"
    if rel < 16:
        return 0.50, "50"
    if rel < 23:
        return 1.0, "100"
    return 1.0, "ALL"


def _trade_control_action_at_x(x: int, width: int):
    start = max(9, int(width or 0) - 45)
    rel = x - start
    if rel < 0:
        return None
    if rel < 12:
        return ("buy", None, "")
    if rel < 16:
        return None
    fraction, label = _trade_sell_fraction_at_x(rel - 16)
    return ("sell", fraction, label)


def _trade_mouse_action_after_key(page: str | int | None, key: str,
                                  width: int, height: int,
                                  position_count: int,
                                  position_scroll: int = 0,
                                  panel_width: int | None = None,
                                  health_rows: int = 0):
    """panel_width = POSITIONS panel width when a side panel (LANES) shrinks
    it; hitboxes are panel-relative while the layout branch uses full width."""
    if ui.page_key(page) != "trade":
        return None, False
    click = _mouse_click_event(key)
    if click is None:
        return None, False
    x, y = click
    panel_w = int(panel_width) if panel_width else width
    if x > panel_w:
        return None, False          # click landed on the side panel
    top = _trade_panel_top(width, height, health_rows)
    if top is None:
        return None, False
    rel_y = y - top
    if rel_y == 1:
        action = _trade_control_action_at_x(x, panel_w)
        if action is not None:
            return action, True
    row_offset = 6 if width < 100 else 5
    row_index = int(position_scroll or 0) + rel_y - row_offset
    if (int(position_scroll or 0) <= row_index
            < max(0, int(position_count or 0))):
        return ("select", row_index, ""), True
    return None, False


def _service_scroll_after_key(scroll: int, key: str, total: int,
                              visible: int) -> tuple[int, bool]:
    delta = _top_scroll_delta_after_key(key)
    if delta is None:
        return scroll, False
    maximum = max(0, int(total) - max(1, int(visible)))
    return max(0, min(maximum, int(scroll) + delta)), True


def _book_control_action_at_x(x: int, width: int, kind: str,
                              held: bool):
    controls = ui.book_action_buttons(kind, held).plain
    start = max(1, int(width or 0) - len(controls) + 1)
    targets = {
        "[BUY]": ("buy", None, ""),
        "[25]": ("sell", 0.25, "25"),
        "[50]": ("sell", 0.50, "50"),
        "[100]": ("sell", 1.0, "100"),
        "[ALL]": ("sell", 1.0, "ALL"),
        "[RELEASE]": ("hold", None, ""),
        "[HOLD]": ("hold", None, ""),
    }
    for label, action in targets.items():
        offset = controls.find(label)
        if offset >= 0 and start + offset <= x < start + offset + len(label):
            return action
    return None


def _book_mouse_action_after_key(page: str | int | None, key: str,
                                 width: int, height: int,
                                 holding_count: int,
                                 book_scroll: int = 0,
                                 holding_kind: str = "position",
                                 held: bool = False):
    """Map page-3 clicks to its one mixed holding list and action row."""
    if ui.page_key(page) != "book":
        return None, False
    click = _mouse_click_event(key)
    if click is None:
        return None, False
    x, y = click
    # The permanent command field is the last line; actions sit above it.
    if y == int(height or 0) - 1:
        action = _book_control_action_at_x(x, width, holding_kind, held)
        return (action, True) if action is not None else (None, False)
    # Header 1-3, summary 4, panel top/blank/header/rule 5-8; data starts 9.
    row_index = int(book_scroll or 0) + y - 9
    if (int(book_scroll or 0) <= row_index
            < max(0, int(holding_count or 0))):
        return ("select", row_index, ""), True
    return None, False


def _normalize_ui_command(command) -> dict | None:
    if not isinstance(command, dict):
        return None
    kind = str(command.get("kind") or command.get("action") or "").lower()
    if kind == "buy":
        return {"kind": "buy"}
    if kind == "hold":
        mint = str(command.get("mint") or "").strip()
        return {"kind": "hold", "mint": mint} if mint else None
    if kind == "buy_mint":
        # operator "put money" from the page-2 search: paper open by mint.
        # force rides along for the soft gates; the hard gates ignore it.
        mint = str(command.get("mint") or "").strip()
        if not mint or len(mint) < 25:
            return None
        out = {"kind": "buy_mint", "mint": mint,
               "force": bool(command.get("force"))}
        if command.get("sol") is not None:
            try:
                sol = float(command.get("sol"))
            except (TypeError, ValueError):
                return None
            if not 0 < sol <= 10:
                return None
            out["sol"] = sol
        return out
    if kind == "card":
        # page-2 coin search: the daemon answers on ui_replies.jsonl
        mint = str(command.get("mint") or "").strip()
        return {"kind": "card", "mint": mint} if mint else None
    if kind != "sell":
        return None
    mint = str(command.get("mint") or "").strip()
    try:
        fraction = float(command.get("fraction"))
    except (TypeError, ValueError):
        return None
    if not mint or not math.isfinite(fraction) or not 0 < fraction <= 1:
        return None
    label = str(command.get("label") or f"{fraction * 100:.0f}")
    return {
        "kind": "sell",
        "mint": mint,
        "fraction": fraction,
        "label": label,
    }


def _ui_command_for_trade_action(action, selected_mint: str | None):
    if not action:
        return None
    kind, value, label = action
    if kind == "buy":
        return {"kind": "buy"}
    if kind == "hold" and selected_mint:
        return {"kind": "hold", "mint": selected_mint}
    if kind == "sell" and selected_mint:
        return {
            "kind": "sell",
            "mint": selected_mint,
            "fraction": float(value),
            "label": str(label),
        }
    return None


def _search_matches(query: str, tokens=None, positions=None,
                    closes=None) -> list[tuple[str, str]]:
    """(mint, symbol) candidates for the page-2 coin search.

    A pasted mint (25+ chars) matches itself; a ticker matches case-
    insensitively across the radar board, the open book and the ledger's
    close rows. More than one hit = the caller shows the choices and
    asks for the mint — a ticker is a costume, only the mint is a name."""
    q = str(query or "").strip()
    if not q:
        return []
    if len(q) >= 25:
        sym = next((str(getattr(t, "symbol", "")) for t in (tokens or [])
                    if getattr(t, "mint", "") == q), "")
        if not sym:
            p = (positions or {}).get(q)
            sym = str(getattr(p, "symbol", "")) if p is not None else ""
        if not sym:
            sym = next((str(r.get("symbol") or "") for r in (closes or [])
                        if r.get("mint") == q), "")
        return [(q, sym or q[:6])]
    ql = q.lower()
    seen: dict[str, str] = {}
    for t in tokens or []:
        if str(getattr(t, "symbol", "")).lower() == ql:
            seen.setdefault(str(getattr(t, "mint", "")),
                            str(getattr(t, "symbol", "")))
    for p in (positions or {}).values():
        if str(getattr(p, "symbol", "")).lower() == ql:
            seen.setdefault(str(getattr(p, "mint", "")),
                            str(getattr(p, "symbol", "")))
    for row in closes or []:
        if (str(row.get("symbol") or "").lower() == ql
                and row.get("mint")):
            seen.setdefault(str(row["mint"]), str(row["symbol"]))
    seen.pop("", None)
    return list(seen.items())


def _parse_search_submit(text: str):
    """Parse the page-2 command line: ('card', query) for a lookup,
    ('buy', {query, sol, force}) for a money order,
    ('sell', {query, fraction, label}) / ('hold', query) for the exits,
    ('error', msg)."""
    words = str(text or "").split()
    if not words:
        return "card", ""
    head = words[0].lower()
    if head in ("buy", "buy!"):
        if len(words) < 2:
            return "error", "buy needs a mint (or a ticker)"
        sol = None
        if len(words) > 2:
            try:
                sol = float(words[2])
            except ValueError:
                return "error", f"size {words[2]} is not a number"
            if not 0 < sol <= 10:
                return "error", f"size {sol} is out of range"
        return "buy", {"query": words[1], "sol": sol,
                       "force": head.endswith("!")}
    if head == "sell":
        if len(words) < 2 or len(words) > 3:
            return "error", "sell <ticker> [25|50|100%]"
        fraction, label = 1.0, "100"
        if len(words) == 3:
            try:
                pct = float(words[2].rstrip("%"))
            except ValueError:
                return "error", f"{words[2]} is not a percent"
            if not 0 < pct <= 100:
                return "error", f"{words[2]} is out of range (1-100)"
            fraction, label = pct / 100.0, f"{pct:.0f}"
        return "sell", {"query": words[1], "fraction": fraction,
                        "label": label}
    if head == "hold":
        if len(words) != 2:
            return "error", "hold <ticker> — flips bot exits off/on"
        return "hold", words[1]
    if len(words) > 1:
        return "error", "one coin at a time — a mint or a ticker"
    return "card", words[0]


def _match_held_position(query: str, positions, bags=None):
    """Resolve a sell target against positions and optional riding bags.

    Returns (mint, symbol, error). The exits work on coins we actually
    hold — a ticker that only lives on the radar or in the ledger is
    refused here, before anything reaches the daemon."""
    matches = [(m, s) for m, s in _search_matches(query, None, positions)
               if m in (positions or {})]
    q = str(query or "").strip()
    ql = q.lower()
    for mint, bag in (bags or {}).items():
        symbol = str((bag or {}).get("symbol") or mint[:6])
        if (len(q) >= 25 and mint == q) or (len(q) < 25
                                             and symbol.lower() == ql):
            if all(existing != mint for existing, _ in matches):
                matches.append((str(mint), symbol))
    if not matches:
        return None, None, (f"not holding {query} — sell works on positions "
                            f"and bags")
    if len(matches) > 1:
        return None, None, (" or ".join(
            f"{sym} {m[:4]}…{m[-4:]}" for m, sym in matches[:4])
            + " — paste the mint")
    mint, sym = matches[0]
    return mint, sym, ""


def _book_cursor_after_key(cursor: int, key: str, total: int,
                           page_step: int = 10):
    """Move the combined book selection without consuming navigation arrows.

    The cursor CLAMPS at both ends instead of wrapping, and the viewport
    follows it at render time (position_window keeps the selected row
    inside the window) — standard list-follow behavior."""
    deltas = {"k": -1, "K": -1, "j": 1, "J": 1,
              "\x1b[5~": -page_step, "\x1b[6~": page_step}  # PgUp / PgDn
    wheel = _mouse_wheel_delta(key)
    if wheel is not None:
        delta = -wheel            # wheel up moves the selection up
    elif key in deltas:
        delta = deltas[key]
    else:
        return None
    if total <= 0:
        return 0
    return max(0, min(total - 1, int(cursor or 0) + delta))


def _ui_commands_path(data_dir: str) -> str:
    return os.path.join(data_dir, UI_COMMANDS_FILE)


def append_ui_command(data_dir: str, command, now: float | None = None) -> bool:
    payload = _normalize_ui_command(command)
    if payload is None:
        return False
    now = time.time() if now is None else now
    row = {
        "t": now,
        "id": f"{int(now * 1_000_000_000)}-{os.getpid()}",
        **payload,
    }
    try:
        os.makedirs(data_dir, exist_ok=True)
        with open(_ui_commands_path(data_dir), "a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def _read_ui_commands_since(path: str, offset: int) -> tuple[int, list[dict]]:
    try:
        size = os.path.getsize(path)
    except OSError:
        return max(0, int(offset or 0)), []
    offset = max(0, int(offset or 0))
    if offset > size:
        offset = 0
    commands = []
    try:
        with open(path, encoding="utf-8") as f:
            f.seek(offset)
            for line in f:
                try:
                    command = _normalize_ui_command(json.loads(line))
                except (TypeError, json.JSONDecodeError):
                    continue
                if command is not None:
                    commands.append(command)
            return f.tell(), commands
    except OSError:
        return offset, commands


def _set_mouse_reporting(out, enabled: bool):
    out.write(MOUSE_ON if enabled else MOUSE_OFF)
    out.flush()


class _ReloadRequested(Exception):
    """Raised inside the top viewer loop to unwind the Live + keyboard
    context managers (restoring alt-screen, cbreak and mouse reporting)
    before the viewer re-execs itself. Viewer-only: raised and caught in
    cmd_top exclusively — the watch daemon never sees it."""


ESC_BYTE_WAIT = 0.05        # per-byte grace while an escape sequence assembles
ESC_HOLD_SECONDS = 0.30     # how long a lone ESC is held before it counts as Esc
ESC_ORPHAN_SECONDS = 1.50   # after a flushed ESC, a '[' or 'O' is still its tail


def _esc_state(data: bytes) -> str:
    """Classify a run of input bytes: 'done' | 'more'.

    'more' means the bytes so far are the PREFIX of an escape sequence and
    the rest has not landed yet. Getting this wrong is what broke the
    arrows in practice (owner 2026-08-05: "if I go left and again press
    right I go to some other page"): a terminal is free to deliver
    ESC, '[' and 'D' in three separate reads, and the old reader gave up
    after one 10 ms poll and handed the caller three keys — ESC, then '[',
    then 'D'. 'D' is the hotkey for page 4, so a LEFT that arrived a beat
    late landed on diag. A fragment must never escape this class as a key.
    """
    if not data.startswith(b"\x1b"):
        return "done"
    if len(data) == 1:
        return "more"
    intro = data[1:2]
    if intro == b"O":                     # application cursor keys: ESC O A
        return "done" if len(data) >= 3 else "more"
    if intro != b"[":
        return "done"                     # ESC + ordinary char = alt-<char>
    if len(data) == 2:
        return "more"
    if data.startswith(b"\x1b[<"):        # SGR mouse: ...M / ...m
        return "done" if data[-1:] in (b"M", b"m") else "more"
    last = data[-1]
    if 0x40 <= last <= 0x7E:              # CSI final byte
        return "done"
    return "more"                         # parameter/intermediate bytes


def _normalize_key(data: bytes) -> str:
    """Decode one assembled key, folding ESC O x cursor keys onto ESC [ x.

    Terminals in application-cursor-key mode send ESC O A for ↑. The whole
    viewer speaks ESC [ A, so the two spellings are unified here rather
    than doubling every comparison downstream."""
    if len(data) == 3 and data.startswith(b"\x1bO") and data[2:3] in b"ABCD":
        data = b"\x1b[" + data[2:3]
    return data.decode("utf-8", "ignore")


class _TopKeyboard:
    """Best-effort nonblocking single-key reader for the read-only viewer."""

    def __init__(self, stream=None):
        self.stream = stream
        self.fd: int | None = None
        self._output = None
        self._old_attrs = None
        self._mouse_enabled = False
        self._partial = b""        # escape sequence still arriving
        self._partial_at = 0.0     # when the first byte of it landed
        self._orphan_esc_at = 0.0  # when a lone ESC was last flushed as Esc

    def __enter__(self):
        import sys
        import termios
        import tty

        self._output = sys.stdout
        self.stream = self.stream or sys.stdin
        if not getattr(self.stream, "isatty", lambda: False)():
            return self
        self.fd = self.stream.fileno()
        self._old_attrs = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)
        return self

    def enable_mouse(self):
        import sys

        out = self._output or sys.stdout
        if getattr(out, "isatty", lambda: False)():
            _set_mouse_reporting(out, True)
            self._mouse_enabled = True

    def __exit__(self, *_exc):
        if self._mouse_enabled:
            import sys
            _set_mouse_reporting(self._output or sys.stdout, False)
        if self.fd is None or self._old_attrs is None:
            return
        import termios

        termios.tcsetattr(self.fd, termios.TCSADRAIN, self._old_attrs)

    def pending(self) -> bool:
        """True when at least one byte of input is waiting (nothing consumed).

        Lets the viewer's tick sleep wake early on a keypress instead of
        holding it until the next scheduled render — worst-case key-to-screen
        latency drops from a full tick to one poll interval.

        A held escape fragment counts as pending once its hold has expired,
        so a lone Esc still lands within a poll interval instead of waiting
        out the tick."""
        if self.fd is None:
            return False
        import select

        ready, _, _ = select.select([self.fd], [], [], 0)
        if ready:
            return True
        return bool(self._partial) and (
            time.monotonic() - self._partial_at >= ESC_HOLD_SECONDS)

    def read_key(self) -> str:
        """One complete key, or "" when nothing complete is available.

        A half-arrived escape sequence is KEPT (never returned in pieces)
        and finished on a later call — see `_esc_state`. A lone ESC is
        held ESC_HOLD_SECONDS before it counts as the Esc key, which is
        the standard way to tell "the user pressed Esc" from "the rest of
        an arrow is still in flight"; a longer fragment that never
        completes is dropped rather than sprayed out as stray letters.

        If a lone ESC is flushed as Esc and the rest of the sequence turns
        up later anyway, the tail is ADOPTED (ESC_ORPHAN_SECONDS) instead
        of being read as fresh keys — worst case the owner gets a stray
        Esc plus the arrow they pressed, never a jump to the page whose
        hotkey happens to be the sequence's last letter.
        """
        if self.fd is None:
            return ""
        import select

        data = self._partial
        self._partial = b""
        if data:
            started = self._partial_at
        else:
            ready, _, _ = select.select([self.fd], [], [], 0)
            if not ready:
                return ""
            data = os.read(self.fd, 1)
            started = time.monotonic()
            if (data in (b"[", b"O")
                    and started - self._orphan_esc_at < ESC_ORPHAN_SECONDS):
                data = b"\x1b" + data      # the tail of the ESC just flushed
            self._orphan_esc_at = 0.0
        while len(data) < 64 and _esc_state(data) == "more":
            ready, _, _ = select.select([self.fd], [], [], ESC_BYTE_WAIT)
            if not ready:
                break
            data += os.read(self.fd, 1)
        if _esc_state(data) == "done":
            return _normalize_key(data)
        if time.monotonic() - started < ESC_HOLD_SECONDS:
            self._partial, self._partial_at = data, started
            return ""
        # the sequence never completed: a lone ESC is a real Esc press
        # (and stays adoptable), anything longer is debris and is thrown
        # away rather than dispatched as stray letters
        if data == b"\x1b":
            self._orphan_esc_at = time.monotonic()
            return "\x1b"
        return ""


def _jsonl_since(path: str, since: float):
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                    ts = float(row.get("t") or 0)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if ts >= since:
                    yield row
    except OSError:
        return


def _recent_audit_rows(cfg, since: float) -> list[dict]:
    acfg = getattr(cfg, "audit", None)
    name = (getattr(acfg, "file", "decisions.jsonl")
            if acfg is not None else "decisions.jsonl")
    paths = []
    for path in (os.path.join(cfg.data_dir, name + ".old"),
                 os.path.join(cfg.data_dir, name)):
        try:
            if path.endswith(".old") and os.path.getmtime(path) < since:
                continue
        except OSError:
            continue
        paths.append(path)
    return [row for path in paths for row in _jsonl_since(path, since)]


def _recent_trade_opens(cfg, since: float) -> list[dict]:
    opens = {}
    ledger = os.path.join(cfg.data_dir, "ledger.jsonl")
    for row in _jsonl_since(ledger, since):
        if row.get("kind") == "open":
            key = (round(float(row.get("t") or 0), 1), row.get("mint"),
                   row.get("reason"))
            opens[key] = {**row, "source": "ledger"}
    for row in _recent_audit_rows(cfg, since):
        if row.get("stage") == "trade" and row.get("action") == "open":
            key = (round(float(row.get("t") or 0), 1), row.get("mint"),
                   row.get("reason"))
            opens.setdefault(key, {**row, "source": "audit"})
    return sorted(opens.values(), key=lambda r: float(r.get("t") or 0))


def trade_watchdog_report(cfg, interval_min: float = 15.0,
                          now: float | None = None) -> dict:
    """Read-only check: did the engine place any buys in the last window?"""
    now = time.time() if now is None else now
    since = now - interval_min * 60
    audit_rows = _recent_audit_rows(cfg, since)
    opens = _recent_trade_opens(cfg, since)
    reasons: Counter[str] = Counter()
    wallet_buys = wallet_sells = greens = launches = 0
    for row in audit_rows:
        stage = row.get("stage") or "?"
        action = row.get("action") or ""
        decision = row.get("decision") or ""
        reason = row.get("reason") or decision or action or "unknown"
        if stage == "wallet" and action == "event":
            wallet_buys += int(row.get("side") == "BUY")
            wallet_sells += int(row.get("side") == "SELL")
        if stage == "radar" and decision == "green":
            greens += 1
        if stage == "launch":
            launches += 1
        if decision in {"skip", "reject", "shadow-only"}:
            reasons[f"{stage}:{reason}"] += 1

    state = {}
    try:
        with open(os.path.join(cfg.data_dir, "trader_state.json"),
                  encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        pass
    open_positions = len(state.get("positions") or {})
    day_spent = float(state.get("day_spent_sol") or 0.0)
    daily_budget = float(
        getattr(cfg.copy, "paper_daily_sol_budget", None)
        if not getattr(cfg, "live_trading", False)
        else getattr(cfg.copy, "daily_sol_budget", 0.0)
    )
    flags = []
    # 0.01 = the trader's minimum entry size: once headroom drops below it
    # nothing can open, and float residue (24.99999…) must still flag
    if daily_budget and day_spent >= daily_budget - 0.01:
        flags.append("daily-budget-exhausted")
    max_open = int(getattr(cfg.copy, "max_open_positions", 0) or 0)
    if max_open and open_positions >= max_open:
        flags.append("max-open-positions")
    live_mode = bool(getattr(cfg, "live_trading", False))
    if any(k.endswith(":daily loss limit hit") for k in reasons):
        flags.append("daily-loss-breaker" if live_mode
                     else "paper-live-risk-daily-loss")
    if any(k.endswith(":breaker") for k in reasons):
        flags.append("entry-breaker-skips")
    if daemon_pid(cfg.data_dir) is None:
        flags.append("daemon-not-running")
    audit_line, audit_problem = audit_status(cfg)
    if audit_problem:
        flags.append(audit_problem.replace(" ", "-"))

    return {
        "now": now,
        "since": since,
        "interval_min": interval_min,
        "opens": opens,
        "open_count": len(opens),
        "audit_rows": len(audit_rows),
        "wallet_buys": wallet_buys,
        "wallet_sells": wallet_sells,
        "greens": greens,
        "launches": launches,
        "skip_reasons": reasons,
        "flags": flags,
        "open_positions": open_positions,
        "day_spent_sol": day_spent,
        "daily_sol_budget": daily_budget,
        "audit_line": audit_line,
    }


def format_trade_watchdog_note(report: dict) -> str:
    start = time.strftime("%H:%M", time.localtime(report["since"]))
    end = time.strftime("%H:%M", time.localtime(report["now"]))
    top = ", ".join(f"{reason} x{n}"
                    for reason, n in report["skip_reasons"].most_common(5))
    blockers = ", ".join(report["flags"]) or "none obvious"
    return (
        f"Trade watchdog {start}-{end}: no new PAPER/LIVE buys in the last "
        f"{report['interval_min']:.0f}m. Open positions "
        f"{report['open_positions']}; day spent "
        f"{report['day_spent_sol']:.3f}/"
        f"{report['daily_sol_budget']:.3f} SOL; audit rows "
        f"{report['audit_rows']}; wallet buys {report['wallet_buys']}; "
        f"green radar rows {report['greens']}; launch rows "
        f"{report['launches']}. Blockers: {blockers}. Top no-entry reasons: "
        f"{top or 'none recorded'}."
    )


WATCHDOG_STATE_FILE = "trade-watchdog-state.json"
DEFAULT_WATCHDOG_DEAD_WINDOWS = 8


def trade_watchdog_alarm(state: dict, report: dict, *, dead_windows: int,
                         now: float | None = None) -> dict | None:
    """2026-09-21 (audit record A): 900 consecutive "no new buys" windows
    only appended a notes file. Pure step: mutates `state`
    (empty_windows, alarmed) and returns ONE discord row when the streak
    reaches `dead_windows` (TRADING DEAD), nothing while it persists, and
    one row when buys resume (TRADING RESUMED). The rows are kind "pulse"
    so the existing pusher renders them."""
    now = time.time() if now is None else now
    empty = int(state.get("empty_windows") or 0)
    alarmed = bool(state.get("alarmed"))
    interval_min = float(report.get("interval_min") or 15.0)
    if int(report.get("open_count") or 0) > 0:
        state["empty_windows"] = 0
        state["alarmed"] = False
        if not alarmed:
            return None
        opens = report.get("opens") or [{}]
        latest = opens[-1] if isinstance(opens[-1], dict) else {}
        state["resumed_at"] = now
        return {"kind": "pulse", "status": "soft", "at": now,
                "failures": ["trading-resumed"],
                "detail": {"trading-resumed":
                           f"buys resumed after {empty} empty "
                           f"{interval_min:.0f}m windows "
                           f"({empty * interval_min / 60:.1f}h): latest "
                           f"{latest.get('symbol') or latest.get('mint') or '?'}"},
                "action": "alert-only", "source": "trade-watchdog"}
    empty += 1
    state["empty_windows"] = empty
    if alarmed or empty < max(1, int(dead_windows)):
        return None
    state["alarmed"] = True
    state["alarmed_at"] = now
    flags = ", ".join(str(f) for f in (report.get("flags") or []))
    return {"kind": "pulse", "status": "soft", "at": now,
            "failures": ["trading-dead"],
            "detail": {"trading-dead":
                       f"no new buys for {empty} windows of "
                       f"{interval_min:.0f}m ({empty * interval_min / 60:.1f}h); "
                       f"open positions {int(report.get('open_positions') or 0)}; "
                       f"green radar rows {int(report.get('greens') or 0)}; "
                       f"blockers: {flags or 'none obvious'} — the loop may "
                       "be alive while the market is unreachable: check "
                       "pulse.log and the http block of discovery-health.json"},
            "action": "alert-only", "source": "trade-watchdog"}


# cold attack D4.1 (round 5): the alarm counter of this process, per state
# file. The loop (`trade-watchdog --loop`) used to re-load the file every
# tick and the save swallowed its errors, so with the data dir unwritable
# (full or read-only disk — the incident class the outage bar exists for)
# the counter never moved past what the disk held: a TRADING DEAD row
# every 15 min, or never. RAM is the counter now; disk seeds it and wins
# only when it carries a NEWER save (another tick's), and a failed save
# is said loudly, once per process, as a pulse-style row.
_WATCHDOG_RAM: dict[str, dict] = {}
_WATCHDOG_UNSAVABLE_TOLD: set[str] = set()


def trade_watchdog_alarm_tick(cfg, report: dict,
                              now: float | None = None) -> dict | None:
    """Merge data/trade-watchdog-state.json (corrupt = empty, never a
    crash) with this process's counter, step the alarm, append the row
    if any, save. dead_windows comes from config
    trade_watchdog.dead_windows with a default."""
    from . import pulsecheck as pulse_mod
    now = time.time() if now is None else float(now)
    data_dir = str(cfg.data_dir)
    try:
        os.makedirs(data_dir, exist_ok=True)   # an unsavable counter would
    except OSError:                            # be a silent alarm again
        pass
    path = os.path.join(data_dir, WATCHDOG_STATE_FILE)
    disk = pulse_mod._load_state(path)
    state = _WATCHDOG_RAM.get(path)
    if state is None or (float(disk.get("updated_at") or 0.0)
                         > float(state.get("updated_at") or 0.0)):
        state = _WATCHDOG_RAM[path] = disk
    block = getattr(cfg, "trade_watchdog", None)
    try:
        dead_windows = int(getattr(block, "dead_windows",
                                   DEFAULT_WATCHDOG_DEAD_WINDOWS)
                           or DEFAULT_WATCHDOG_DEAD_WINDOWS)
    except (TypeError, ValueError):
        dead_windows = DEFAULT_WATCHDOG_DEAD_WINDOWS
    row = trade_watchdog_alarm(state, report, dead_windows=dead_windows,
                               now=now)
    state["updated_at"] = now
    if row is not None:
        pulse_mod._alert(data_dir, row)
    if not pulse_mod._save_state(path, state):
        msg = (f"trade-watchdog: {WATCHDOG_STATE_FILE} unsavable in "
               f"{data_dir}; the alarm counter lives in this process "
               f"only (empty_windows={state.get('empty_windows')}, "
               f"alarmed={bool(state.get('alarmed'))}) — a watchdog "
               "restart forgets the streak")
        print(msg, file=sys.stderr, flush=True)
        if path not in _WATCHDOG_UNSAVABLE_TOLD:
            _WATCHDOG_UNSAVABLE_TOLD.add(path)
            told = {"kind": "pulse", "status": "soft", "at": now,
                    "failures": ["trade-watchdog-state-unsavable"],
                    "detail": {"trade-watchdog-state-unsavable": msg},
                    "action": "alert-only", "source": "trade-watchdog"}
            if not pulse_mod._alert(data_dir, told):
                pulse_mod._spool_alert(data_dir, told)
    return row


def append_changelog_note(note: str, root: str | None = None,
                          now: float | None = None,
                          filename: str = "CHANGELOG.md") -> bool:
    root = root or _repo_root()
    now = time.time() if now is None else now
    day = time.strftime("%F", time.localtime(now))
    path = os.path.join(root, filename)
    bullet = textwrap.fill("- " + note, width=78,
                           subsequent_indent="  ") + "\n"
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        text = "# Changelog\n\n"
    if bullet.strip() in text:
        return False
    header = f"## {day}\n"
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if line == header:
            insert = i + 1
            if insert < len(lines) and not lines[insert].strip():
                insert += 1
            lines.insert(insert, bullet)
            break
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        insert = 2 if len(lines) >= 2 and lines[0].startswith("# ") else 0
        lines[insert:insert] = [header, "\n", bullet]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("".join(lines))
    os.replace(tmp, path)
    return True


# ------------------------------------------------------------ lanes panel

LANE_WINDOW_S = 900           # "why no buys" lookback, matches the watchdog
LANE_TAIL_LINES = 6000        # bounded audit tail — never a full-file read
LANE_BLOCK_CODES = {          # audit reasons -> panel-width display codes
    "sensor-watch-only": "sensor-only",
    "max-open-positions": "max-open",
    "below-proven-quorum": "quorum",
    "regime-parked": "regime",
    "launch-regime-parked": "regime",
    "launch-smart-regime-parked": "regime",
    "reentry-cooldown": "cooldown",
    "chasing-candle": "chasing",
    "entry-slip": "slip",
    "no-proven-smart-buyer": "no-proven",
    "shakeout-dipping": "dipping",
    "size-too-small": "size",
    "daily loss limit hit": "daily-loss",
    "manufactured-tape": "wash-tape",
    "bad-roundtrip": "honeypot",
    "jupiter-divergence": "price-sanity",
    "already-held": "held",
    "no-token-data": "no-data",
}


def lane_skip_counts(cfg, now: float | None = None,
                     tail_lines: int = LANE_TAIL_LINES) -> dict:
    """Per-lane Counter of skip/reject/shadow-only reasons from the last 15m
    of decisions.jsonl (bounded reverse tail; safe to call from the viewer)."""
    acfg = getattr(cfg, "audit", None)
    name = (getattr(acfg, "file", "decisions.jsonl")
            if acfg is not None else "decisions.jsonl")
    path = os.path.join(cfg.data_dir, name)
    now = time.time() if now is None else now
    since = now - LANE_WINDOW_S
    counts: dict[str, Counter] = {}
    for ln in tail_file_lines(path, tail_lines):
        try:
            row = json.loads(ln)
            if float(row.get("t") or 0) < since:
                continue
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if row.get("decision") not in ("skip", "reject", "shadow-only"):
            continue
        stage = row.get("stage")
        action = row.get("action") or ""
        if stage == "copy":
            lane = "copy"
        elif stage == "strategy" and action in ("smart-inflow", "fresh-green",
                                                "whale-fomo", "second-look"):
            lane = action
        elif stage == "launch" and action == "probe":
            lane = "launch"
        elif stage == "launch" and action == "smart-probe":
            lane = "launch-smart"
        else:
            continue
        counts.setdefault(lane, Counter())[str(row.get("reason") or "?")] += 1
    return counts


def lanes_snapshot(cfg, trader, reasons: dict | None = None) -> dict:
    """Live entry-lane states for the page-1 LANES panel.

    Regime states are recomputed from the same shadow marks the lanes gate on
    (fresh-green: own-kind rate vs bar; launch lanes: regime_allows without
    the daemon's private dwell timer — a lane mid-dwell can differ briefly)."""
    from .launch import regime_allows
    reasons = reasons or {}
    c = cfg.copy
    lcfg = cfg.launch
    live = trader.executor is not None
    open_n = len(trader.positions)
    max_open = (trader._max_open() if hasattr(trader, "_max_open")
                else int(getattr(c, "max_open_positions", 6)))
    full = open_n >= max_open
    budget = float(c.daily_sol_budget if live
                   else getattr(c, "paper_daily_sol_budget", c.daily_sol_budget))
    spent = float(trader.day_spent_sol)
    no_budget = budget > 0 and spent >= budget

    def block_for(lane: str) -> str:
        cnt = reasons.get(lane)
        if not cnt:
            return ""
        reason, n = cnt.most_common(1)[0]
        return f"{LANE_BLOCK_CODES.get(reason, reason)} ×{n}"

    def capacity_state(enabled: bool) -> str:
        if not enabled:
            return "off"
        if full:
            return "full"
        if no_budget:
            return "budget"
        return "hunting"

    rows = [{"lane": "copy", "state": capacity_state(bool(c.enabled)),
             "hit": None, "bar": None, "block": block_for("copy")}]
    rows.append({
        "lane": "inflow",
        "state": capacity_state(bool(c.smart_inflow_paper) and not live),
        "hit": trader.shadow.recent_hit_rate(
            kinds=("smart-inflow",), lookback=int(c.regime_lookback)),
        "bar": None,
        "block": block_for("smart-inflow"),
    })
    fg_rate, fg_n = trader.shadow.recent_hit_rate(
        kinds=("fresh-green",), lookback=int(c.regime_lookback))
    fg_min = int(getattr(c, "min_regime_samples", 6))
    fg_gate_ok = fg_n >= fg_min and fg_rate >= float(c.regime_min_hit)
    if live or not c.fresh_green_paper:
        fg_state = "off"
    elif fg_n < fg_min:
        fg_state = "warmup"
    elif not fg_gate_ok:
        fg_state = "parked"
    else:
        fg_state = capacity_state(True)
    rows.append({"lane": "fresh-green", "state": fg_state,
                 "hit": (fg_rate, fg_n), "bar": float(c.regime_min_hit),
                 "block": block_for("fresh-green")})
    for lane, kinds in (("launch", ("launch",)),
                        ("launch-smart", ("launch-smart",))):
        rate, n = trader.shadow.recent_hit_rate(
            kinds=kinds, lookback=int(lcfg.regime_lookback))
        if live or not lcfg.enabled:
            state = "off"
        elif n < int(getattr(lcfg, "min_regime_samples", 10)):
            state = "warmup"
        elif regime_allows(rate, n, lcfg, was_ok=True):
            state = "armed"
        else:
            state = "parked"
        rows.append({"lane": lane, "state": state, "hit": (rate, n),
                     "bar": float(lcfg.regime_min_hit),
                     "block": block_for(lane)})
    return {"rows": rows,
            "book": {"open": open_n, "max": max_open,
                     "spent": round(spent, 2), "budget": round(budget, 2)},
            "signals": recent_signals(cfg, trader)}


_signals_cache: dict = {"t": 0.0, "rows": []}


def recent_signals(cfg, trader, limit: int = 4) -> list[dict]:
    """The loud stuff, newest first, for the page-1 SIGNALS strip:
    🌕 mooner flags · ⚡ pile-in entries · 💎 convergence entries.
    Works in the daemon AND the passive viewer (files + cached rows only).
    5s TTL — page-3 profiling showed per-frame reparses at 5.7% CPU."""
    now_t = time.time()
    if now_t - _signals_cache["t"] < 5.0:
        return _signals_cache["rows"][:limit]
    out = []
    try:
        with open(os.path.join(cfg.data_dir, "mooner-flags.json"),
                  encoding="utf-8") as f:
            for r in (json.load(f).get("recent") or [])[-10:]:
                out.append({"t": float(r.get("t") or 0), "icon": "🌕",
                            "sym": r.get("symbol") or "?",
                            "what": str(r.get("trigger") or "flag")})
    except (OSError, ValueError):
        pass
    try:
        for r in trader.recent_trade_rows(60):
            if r.get("kind") != "open":
                continue
            reason = str(r.get("reason") or "")
            if reason.startswith("conviction:"):
                out.append({"t": float(r.get("t") or 0), "icon": "⚡",
                            "sym": r.get("symbol") or "?",
                            "what": "pile-in"})
            elif reason == "convergence":
                out.append({"t": float(r.get("t") or 0), "icon": "💎",
                            "sym": r.get("symbol") or "?",
                            "what": "gold entry"})
    except Exception:
        pass
    out.sort(key=lambda r: -r["t"])
    _signals_cache["t"], _signals_cache["rows"] = now_t, out
    return out[:limit]


class _LaneReasonCache:
    """10s-cached audit-tail reason counts — one tail read per refresh, not
    one per rendered frame."""

    def __init__(self, ttl_s: float = 10.0):
        self.ttl_s = ttl_s
        self.at = 0.0
        self.counts: dict = {}

    def get(self, cfg, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        if now - self.at >= self.ttl_s:
            try:
                self.counts = lane_skip_counts(cfg, now)
            except Exception:
                self.counts = {}
            self.at = now
        return self.counts


# ------------------------------------------------------------------ rendering

def grade_line(meta: dict) -> str:
    return meta.get("label", "manual")


# ------------------------------------------------------------------ the app

def _gap_sampled(tracker, info: dict, wallets, uncommitted):
    """record AB: (sampled sensor wallets, over-budget leaders) among
    the wallets whose cursor has not committed since the dispatch,
    each wallet -> {drops, by, polls, budget, tier}. The snapshot of
    every watched wallet's counters is taken the first time the
    sweep sees it (the dispatch's first sweep, 2 s later at most)
    and kept in the watch, so the rule reads only what happened
    since. A tracker without the counters classifies nothing."""
    state_fn = getattr(tracker, "fetch_budget_state", None)
    sampled_fn = getattr(tracker, "sampled_since", None)
    if state_fn is None or sampled_fn is None:
        return {}, {}
    base = info.setdefault("budget_base", {})
    for wallet in wallets:
        if wallet not in base:
            base[wallet] = state_fn(wallet)
    over = sampled_fn(tuple(uncommitted), base)
    sampled = {w: d for w, d in over.items() if d.get("tier") == "sensor"}
    leaders = {w: d for w, d in over.items() if w not in sampled}
    return sampled, leaders


class App:
    def __init__(self, cfg, live_flag: bool = False, extra_wallets=(),
                 headless: bool = False, page: str = "trade",
                 persist: bool = True, passive: bool | None = None):
        """``passive`` (cold attack F1b, 2026-09-21): True = a viewer
        beside a running daemon, decided BEFORE anything is built; None =
        decide from the process table (a `run.py watch` is running) or,
        F4.1 (round 5), from the daemon's systemd unit (active, restarting
        or stopping = it owns the data dir); False = this process IS the
        daemon (main passes it for `watch`, whose flock already refused
        any second daemon)."""
        self.cfg = cfg
        self.headless = headless
        self.page = page
        self.passive = (bool(passive) if passive is not None
                        # F4.1 (round 5): the process table OR the daemon's
                        # unit — a unit that is restarting (15 s after a
                        # crash) owns the data dir with no pid in the table
                        else (daemon_pid(cfg.data_dir) is not None
                              or daemon_unit_owns_data_dir()))
        # cold attack F3.1 (round 4): the module-level writers are told
        # BEFORE any component can open a file (the wallet cache connects
        # lazily, the Jupiter meter flushes from the first recorded call)
        self._apply_passive_module_flags()
        # State-integrity failures can fire while Trader is being constructed.
        # The feed must exist before any component receives self.log/self.alert.
        self.loglines: deque[str] = deque(maxlen=30)
        self._tick_errs: dict[str, float] = {}   # exc type -> last logged ts
        S.BIRDEYE_KEY = getattr(cfg, "birdeye_key", "") or ""
        S.JUPITER_KEY = getattr(cfg, "jupiter_key", "") or ""
        S.JUPITER_KEY_2 = getattr(cfg, "jupiter_key_2", "") or ""
        jcfg = getattr(cfg, "jupiter", object())
        free_keys = list(getattr(jcfg, "free_keys", []) or [])[:3]
        free_keys += [""] * (3 - len(free_keys))
        developer_key = str(getattr(jcfg, "developer_key", "") or "")
        S.configure_jupiter({
            DEVELOPER: developer_key,
            FREE_CANDIDATES: str(free_keys[0] or ""),
            FREE_DUST_A: str(free_keys[1] or ""),
            FREE_DUST_B: str(free_keys[2] or ""),
        }, developer_rps=float(getattr(jcfg, "developer_rps", 9.0)),
            free_rps=float(getattr(jcfg, "free_rps", 1.0)),
            max_in_flight=int(getattr(jcfg, "max_in_flight", 16)))
        if not developer_key and S.JUPITER_KEY and S.JUPITER_KEY_2:
            # two portal keys round-robin: raise the api.jup.ag pacer so the
            # pair carries ~1.8 rps total (0.9 per key, under 1 rps each)
            from .http import HOST_RPS
            HOST_RPS["api.jup.ag"] = 1.8
        S.GMGN_KEY = getattr(cfg, "gmgn_key", "") or ""
        gcfg = getattr(cfg, "gmgn", object())
        S.GMGN_CLI = getattr(gcfg, "cli", "gmgn-cli")
        S.GMGN_RATE_PER_S = float(getattr(gcfg, "rate_per_s", 4.0))
        S.GMGN_BURST = float(getattr(gcfg, "burst", 8.0))
        S.GMGN_MIN_CALL_INTERVAL_S = float(
            getattr(gcfg, "min_call_interval_s", 0.35))
        from . import gmgn_budget, gmgn_cache
        gmgn_budget.configure(getattr(gcfg, "day_weight_ceiling", 0),
                              getattr(gcfg, "miner_weight_ceiling", 0),
                              role="bot")
        gmgn_cache.configure(getattr(gcfg, "rug_cache_enabled", False),
                             getattr(gcfg, "rug_cache_ttl_h", 168),
                             # F4.2 (round 5): under cfg.data_dir, and a
                             # viewer never flushes over the daemon's file
                             data_dir=cfg.data_dir, read_only=self.passive)
        gmgn_cache.configure_ag(getattr(gcfg, "ag_drain_bad_frac", 0.0),
                                getattr(gcfg, "ag_drain_min_n", 5))
        pcfg = getattr(cfg, "pricing", object())
        S.JUP_PRICE_TTL_S = max(0.0, float(
            getattr(pcfg, "jupiter_cache_ttl_s", S.JUP_PRICE_TTL_S)))
        S.JUP_PRICE_MISS_TTL_S = max(0.0, float(
            getattr(pcfg, "jupiter_miss_ttl_s", S.JUP_PRICE_MISS_TTL_S)))
        S.SOL_PRICE_TTL_S = max(0.0, float(
            getattr(pcfg, "sol_cache_ttl_s", S.SOL_PRICE_TTL_S)))
        S.SOL_PRICE_FAIL_RETRY_S = max(0.0, float(
            getattr(pcfg, "sol_failure_retry_s", S.SOL_PRICE_FAIL_RETRY_S)))
        self.audit = AuditTrail(cfg)
        if self.passive:
            # F1b: retention goes off the moment the trail exists — before
            # the first row this constructor can write (a state-integrity
            # alert() lands here) — never at make_passive() afterwards. The
            # live DB sits at its caps, so one row written with retention
            # armed archived and deleted daemon rows beside the daemon.
            self.audit.disable_db_retention()
            # F3.1 (round 4): and the viewer's rows go to decisions-passive
            # .jsonl, never the daemon's file (which it also rotated) or DB
            self.audit.make_passive()
        set_default_bus(self.audit.bus)
        alch = getattr(cfg, "alchemy", None)
        self.rpc = Rpc(cfg.rpc_url, fallback_url=(cfg.rpc_url_2 or None),
                       day_call_budget=getattr(cfg, "rpc_day_call_budget", 0),
                       say=self.log,
                       persist_path=os.path.join(cfg.data_dir,
                                                 "rpc-calls-today.json"),
                       extra_fallbacks=[getattr(alch, "failover_url", ""),
                                        getattr(alch, "failover_url_2", "")]
                       if alch else None,
                       # cold attack F-2 (2026-09-21): a viewer reads the
                       # daemon's day count, never writes it back
                       read_only=self.passive)
        self.scanner = Scanner(cfg, self.rpc, audit=self.audit)
        # hot-feed degradation visible in watch.log (08-04 hardening); the
        # launch lane's own HotFeed instance stays silent — one reporter
        # per file, or every stale hot.json costs two lines an hour
        self.scanner.v2hot.log = self.log
        # category 1E: the held-or-wallet lane derives from ACTUAL Trader
        # state, never from a source's say-so (evaluated lazily — the
        # trader is constructed after the scanner)
        self.scanner.held_check = lambda mint: bool(
            mint in getattr(getattr(self, "trader", None), "positions", {})
            or mint in (getattr(getattr(self, "trader", None),
                                "micro_bags", None) or {}))
        self.tracker = Tracker(cfg, self.rpc, audit=self.audit)
        # category 1D (recovery.wallet_cursor_persist): the durable cursor
        # store must exist BEFORE any wallet is tracked — track() is where
        # a stored cursor is restored into the exact gap walker
        _rcfg = getattr(cfg, "recovery", None)
        self.tracker.catchup_max = int(
            getattr(_rcfg, "wallet_catchup_max", 25) or 25)
        # 2026-09-09 (1D rung 2 budget): at most this many catch-up wallets
        # per poll slice — several gaps can queue more than one gap's cap
        self.tracker.catchup_max_per_epoch = int(
            getattr(_rcfg, "wallet_reconnect_catchup_max_per_epoch", 25))
        self.tracker.cursor_max_age_s = float(
            getattr(_rcfg, "wallet_max_gap_age_s", 21600) or 21600)
        if (bool(getattr(_rcfg, "wallet_cursor_persist", False))
                and not self.passive):
            # A4(c): a viewer never owns wallet-cursors.json — its
            # untrack()/restore paths would rewrite the daemon's file
            # from a stale snapshot (cursors and seen windows rolled back)
            from .wallet_cursor_store import WalletCursorStore
            self.tracker.cursor_store = WalletCursorStore(
                os.path.join(cfg.data_dir, "wallet-cursors.json"),
                recent_max=int(getattr(
                    _rcfg, "wallet_seen_persist_n", 64) or 0))   # K5/P4
        self.store = scout_mod.Store(cfg.data_dir)
        # cold attack F-1 (2026-09-21): a viewer never rewrites the
        # daemon's book (tracked/sensors/slow/graded + history) from its
        # own snapshot; item 11: nor the daemon's gmgn-spent.json, which
        # is a whole-file rewrite from a per-process snapshot
        self.store.read_only = self.passive
        self.store.roster.read_only = self.passive     # part 3: same rule
        if self.passive:
            from . import gmgn_meter, revalpool
            gmgn_meter.READ_ONLY_PATH = gmgn_meter.STATE_PATH
            # nor the daemon's rpc-keyring.json / per-key rung meters
            revalpool.READ_ONLY = True
        # B1 (scout.bench_enabled): the bench rides this store's save/add
        # paths for the whole process lifetime — tier evictions land there
        # instead of vanishing, passes recorded anywhere are comebacks.
        # None = flag off = legacy drop-and-forget, byte for byte.
        self.store._bench = bench_mod.for_cfg(cfg)
        self.traderdb = TraderDB(self.store.graded)
        self.scanner.enricher.traderdb = self.traderdb
        self.clusters = Clusters(os.path.join(cfg.data_dir, "clusters.json"))
        self.scanner.enricher.clusters = self.clusters
        from .kolbook import KolBook
        self.kolbook = KolBook(self.audit.db_path, cfg.data_dir)
        if self.passive:
            self._apply_passive_component_flags()
        executor = LiveExecutor.create(cfg, self.rpc, live_flag, self.log)
        self.trader = Trader(cfg, cfg.data_dir, executor,
                             self.resolve_token, self.alert,
                             clusters=self.clusters, audit=self.audit,
                             persist=persist)
        self.trader.mint_info = self.rpc.mint_info
        # part 4a: the gate is armed from the roster's rows at once; the
        # hourly walk of the ledger (copy_grade_loop) refreshes them
        try:
            from . import copygrade as _cg
            self.trader.copy_grades = _cg.grades_from_roster(self.store.roster)
        except Exception as exc:
            self.log(f"⚠ copy grades not seeded from the roster: {exc!r}")
        # 1A breach fix (2026-08-30): the legacy-decimals BACKLOG rides
        # the batched account read (getMultipleAccounts, 100/call — the
        # curve heartbeat's helper) instead of one paced mint_info call
        # per bag; 163 missing decimals = 2 calls, not 163
        self.trader.batch_accounts = self.rpc.get_accounts_b64
        # hang-hunt breadcrumb (2026-08-30): one shared phase recorder —
        # the cycle and the trader both stamp it; timeout rows and the
        # health surface read it
        from .maintenance import MaintenancePhase
        self._maintenance_phase = MaintenancePhase()
        self.trader.maintenance_phase = self._maintenance_phase
        from .moonerflag import MoonerFlag
        self.moonerflag = MoonerFlag(cfg, self.log, self.audit,
                                     shadow=self.trader.shadow)
        self.kolbook.on_call = self.moonerflag.note_handle
        # cross-chain attention (2026-09-05, the PONS lesson): record-only
        # Discord alert when >= N distinct handles name one non-Solana
        # token. Flag absent/false = kolbook.attention stays None = the
        # Solana path byte for byte. A viewer/CLI (persist=False) never
        # arms it — two engines must never ping Discord for one feed. An
        # arming failure is one log line, never a dead daemon.
        if persist and bool(getattr(getattr(cfg, "attention", None),
                                    "crosschain_enabled", False)):
            try:
                self.kolbook.arm_attention(cfg, self.log, self.audit)
            except Exception as e:
                self.kolbook.attention = None
                self.log(f"crosschain attention not armed: {e!r}")
        # x_heat evidence field (record-only, no experiment clock): the
        # book's parse feeds the mention window; a dark feed stamps nothing
        self.kolbook.on_mention = self.trader.xheat.note
        # tiny sells of mints we HOLD must never be dust-filtered
        self.tracker.hold_check = lambda mint: mint in self.trader.positions
        # category 2 worker spine (2J): constructed only when armed — flag
        # absent/false builds NOTHING and scanner.category2 stays None, so
        # the scan path is exactly today's (dark parity)
        # Category 3 part 2b: KOL / insider presence per coin, evidence
        # only — fed by the GMGN KOL buy feed (a hook on the fetch the
        # scout already makes) and our own tracker's events
        from .kolpresence import KolPresence, install_feed_hook
        self.kol_presence = KolPresence(
            is_kol=lambda w: ((self.store.graded.get(w) or {}).get(
                "first_via") == "gmgn-kol"))
        install_feed_hook(self.kol_presence)
        self.category2 = None
        if getattr(getattr(cfg, "category2", None),
                   "enabled", False) is True:
            from .category2 import Category2Runtime
            self.category2 = Category2Runtime(
                cfg, self.scanner,
                positions_fn=lambda: set(self.trader.positions),
                pending_fn=self._category2_pending_mints,
                trader=self.trader,     # second_look + ag stamp index
                kolbook=self.kolbook,   # X mention sightings (read-only)
                log=self.log)
            self.scanner.category2 = self.category2
            self.category2.defer_shadow_context = True
            self.category2.kol_presence = self.kol_presence
        # Category 3 part 6: the two Fomo taps (fomo_taps.marks /
        # fomo_taps.nominations, both default shadow). The mark tap rides
        # the 1 Hz Jupiter cycle, the nomination tap the discovery owner
        # loop; both write the CAT-1 day book the daily line reads.
        from .fomo_taps import FomoTaps
        self.fomo_taps = FomoTaps(cfg, audit=self.audit, log=self.log)
        self.trader.taps_stats = self.fomo_taps.stats
        # priority-fee calibration (fees.priority_estimate): the recommended
        # Helius fee rides every paper fill's ledger row — live fills will
        # inherit a measured fee policy instead of a guess
        fcfg = getattr(cfg, "fees", object())
        if bool(getattr(fcfg, "priority_estimate", False)):
            from .fees import PriorityFees
            self.trader.fees = PriorityFees(
                self.rpc, ttl_s=float(getattr(fcfg, "cache_s", 30)))
        self.launchlane = None          # set in watch() when the lane runs
        self.price_candles = None       # daemon-only; viewers never write
        self._price_observation_roles = {}  # mint -> role -> active call count
        # page-3 growth board: mint -> today's-move tracker, persisted so a
        # restart doesn't reset the board. {mint: {symbol, birth_mcap, birth_t,
        # peak_mcap, last_mcap, last_t, day_base_mcap, day_base_t, chg24,
        # age_min, approx}}  approx = we did NOT catch its on-launchpad birth
        self._load_growth()
        self._lane_reasons = _LaneReasonCache()
        self.ranked: list[Token] = []
        self.prices: dict[str, float] = {}
        self._price_observed_at: dict[str, float] = {}
        # Fresh Jupiter pool-liquidity metadata travels with the one-second
        # position marks. It is evidence/telemetry only: exact route quotes,
        # not a blanket liquidity floor, remain the trading authority.
        self.jupiter_liquidity: dict[str, tuple[float, float]] = {}
        self.sol: float = 0.0
        self.position_cursor: int = 0
        self.position_scroll: int = 0
        self._ui_command_offset: int = 0
        self.ws: WsFeed | None = None
        self.poolfeed: WsFeed | None = None     # tick-level exit subscriptions
        self.poolgov = None                     # PoolFeedGovernor when budgeted
        # category 1D: durable gap ledger + reconcilers, built in watch()
        self.gapstore = None
        self.tapereconciler = None
        self.pumpreconciler = None
        self._gap_events: deque = deque(maxlen=200)
        self._gap_snapshots: dict[str, list[str]] = {}
        self._wallet_gap_watch: dict[str, dict] = {}
        # P5 (2026-09-10): gap-recovery nominations go through a DURABLE
        # spill (data/discovery-spill.jsonl), never a RAM deque — built
        # in watch() beside the reconcilers; None until then
        self._recovered_spill = None
        # 1E task 5: last strategy-evaluated observation generation per
        # mint (pruned against the scanner registry; fairness-gated)
        self._evaluated_obs_gen: dict[str, int] = {}
        self.pair_to_mint: dict[str, str] = {}
        self.poolq: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._pool_last: dict[str, float] = {}
        self._jupiter_quote_at: dict[str, float] = {}
        self._jupiter_quote_attempt_at: dict[str, float] = {}
        self._jupiter_quote_in_flight: set[str] = set()
        self._jupiter_tick_in_flight: set[str] = set()
        self._jupiter_dust_at: dict[str, float] = {}
        self._jupiter_status_at = 0.0
        self._jupiter_tasks: set[asyncio.Task] = set()
        self._jupiter_hot_task: asyncio.Task | None = None
        self._jupiter_hot_cursor = 0
        self._jupiter_background_tasks: dict[str, asyncio.Task] = {}
        self._bag_subs: dict[str, str] = {}      # bag fast tier: pair -> mint
        self._bag_pair_try: dict[str, float] = {}   # mint -> last lookup ts
        self._alerted: set[str] = set()
        self._inflow_alerted: set[str] = set()
        # per-coin ledger of OUR streamed wallets' flows (display only —
        # trading state lives in trader._hold_flow, which never sees the
        # slow lane). Every on_event lands here: roster, watch tier,
        # sensors, slow, gmgn-collector. mint -> wallet -> [bought, net]
        # (+ "_t" recency stamp); bounded like trader._hold_flow.
        self._coin_wallets: dict[str, dict] = {}
        self.sensor_wallets: set[str] = set()
        self.gmgn_watch_wallets: set[str] = set()
        # part 3: the roster audits through the app's trail from here on
        self.store.roster.audit = self.audit
        for w in cfg.tracked_wallets or []:
            self.tracker.track(w, "config", priority=0)
            self.store.roster.move(w, "leader", "config-tracked",
                                   source="config", by="app")
        for w in extra_wallets:
            self.tracker.track(w, "cli", priority=0)
            self.store.roster.move(w, "leader", "cli-tracked",
                                   source="cli", by="app")
        for w, meta in self.store.wallets.items():
            self.tracker.track(w, grade_line(meta), priority=0)
        for w, meta in self.store.sensors.items():
            if w not in self.store.wallets:
                self.sensor_wallets.add(w)
                self.tracker.track(w, grade_line(meta), priority=50)
        # slow roster: copy-triggering (own lane), so it outranks sensors on
        # the feed (priority 10 streams through the byte governor's >=50 shed)
        self.slow_wallets: set[str] = set()
        for w, meta in self.store.slow.items():
            if w not in self.store.wallets:
                self.slow_wallets.add(w)
                self.tracker.track(w, meta.get("label", "slow"), priority=10)
        self.trader.slow_leaders = self.slow_wallets   # shared set, app syncs

        # WATCH-TIER: we GRADED ~4,000 wallets but only streamed ~100 — blind
        # to the smart money in the other 3,900 (they caught runners like
        # Jimothy while invisible to us). Stream the best profitable graded
        # wallets too (watch-only, priority 80 — below every copy tier, first
        # to shed if the byte governor tightens) so their live buys register
        # as smart-money on coins. The WSS budget is ~0.05% used, so this is
        # nearly free. They don't trigger solo copies; they feed the signal.
        self.watch_wallets: set[str] = set()
        self.refresh_watch_tier()
        self._roster_housekeeping()

        def _leader_row(w: str):
            # live view over the in-process store: rosters first (freshest
            # revalidation), then the graded book. Feeds both the hands
            # lookup (leader-keep) and concentration sizing (tier + hands).
            return (self.store.wallets.get(w) or self.store.slow.get(w)
                    or self.store.graded.get(w))

        def _hands(w: str) -> str:
            row = _leader_row(w)
            return scout_mod.hands_for(row) if row else ""
        self.trader.hands_lookup = _hands
        self.trader._leader_row = _leader_row
        # C5 (scout.cohort_tagging): the deploy marker is written ONCE on
        # the first armed startup (deploy timestamp + incumbent roster
        # snapshot); seatings start recording provenance; every copy
        # open/close row gets its leader's source cohort stamped — the
        # overhaul's pre-registered verdict instrument (plan success
        # metric, checkpoint deploy+14d, verdict deploy+28d).
        if cohort.enabled(cfg):
            if not self.passive:
                # cold attack F4.3 (round 5): the marker is the cohort
                # study's verdict clock — a deploy timestamp and an
                # incumbents snapshot; only the daemon may write it, never
                # a viewer's roster view
                cohort.ensure_marker(cfg, self.store)
            self.store._stamp_seats = True
            self.trader.cohort_lookup = (
                lambda w: cohort.cohort_for(cfg, w, self.store))
        self.tracker.listeners.append(self.on_event)

    def _merge_price(self, mint: str, value: float, observed_at: float) -> bool:
        try:
            value = float(value)
            observed_at = float(observed_at)
        except (TypeError, ValueError):
            return False
        if (not math.isfinite(value) or value <= 0
                or not math.isfinite(observed_at) or observed_at <= 0):
            return False
        observed = self.__dict__.setdefault("_price_observed_at", {})
        try:
            previous = float(observed.get(mint, 0.0))
        except (TypeError, ValueError):
            previous = 0.0
        if not math.isfinite(previous) or previous < 0:
            previous = 0.0
        if observed_at <= previous:
            return False
        self.prices[mint] = value
        observed[mint] = observed_at
        return True

    def _prune_prices(self, now: float | None = None) -> int:
        """Drop inactive marks after one day without changing price authority."""
        now = time.time() if now is None else float(now)
        observed = self.__dict__.setdefault("_price_observed_at", {})
        trader = getattr(self, "trader", None)
        protected = set(getattr(trader, "positions", {}) or {})
        protected.update(getattr(trader, "micro_bags", {}) or {})
        scanner = getattr(self, "scanner", None)
        protected.update(getattr(scanner, "tokens", {}) or {})
        protected.update(
            str(getattr(token, "mint", "") or "")
            for token in (getattr(self, "ranked", []) or []))
        protected.discard("")
        removed = 0
        for mint in set(self.prices) | set(observed):
            if mint in protected:
                continue
            try:
                observed_at = float(observed.get(mint, 0.0) or 0.0)
            except (TypeError, ValueError):
                observed_at = 0.0
            if (not math.isfinite(observed_at)
                    or observed_at < now - 24 * 3600):
                self.prices.pop(mint, None)
                observed.pop(mint, None)
                removed += 1
        return removed

    def refresh_watch_tier(self) -> dict[str, set[str]]:
        """Recompute watch seats and atomically publish collector membership."""
        from .watchmembership import (
            MAX_GMGN_WATCH_WALLETS,
            reconcile_watch_membership,
            write_wallet_export,
        )

        cfg = self.cfg
        protected = (set(self.store.wallets) | self.sensor_wallets
                     | self.slow_wallets | set(cfg.tracked_wallets or []))
        excluded = set(protected)
        bench = getattr(self.store, "_bench", None)
        if bench is not None:
            excluded |= set(bench.wallets)

        configured = int(getattr(cfg.tracker, "watch_tier_max", 0) or 0)
        n_watch = min(max(0, configured), MAX_GMGN_WATCH_WALLETS)
        active_days = float(getattr(
            cfg.tracker, "watch_tier_active_days", 0) or 0)
        near_only = bool(getattr(
            cfg.scout, "watch_near_miss_only", False))
        wt_path = os.path.join(cfg.data_dir, "watch-tier.json")
        incumbents = list(self.watch_wallets)
        if not incumbents and (active_days > 0 or near_only):
            try:
                with open(wt_path, encoding="utf-8") as fh:
                    incumbents = [str(w) for w in json.load(fh)["watch"]]
            except Exception:
                incumbents = []
        active_map = None
        if active_days > 0:
            cache = walletcache.for_cfg(cfg)
            active_map = cache.newest_ts_map() if cache else {}

        chosen = scout_mod.select_watch_tier(
            self.store.graded, excluded, n_watch,
            active_map=active_map, active_days=active_days,
            trial_days=float(getattr(
                cfg.tracker, "watch_tier_trial_days", 7) or 7),
            max_churn=int(getattr(
                cfg.tracker, "watch_tier_max_churn", 0) or 0),
            incumbents=incumbents,
            near_only=near_only,
            evict_margin=float(getattr(
                cfg.scout, "watch_evict_margin", 0.25) or 0.25),
        )
        selected = {wallet: grade_line(meta) for wallet, meta in chosen}
        result = reconcile_watch_membership(
            self.tracker,
            current=self.watch_wallets,
            selected=selected,
            protected=protected,
            watch_on_helius=bool(getattr(
                cfg.tracker, "watch_on_helius", True)),
        )
        # part 3: a watch seat is a roster tier (app-owned rows); a
        # wallet the Store seats keeps its Store tier
        ro = getattr(getattr(self, "store", None), "roster", None)
        if ro is not None:
            graded = getattr(self.store, "graded", {}) or {}
            for w in result.get("added") or ():
                if ro.tier(w) not in ("leader", "sensor", "slow"):
                    ro.move(w, "watch", "watch-tier-select",
                            source=(graded.get(w) or {}).get("first_via"),
                            by="app")
            for w in result.get("removed") or ():
                ro.release(w, "watch", "watch-tier-evict")
            ro.save()

        # cold attack F-1 (2026-09-21): both exports are the daemon's —
        # the v2 bridge reads watch-tier.json as the truth of what v1
        # streams and the GMGN collector tails gmgn-watch-wallets.txt. A
        # passive command computes its tier in RAM (above) and publishes
        # nothing; its own snapshot replaced the live seats. (getattr:
        # test stand-ins build App without __init__.)
        if getattr(self, "passive", False):
            return result
        try:
            tmp = wt_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"ts": time.time(),
                           "watch": sorted(self.watch_wallets)}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, wt_path)
            export_path = getattr(
                cfg.tracker, "gmgn_watch_export", "") or os.path.join(
                    cfg.data_dir, "gmgn-watch-wallets.txt")
            if self.watch_wallets:
                write_wallet_export(export_path, sorted(self.watch_wallets))
        except Exception as exc:
            self.log(f"⚠ watch-tier export failed: {exc}")

        if configured > MAX_GMGN_WATCH_WALLETS:
            self.log(f"⚠ watch-tier cap {configured} clamped to "
                     f"{MAX_GMGN_WATCH_WALLETS} for GMGN collector safety")
        if result["added"] or result["removed"]:
            self.log(f"👁 watch-tier refreshed: {len(self.watch_wallets)} "
                     f"seats (+{len(result['added'])}/-{len(result['removed'])})")
        return result

    def _roster_housekeeping(self) -> None:
        """Category 3 part 3: after every membership change — copy the
        cursor boundary of each live wallet onto its row, check the
        tracker's live membership for wallets with no live roster row
        (leaks, audited once a day each), and write the roster. A
        passive command holds the roster read-only, so this is RAM
        only there."""
        ro = getattr(getattr(self, "store", None), "roster", None)
        tr = getattr(self, "tracker", None)
        if ro is None or tr is None:
            return
        try:
            ro.refresh_cursors(getattr(tr, "cursor_store", None))
            leaks = ro.check_leaks(list(getattr(tr, "wallets", {}) or ()))
            ro.save()
        except Exception as exc:
            self.log(f"⚠ roster housekeeping failed: {exc!r}")
            return
        if leaks:
            self.log(f"⚠ roster leak: {len(leaks)} tracked wallet(s) with "
                     f"no live roster row: "
                     + ", ".join(w[:6] + "…" for w in leaks[:5]))

    def log(self, msg: str):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        self.loglines.append(line)
        if self.headless:
            console.print(line)

    def alert(self, msg: str):
        """Log + append to alerts.jsonl + push to webhook for the loud stuff."""
        self.log(msg)
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            apath = os.path.join(self.cfg.data_dir, "alerts.jsonl")
            if (os.path.exists(apath)
                    and os.path.getsize(apath) > 5 * 2**20):
                os.replace(apath, apath + ".old")
            with open(apath, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(time.time(), 1),
                                    "msg": msg}) + "\n")
        except OSError:
            pass
        try:
            self.audit.write("alert", "message", decision="alert",
                             reason=msg[:80], message=msg)
        except Exception:
            pass
        url = self.cfg.alerts.webhook_url
        if url and msg.startswith(ALERT_PREFIXES):
            try:
                asyncio.get_running_loop().create_task(
                    HTTP.post_json(url, {"content": msg}, tries=1))
            except RuntimeError:
                pass

    def _apply_passive_module_flags(self) -> None:
        """cold attack F3.1 (2026-09-21, round 4): the ONE passive flag,
        handed to every module-level writer of a daemon-owned file. The
        Jupiter meter is pointed under cfg.data_dir in BOTH modes (F3.1(d):
        it ignored data_dir and merged a sandbox's deltas into the real
        meter); the rest only flip when passive."""
        from . import (gmgn_cache, gradegovernor, jupiter_meter, supplybook,
                       walletcache)
        jupiter_meter.configure(self.cfg.data_dir, read_only=self.passive)
        if self.passive:
            walletcache.READ_ONLY = True       # ro URI, no prune, no writes
            supplybook.READ_ONLY = True        # mint-supply.json
            gradegovernor.READ_ONLY = True     # grading-spent.json (RAM book)
            gmgn_cache.READ_ONLY = True        # gmgn-rug-cache.json (F4.2)

    def _apply_passive_component_flags(self) -> None:
        """F3.1: the instance-level writers (built by __init__)."""
        self.scanner.read_only = True      # first_seen.json, discovery-fairness.json
        self.kolbook.read_only = True      # kol-book-x.json, wave queue, x-first
        self.audit.make_passive()          # decisions-passive.jsonl, no DB

    def make_passive(self):
        """CLI one-shot beside a running daemon: read everything, write
        nothing, trade nothing — two engines must never share one book."""
        self.passive = True
        self._apply_passive_module_flags()
        self._apply_passive_component_flags()
        self.trader.persist = False
        # cold attack F-1/F-2 + item 11 (2026-09-21): the explicit path
        # mirrors the constructor — book read-only, budget file read-only,
        # GMGN meter never flushed
        self.store.read_only = True
        self.store.roster.read_only = True
        self.rpc.read_only = True
        from . import gmgn_meter, revalpool
        gmgn_meter.READ_ONLY_PATH = gmgn_meter.STATE_PATH
        revalpool.READ_ONLY = True
        # A4(c): the daemon owns wallet-cursors.json; a passive untrack
        # (scout demotion) must never flush this process's stale snapshot
        # over it. The store is dropped, not muted: nothing left to write.
        self.tracker.cursor_store = None
        for k in ("enabled", "fresh_green_paper", "smart_inflow_paper",
                  "whale_fomo_paper", "slow_copy_paper"):
            self.cfg.copy.as_dict()[k] = False
        # ghost writes ghost_state.json + ghost-ledger.jsonl on its own —
        # a passive one-shot racing the daemon's ghost saves violates the
        # same two-engines-one-book rule the flags above protect
        self.trader.ghost.enabled = False
        # the daemon is the sole DB-retention enforcer: a viewer sweeping
        # caps too burned 14%+ CPU and raced the daemon (page-3 profile).
        # Under the event bus the trail's own _db is None and the SQLite
        # writer lives behind the bus — the trail switches off every
        # writer it has (audit 2026-09-21 finding 4)
        disable = getattr(self.audit, "disable_db_retention", None)
        if callable(disable):
            disable()
        else:
            db = getattr(self.audit, "_db", None)
            if db is not None:
                db.enforce_retention = False
        self.moonerflag.force_disabled = True   # viewer never pings/refires
        self.kolbook.attention = None           # viewer never pings cross-chain
        self.log("👓 daemon owns the book — running read-only")


    async def resolve_token(self, mint: str) -> Token | None:
        # Freshness is seen_at AGE, not the accident of a honeypot stamp
        # (era-2 repair, pricing-truth-verification.md A.1/fix 3).
        # roundtrip_pct is set once at entry vetting and never cleared, so
        # the old short-circuit made deep_check permanently unreachable for
        # every mint we ever bought — second-look's price test, the
        # sell-into-strength check and the copy-time re-resolves all read a
        # price frozen at the entry print. A stale token now refreshes;
        # roundtrip_pct stays what it is — a honeypot verdict, not a cache
        # stamp (deep_check merges onto the same Token, so vetting fields
        # survive the refresh).
        tok = self.scanner.tokens.get(mint)
        if (tok is not None and tok.price_usd
                and time.time() - (tok.seen_at or 0.0) < 120):
            return tok
        try:
            return await self.scanner.deep_check(mint) or tok
        except Exception:
            # refresh failed: the stale token (clearly aged by seen_at)
            # still beats nothing — callers already gate on price_usd
            return tok

    def _on_pool_activity(self, pair: str, _sig: str):
        """A swap just happened in a pool we hold — schedule a fast re-price
        (throttled per mint so a busy pool doesn't melt the price API).

        "Hold" means a position OR a fast-tier bag: a bag is held size with a
        live trail on it, and it earns the same seconds-old price."""
        mint = self.pair_to_mint.get(pair)
        if not mint or (mint not in self.trader.positions
                        and mint not in getattr(self.trader,
                                                "micro_bags", {})):
            return
        now = time.monotonic()
        if now - self._pool_last.get(mint, 0.0) < 2.5:
            return
        self._pool_last[mint] = now
        try:
            self.poolq.put_nowait(mint)
        except asyncio.QueueFull:
            pass

    def _bag_pair(self, mint: str, b: dict) -> str:
        """The pool address a bag can be subscribed on ('' = not known yet).

        Bags kept before 2026-08-05 carry no stamp, so the scanner's book is
        asked once and the answer is written onto the bag — most bag mints
        have long left the radar, and `_resolve_bag_pairs` fetches those."""
        pair = str(b.get("pair_address") or "")
        if pair:
            return pair
        tok = self.scanner.tokens.get(mint)
        pair = str(getattr(tok, "pair_address", "") or "") if tok else ""
        if pair:
            b["pair_address"] = pair
        return pair

    def bag_fast_tier(self) -> list[tuple[str, str]]:
        """The bags that earn the position-grade feed, richest first.

        VALUE-WEIGHTED ATTENTION, and it is re-decided on every scan: the
        line is `exits.bag_fast_feed_min_usd`, the size is today's size
        (freshest print × quantity), so a dust bag that 10x's is PROMOTED
        onto the fast feed within one scan — which is the only case that
        ever mattered. Route-dead bags are excluded on purpose: they have no
        pool worth a subscription and they belong on the honest no-route
        clock, not on a price feed.

        Returns [(pair, mint)] capped at `exits.bag_fast_feed_max_subs`."""
        e = self.cfg.exits
        try:
            min_usd = float(getattr(e, "bag_fast_feed_min_usd", 0) or 0)
            cap = int(getattr(e, "bag_fast_feed_max_subs", 24) or 0)
        except (TypeError, ValueError):
            return []
        if min_usd <= 0 or cap <= 0:
            return []                 # knob off: bags keep the legacy sweep
        ranked: list[tuple[float, str, str]] = []
        for mint, b in (getattr(self.trader, "micro_bags", None) or {}).items():
            if b.get("route") == "dead":
                continue
            pair = self._bag_pair(mint, b)
            if not pair:
                continue
            px = float(self.prices.get(mint) or b.get("last_px") or 0.0)
            usd = px * float(b.get("qty") or 0.0)
            if usd >= min_usd:
                ranked.append((usd, pair, mint))
        ranked.sort(reverse=True)
        return [(pair, mint) for _, pair, mint in ranked[:cap]]

    def _refresh_held_after_pool_gap(self, gap) -> int:
        """Held-pool current-state recovery (category 1D task 6): after a
        pool feed gap, every SUBSCRIBED held mint — open positions and
        already-subscribed fast bags, never the 340-strong paper bag
        inventory — is queued for an immediate fresh Jupiter mark and exit
        judgment through the ordinary position tick lane
        (urgent_position priority; bags take the amount-aware router
        quote). History is never invented: no intragap peak, trail
        crossing or transaction count exists anywhere — the audit records
        the gap span with path_complete=False and the exit ladder judges
        the CURRENT mark once."""
        held: list[str] = []
        for mint in self.pair_to_mint.values():
            if mint in self.trader.positions and mint not in held:
                held.append(mint)
        bags = getattr(self.trader, "micro_bags", None) or {}
        for mint in self._bag_subs.values():
            if mint in bags and mint not in held:
                held.append(mint)
        refreshed = 0
        for mint in held:
            self._pool_last.pop(mint, None)   # bypass the tick throttle
            try:
                self.poolq.put_nowait(mint)
            except asyncio.QueueFull:
                break
            refreshed += 1
            self.audit.write(
                "ingest", "pool-gap", mint=mint,
                decision="refresh", reason="current-state-only",
                evidence={"pool_gap_started_at": gap.started_at,
                          "pool_gap_ended_at": gap.reconnected_at,
                          "path_complete": False},
            )
        return refreshed

    def _sweep_wallet_gap_watch(self, wallet_max_age: float) -> None:
        """Resolve wallet gaps under watch. RECOVERED demands FOUR proofs:
        every behind wallet's exact cursor walker has swept past the
        boundary, none of the gap's wallets still owes a deferred
        transaction fetch to the bounded retry lane — a polled wallet with
        in-gap signatures parked in retry is not recovered evidence yet —
        (2026-09-09) no wallet's cursor replay is mid-flight: a poll
        that loaded a partial signature page (old cursor not yet found)
        or still holds unfetched in-gap rows stamps the wallet polled but
        proves nothing — and (audit 2026-09-21 finding 1D) every watched
        wallet's cursor has actually COMMITTED since the drop: an empty
        head page, or the head-rewalk reset that clears a draining
        backlog, completes a poll and leaves nothing pending while the
        cursor still sits below the gap. Residual 1D (2026-09-22): the
        watch covers every wallet behind the drop, including one whose
        outage-time poll stamped it polled without moving the cursor.
        The timeout marks the honest partial either way."""
        for gap_id, info in list(self._wallet_gap_watch.items()):
            gap = self.gapstore.get(gap_id)
            if gap is None or gap.terminal:
                self._wallet_gap_watch.pop(gap_id, None)
                continue
            since = info["since_mono"]
            # re-attack V (2026-09-22, E8): a commit is replay evidence
            # only when it landed at-or-after the reconnect DISPATCH — a
            # poll that committed during the outage walked what was on
            # chain then; rows that landed after it and before the
            # reconnect were delivered by nobody, and the first sweep
            # wrote RECOVERED with them unemitted. Membership (who owes
            # the gap) stays keyed on the drop.
            dispatched = info.get("dispatch_mono", since)
            behind_now = self.tracker.wallets_behind(since, dispatched)
            still = len(behind_now)
            # residual 1D (2026-09-22): the proofs below ask about every
            # wallet still behind the drop, not only the ones the
            # dispatch saw — wallets_behind() now names a wallet whose
            # cursor has not committed since the drop whatever its poll
            # stamp says, so the pending row is honest about all of them
            # review 2026-09-22 (1D): a wallet tracked before the drop
            # whose first poll BASELINED during the outage is not behind
            # (nothing to catch up) and was never named by the dispatch,
            # so nobody asked baseline_only about it and the sweep wrote
            # RECOVERED — while the same baseline after the reconnect
            # was partial. Ask about every such wallet too.
            baselined_fn = getattr(self.tracker, "baselined_since", None)
            baselined = (baselined_fn(since) if baselined_fn is not None
                         else [])
            wallets = tuple(sorted(set(info.get("wallets") or ())
                                   | set(behind_now) | set(baselined)))
            uncommitted_fn = getattr(self.tracker, "cursor_uncommitted",
                                     None)
            uncommitted = (uncommitted_fn(wallets, since, dispatched)
                           if uncommitted_fn is not None else [])
            # record X (2026-09-23): the retry and replay proofs ask
            # only about wallets whose cursor has NOT committed a head
            # read since the dispatch. A wallet that has committed such
            # a head proved the span; whatever its walk still holds
            # (rows under a newer head, a fetch owed above it) belongs
            # to a later span, not to this gap — under continuous
            # inflow a busy wallet is never idle, and waiting for that
            # held every gap to the catch-up timeout.
            # record AB (2026-09-24): a SAMPLED wallet — policy drops
            # (burst guard, sensor caps) since the dispatch beyond the
            # fetch budget the poll had, max_tx_per_poll x polls since
            # the dispatch, at least one poll — is by definition never
            # caught up. A sensor-tier one leaves the four proofs and is
            # named in the gap's evidence; the gap ends RECOVERED with
            # ``sampled`` listed, never PARTIAL for it alone (live: one
            # such wallet held eight gaps to the timeout). A copy-lane
            # LEADER over the same budget is money missed: it is never
            # excluded and blocks under its own reason, over-budget-leader.
            sampled, leaders = _gap_sampled(self.tracker, info, wallets,
                                            uncommitted)
            if sampled:
                uncommitted = [w for w in uncommitted if w not in sampled]
                behind_now = [w for w in behind_now if w not in sampled]
                still = len(behind_now)
            probe = (tuple(w for w in wallets if w in set(uncommitted))
                     if uncommitted_fn is not None else wallets)
            retrying = self.tracker.gap_retry_pending(probe)
            pending = self.tracker.replay_pending(probe)
            if still == 0 and retrying == 0 and not pending:
                baseline_only = getattr(
                    self.tracker, "baseline_only", None)
                unreplayed = (baseline_only(wallets, since)
                              if baseline_only is not None else [])
                if unreplayed:
                    # K6 (2026-09-10): a never-polled wallet's first poll
                    # is a BASELINE — "latest" committed, the span before
                    # it never fetched. Polled, yes; replayed, no. The
                    # gap is honestly partial, never recovered.
                    self.gapstore.mark_partial(
                        gap_id, reason="baseline-no-cursor",
                        rows=max(0, info["behind"] - len(unreplayed)))
                    audit = getattr(self, "audit", None)
                    if audit is not None:
                        audit.write(
                            "ingest", "gap-watch", decision="partial",
                            reason="baseline-no-cursor",
                            evidence={"gap": gap_id,
                                      "wallets": sorted(unreplayed),
                                      "wallets_behind": info["behind"]})
                    self._wallet_gap_watch.pop(gap_id, None)
                    continue
                if not uncommitted:
                    evidence = {"wallets": info["behind"],
                                "sweep": "cursor-walker",
                                "replay": "complete",
                                "cursor": "committed"}
                    if sampled:
                        # the ledger keeps scalar anchors: the count and
                        # a short line per wallet; the audit row below
                        # carries the per-reason detail
                        evidence["sampled_count"] = len(sampled)
                        evidence["sampled"] = ", ".join(
                            f"{w[:8]} drops={d['drops']}/budget={d['budget']}"
                            for w, d in sorted(sampled.items()))
                    self.gapstore.mark_recovered(
                        gap_id, rows=max(0, info["behind"] - len(sampled)),
                        evidence=evidence)
                    if sampled:
                        audit = getattr(self, "audit", None)
                        if audit is not None:
                            audit.write(
                                "ingest", "gap-watch", decision="recovered",
                                reason="sampled",
                                evidence={"gap": gap_id,
                                          "wallets_behind": info["behind"],
                                          "sampled": sampled})
                    self._wallet_gap_watch.pop(gap_id, None)
                    continue
            if (wallet_max_age
                    and time.time() - gap.started_at > wallet_max_age):
                # record AB: a leader over its fetch budget is the named
                # reason when it is among what still blocks
                blocked_by_leader = any(w in set(uncommitted) for w in leaders)
                self.gapstore.mark_partial(
                    gap_id, reason=("over-budget-leader" if blocked_by_leader
                                    else "catchup-timeout"),
                    rows=max(0, info["behind"] - still))
                if blocked_by_leader:
                    audit = getattr(self, "audit", None)
                    if audit is not None:
                        audit.write(
                            "ingest", "gap-watch", decision="partial",
                            reason="over-budget-leader",
                            evidence={"gap": gap_id,
                                      "wallets_behind": info["behind"],
                                      "over_budget_leader": leaders,
                                      "cursor_uncommitted":
                                          sorted(uncommitted)})
                self._wallet_gap_watch.pop(gap_id, None)
            elif pending or uncommitted:
                # partial page / unfetched backlog / cursor not yet past
                # the gap: recovery stays pending. One bounded row per
                # gap (5 min; this sweep runs every 2 s) says exactly
                # what is still owed.
                now_mono = time.monotonic()
                last = info.get("pending_audit_mono")
                if last is None or now_mono - last >= 300:
                    info["pending_audit_mono"] = now_mono
                    audit = getattr(self, "audit", None)
                    if audit is not None:
                        evidence = {"gap": gap_id, "pending": pending,
                                    "wallets_behind": still,
                                    "retry_pending": retrying,
                                    "cursor_uncommitted":
                                        sorted(uncommitted)}
                        if sampled:
                            evidence["sampled"] = sampled
                        if leaders:
                            evidence["over_budget_leader"] = leaders
                        audit.write(
                            "ingest", "gap-watch", decision="pending",
                            reason="replay-incomplete", evidence=evidence)


    def _tape_critical_mints(self) -> list[str]:
        """Snapshot of the mints whose MISSED tape actually matters
        (category 1D task 4): open positions, subscribed fast bags, top
        radar candidates and young active launches — never the complete
        tape inventory. Capped by recovery.tape_max_mints; taken at gap
        detection so recovery answers the outage, not a later roster."""
        rcfg = getattr(self.cfg, "recovery", None)
        cap = int(getattr(rcfg, "tape_max_mints", 12) or 12)
        out: list[str] = list(self.trader.positions)
        out += list(self._bag_subs.values())
        out += list(self.scanner.tape_wants)
        lane = getattr(self, "launchlane", None)
        if lane is not None:
            now = time.time()
            for mint, launch in list(lane.launches.items()):
                if (now - launch.t0 <= 900 and not launch.complete
                        and launch.trades_seen > 0):
                    out.append(mint)
        return list(dict.fromkeys(m for m in out if m))[:max(1, cap)]

    async def _pool_tick(self, mint: str) -> bool:
        """One pool-activity trigger: fetch a fresh price and run the exit
        rule on it, for a position OR a fast-tier bag.

        The bag half is why this exists as its own method: the trail must be
        judged on the price this tick just fetched, in this same pass. Marking
        now and judging on the next sweep is exactly the behaviour that let a
        40%-off-peak trail watch an hour-old print.

        Returns True if a fresh price was found and applied."""
        held = mint in self.trader.positions
        bags = getattr(self.trader, "micro_bags", None) or {}
        if not held and mint not in bags:
            return False
        price_rows = await S.jup_prices(
            [mint], lane=DEVELOPER, priority="urgent_position")
        receipt_at = time.time()
        px = price_rows.get(mint)
        if not held:
            sol_price = self.sol or await S.sol_price()
            if not px:
                # the batch price API does not index most bag coins — but the
                # pool just told us this one TRADED, so ask the router that
                # does know (throttled per mint: quotes are per-mint where
                # prices are batched)
                px = await self.trader.bag_route_price(
                    mint, sol_price,
                    float(getattr(self.cfg.exits, "bag_fast_route_min_s", 60)
                          or 0))
                receipt_at = time.time()
            if px:
                self._merge_price(mint, px, receipt_at)
            await self.trader.bag_tick(
                mint, px or 0.0, sol_price)
            return bool(px)
        if not px:
            return False
        self._merge_price(mint, px, receipt_at)
        await self.trader.tick(mint, px, self.scanner.tokens.get(mint),
                               await S.sol_price())
        return True

    async def _resolve_bag_pairs(self, limit: int = 20) -> int:
        """Find pool addresses for fast-tier-eligible bags that have none.

        Bags kept before 2026-08-05 carry no pair stamp and their coins left
        the radar long ago, so the address comes from ONE batched DexScreener
        call (20 mints per request, the same lookup the scanner uses).
        Rationed hard because most of these coins are dying: only bags that
        would clear the value line are asked, never route-dead ones, and a
        mint is re-asked at most hourly — a coin with no indexed pair at all
        (measured: over half of them) must not be re-queried every scan.

        Returns the number of pairs newly stamped."""
        e = self.cfg.exits
        try:
            min_usd = float(getattr(e, "bag_fast_feed_min_usd", 0) or 0)
        except (TypeError, ValueError):
            return 0
        if min_usd <= 0:
            return 0
        now = time.time()
        due = []
        for mint, b in (getattr(self.trader, "micro_bags", None) or {}).items():
            if b.get("route") == "dead" or self._bag_pair(mint, b):
                continue
            if now - self._bag_pair_try.get(mint, 0.0) < 3600:
                continue
            px = float(self.prices.get(mint) or b.get("last_px") or 0.0)
            usd = px * float(b.get("qty") or 0.0)
            if usd >= min_usd:
                due.append((usd, mint))
        if not due:
            return 0
        due.sort(reverse=True)
        mints = [m for _, m in due[:limit]]
        try:
            found = await S.dex_token_pairs(mints)
        except Exception:
            return 0                  # a lookup must never break the scan
        completed_at = time.time()
        for mint in mints:
            self._bag_pair_try[mint] = completed_at
        stamped = 0
        for mint in mints:
            pair = str((found.get(mint) or {}).get("pair_address") or "")
            b = (getattr(self.trader, "micro_bags", None) or {}).get(mint)
            if pair and b is not None:
                b["pair_address"] = pair
                stamped += 1
        if stamped:
            self.log(f"🎒 bag pools resolved: {stamped}/{len(mints)} "
                     f"(the rest have no indexed pair)")
        return stamped

    def _position_pool_pairs(self) -> dict[str, str]:
        """The position tier: pair -> mint for the biggest open positions.

        The feed has POOL_POSITION_SUBS slots and the book is routinely
        wider than that, so somebody must choose. It used to be the feed,
        sorting by (default priority, pair ADDRESS) — the 12 tick-priced
        positions were effectively the alphabetically-first ones. They are
        now the twelve biggest, which is the same rule the bag tier uses:
        the fast price goes where the money is."""
        ranked = []
        for mint, p in self.trader.positions.items():
            if not p.pair_address:
                continue
            px = float(self.prices.get(mint) or getattr(p, "peak_price", 0)
                       or p.entry_price or 0.0)
            ranked.append((px * float(p.qty or 0.0), p.pair_address, mint))
        ranked.sort(reverse=True)
        return {pair: mint for _, pair, mint in ranked[:POOL_POSITION_SUBS]}

    def _sync_pool_subs(self):
        """Keep the pool feed subscribed to the held positions AND the bags
        big enough to deserve a position-grade price.

        TIERS, NOT A FREE-FOR-ALL. Positions hold `POOL_POSITION_SUBS` slots
        that bags can never touch; the bag tier is slots ADDED on top, so the
        arrival of 259 bags cannot cost one position its ticks. Bags are also
        priority 50 against the positions' 0, which is the same ordering one
        layer down inside the feed, and they are the first thing dropped when
        the byte governor sheds."""
        if self.poolfeed is None:
            return
        pos_pairs = self._position_pool_pairs()
        shedding = bool(getattr(self.poolgov, "shedding", False))
        bag_pairs = {} if shedding else {
            pair: mint for pair, mint in self.bag_fast_tier()
            if pair not in pos_pairs}
        want = dict(pos_pairs)
        want.update(bag_pairs)
        # every held mint stays in the map (a pair we no longer subscribe
        # still resolves if a stray notification lands)
        self.pair_to_mint = want
        priority = {pair: (0 if pair in pos_pairs else 50) for pair in want}
        # the feed's window is the position tier plus whatever the bag tier
        # actually got — never a shared pot the two tiers compete over
        self.poolfeed.max_subs = POOL_POSITION_SUBS + len(bag_pairs)
        if bag_pairs != self._bag_subs:
            joined = set(bag_pairs) - set(self._bag_subs)
            left = set(self._bag_subs) - set(bag_pairs)
            self._bag_subs = dict(bag_pairs)
            if joined or left:
                self.log(f"🎒 bag fast feed: {len(bag_pairs)} subscribed "
                         f"(+{len(joined)}/-{len(left)}, "
                         f"≥${float(getattr(self.cfg.exits, 'bag_fast_feed_min_usd', 0) or 0):.2f})")
        if self.poolgov is not None:
            # over budget the governor sheds paper pairs; REAL (live
            # executor) positions are critical and never lose their ticks —
            # paper exits fall back to the scan-loop re-price cadence.
            # Bags are NEVER critical: their tier is dropped above the
            # moment the governor sheds, one rung before any position.
            critical = (set(pos_pairs) if self.trader.executor is not None
                        else set())
            self.poolgov.sync(want, critical, priority=priority)
            return
        for pair in want:
            self.poolfeed.want(pair, priority=priority[pair])
        for pair in list(self.poolfeed.wanted):
            if pair not in want:
                self.poolfeed.unwant(pair)

    def selected_position_mint(self) -> str | None:
        mints = self.ordered_position_mints()
        if not mints:
            self.position_cursor = 0
            return None
        self.position_cursor %= len(mints)
        return mints[self.position_cursor]

    def move_position_cursor(self, delta: int):
        mints = self.ordered_position_mints()
        if not mints:
            self.position_cursor = 0
            self.position_scroll = 0
            return
        self.position_cursor = (self.position_cursor + delta) % len(mints)

    def select_position_index(self, index: int):
        mints = self.ordered_position_mints()
        if not mints:
            self.position_cursor = 0
            self.position_scroll = 0
            return
        self.position_cursor = max(0, min(len(mints) - 1, int(index)))

    def clamp_position_scroll(self, max_rows: int | None = None):
        mints = self.ordered_position_mints()
        if not mints:
            self.position_cursor = 0
            self.position_scroll = 0
            return
        self.position_cursor %= len(mints)
        max_rows = max(1, int(max_rows or len(mints)))
        self.position_scroll = max(
            0, min(int(self.position_scroll or 0), max(0, len(mints) - max_rows)))
        if self.position_cursor < self.position_scroll:
            self.position_scroll = self.position_cursor
        elif self.position_cursor >= self.position_scroll + max_rows:
            self.position_scroll = self.position_cursor - max_rows + 1

    def ordered_position_mints(self) -> list[str]:
        return [pos.mint for pos in ui.ordered_positions_by_pnl(
            self.trader.positions, self.prices)]

    async def manual_buy_top(self) -> bool:
        """Paper-safe dashboard action: buy the best current radar candidate."""
        if self.trader.executor is not None:
            self.log("manual BUY disabled in LIVE mode")
            return False
        tok = next((t for t in self.ranked
                    if t.price_usd and t.mint not in self.trader.positions),
                   None)
        if tok is None:
            self.log("manual BUY: no buyable radar token")
            return False
        sol_price = self.sol or await S.sol_price()
        sol = min(float(self.cfg.copy.base_sol),
                  float(self.cfg.copy.max_sol_per_trade))
        await self.trader.open(tok, sol, "manual-ui", "", sol_price)
        self._sync_pool_subs()
        return tok.mint in self.trader.positions

    async def manual_sell_selected(self, fraction: float, label: str) -> bool:
        """Paper-safe dashboard action: sell a fraction of the selected row."""
        return await self.manual_sell_mint(
            self.selected_position_mint(), fraction, label)

    async def manual_sell_mint(self, mint: str | None, fraction: float,
                               label: str) -> bool:
        """Paper-safe dashboard action: sell a fraction of a specific mint.

        Every outcome — the fill or the refusal reason — goes back to the
        viewer on ui_replies.jsonl so the owner SEES it on page 2 instead
        of hunting watch.log."""
        def reply(ok: bool, msg: str) -> bool:
            self.log(("🖐 " if ok else "⛔ ") + f"manual SELL {label}: {msg}")
            self._ui_reply({"kind": "sell_reply", "mint": mint or "",
                            "ok": ok, "msg": msg})
            return ok
        if self.trader.executor is not None:
            return reply(False, "live mode — manual sell stays paper-only")
        bags = getattr(self.trader, "micro_bags", {}) or {}
        if mint and mint in bags:
            bag = bags[mint]
            sym = str(bag.get("symbol") or mint[:6])
            sol_price = self.sol or await S.sol_price()
            price = await self.trader.bag_route_price(
                mint, sol_price, min_interval_s=0.0)
            if not price:
                return reply(False, f"no fresh sell route for bag {sym} — "
                                    f"nothing sold")
            ok = await self.trader.close_micro_bag_fraction(
                mint, price, f"manual-bag-{label}", fraction,
                sol_price=sol_price)
            self._sync_pool_subs()
            if ok:
                return reply(True, f"sold {fraction:.0%} of bag {sym} @ "
                                   f"{ui.fmt_price(price)}")
            return reply(False, f"the book refused the bag sell on {sym} "
                                f"(watch.log has the line)")
        if not mint or mint not in self.trader.positions:
            return reply(False, "no open position or bag — sell works on "
                                "the held book")
        pos = self.trader.positions[mint]
        sym = str(getattr(pos, "symbol", "") or mint[:6])
        price = self.prices.get(mint)
        if not price:
            try:
                price = (await S.jup_prices(
                    [mint], lane=DEVELOPER,
                    priority="actual_trade")).get(mint)
            except Exception:
                price = None
        sol_price = self.sol or await S.sol_price()
        ok = await self.trader.close(
            mint, price, f"manual-{label}", sol_price, fraction, force=False)
        self._sync_pool_subs()
        if ok:
            at = ui.fmt_price(price) if price else "the last print"
            return reply(True, f"sold {fraction:.0%} of {sym} @ {at}")
        return reply(False, f"the book refused the sell on {sym} "
                            f"(watch.log has the line)")

    def _ui_reply(self, payload: dict) -> None:
        """Answer the viewer on the reply file — the passive viewer only
        ever reads it, the daemon only ever appends. Never raises."""
        try:
            os.makedirs(self.cfg.data_dir, exist_ok=True)
            path = os.path.join(self.cfg.data_dir, UI_REPLIES_FILE)
            if os.path.exists(path) and os.path.getsize(path) > 2 * 2**20:
                os.replace(path, path + ".old")
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(time.time(), 3),
                                    **payload}) + "\n")
        except (OSError, TypeError, ValueError):
            pass

    async def manual_buy_mint(self, mint: str, sol: float | None = None,
                              force: bool = False) -> bool:
        """Operator "put money" from the page-2 search: paper open with
        reason `manual`, era-2 jup pricing through the normal open() path.

        Safety still judges. HARD gates refuse even the force form:
        honeypot, roundtrip, unverified authorities, the post-rug re-buy
        ban and the v2 rug-lineage block. SOFT gates (safety score, red
        verdict, creator rug record) refuse with the reason on the reply
        file and step aside only for `buy!`. Every refusal reason goes
        back to the viewer verbatim."""
        def reply(ok: bool, msg: str) -> bool:
            self.log(("🖐 " if ok else "⛔ ") + f"manual buy "
                     f"{mint[:6]}…: {msg}")
            self._ui_reply({"kind": "buy_reply", "mint": mint,
                            "ok": ok, "msg": msg})
            return ok
        if self.trader.executor is not None:
            return reply(False, "live mode — manual buy stays paper-only")
        if mint in self.trader.positions:
            return reply(False, "already open — the sell keys work on it")
        tok = await self.resolve_token(mint)
        if tok is None or not tok.price_usd:
            return reply(False, "no live price — not buyable right now")
        hard = list(self.trader.hard_rug_reasons(tok))
        if not (tok.mint_renounced is True and tok.freeze_renounced is True):
            hard.append("authorities-unverified")
        ban_left = self.trader.rug_ban_left_s(mint)
        if ban_left > 0:
            hard.append(f"rug-ban {ban_left / 60:.0f}m left")
        lineage = self.trader.v2gate.reason(mint)
        if lineage:
            hard.append(f"lineage: {lineage}")
        if hard:
            self.audit.write("trade", "manual-buy", mint=mint,
                             decision="reject", reason="hard-gate",
                             evidence={"hard": hard, "force": force})
            return reply(False, "refused, no override: " + ", ".join(hard))
        soft = []
        c = self.cfg.copy
        if tok.verdict == "🔴":
            soft.append("verdict red")
        bar = float(c.require_safety)
        if float(tok.safety or 0.0) < bar:
            soft.append(f"safety {float(tok.safety or 0.0):.0f} "
                        f"under {bar:.0f}")
        soft += self.trader.soft_rug_reasons(tok)
        if soft and not force:
            self.audit.write("trade", "manual-buy", mint=mint,
                             decision="reject", reason="soft-gate",
                             evidence={"soft": soft})
            return reply(False, "refused: " + ", ".join(soft)
                         + " — buy! overrides")
        if self.trader._slot_full("manual"):
            return reply(False, f"seats full "
                                f"({len(self.trader.positions)} open) — "
                                f"sell something first")
        if sol is None:
            sol = float(getattr(c, "manual_buy_sol", 0.1) or 0.1)
        sol = min(float(sol), float(c.max_sol_per_trade))
        sol_price = self.sol or await S.sol_price()
        ok = await self.trader.open(tok, sol, "manual", "", sol_price)
        if ok:
            self._sync_pool_subs()
            self.audit.write("trade", "manual-buy", mint=mint,
                             decision="open", reason="operator",
                             evidence={"sol": sol, "forced": bool(soft),
                                       "soft": soft})
            note = (" — forced past " + ", ".join(soft)) if soft else ""
            return reply(True, f"bought {tok.symbol} for "
                               f"{sol:.2f} SOL{note}")
        return reply(False, "the book refused — budget, seats or price "
                            "sanity (watch.log has the line)")

    async def publish_coin_card(self, mint: str) -> bool:
        """Answer the viewer's coin search with one json card on the
        reply file: live numbers, our full ledger history with the mint,
        the composite stamps. Unknown fields stay absent — the card
        renders them as dots, never as guesses."""
        try:
            tok = await self.resolve_token(mint)
        except Exception:
            tok = None
        pos = self.trader.positions.get(mint)
        card: dict = {
            "kind": "card", "mint": mint,
            "symbol": (getattr(tok, "symbol", "") or "")
            or (getattr(pos, "symbol", "") or "") or mint[:6],
            "held": pos is not None,
            "bag": mint in (self.trader.micro_bags or {}),
        }
        if tok is not None:
            card["price"] = tok.price_usd or None
            card["mcap"] = tok.market_cap_usd or tok.fdv or None
            card["liq"] = tok.liquidity_usd or None
        if pos is not None:
            card["pos"] = {"sol": float(getattr(pos, "sol_in", 0.0) or 0.0),
                           "entry": float(pos.entry_price or 0.0),
                           "reason": str(pos.reason or "")}
        opens = closes = 0
        net = 0.0
        try:
            for row in self.trader._ledger_trade_rows():
                if row.get("mint") != mint:
                    continue
                if row.get("kind") == "open":
                    opens += 1
                elif row.get("kind") == "close":
                    closes += 1
                    try:
                        net += float(row.get("pnl_usd") or 0.0)
                    except (TypeError, ValueError):
                        pass
        except Exception:
            pass
        card.update(opens=opens, closes=closes,
                    pnl=(net if closes else None))
        stamps: dict = {}
        try:
            stamps = self.trader.coin_stamps(tok) if tok is not None else {}
        except Exception:
            stamps = {}
        dev: dict = {}
        try:
            dev = self.trader.devintel.state(mint)
        except Exception:
            dev = {}
        mooner = stamps.get("mooner")
        card["stamps"] = {
            "score": (mooner.get("full")
                      if isinstance(mooner, dict) else None),
            "taint": stamps.get("launch_taint"),
            "pros": stamps.get("pro_buyers_30m"),
            "whale_flow": stamps.get("whale_flow"),
            "dev": dev or None,
        }
        self._ui_reply(card)
        return True

    def _prime_ui_command_offset(self):
        try:
            self._ui_command_offset = os.path.getsize(
                _ui_commands_path(self.cfg.data_dir))
        except OSError:
            self._ui_command_offset = 0

    def poll_ui_commands(self) -> list[dict]:
        self._ui_command_offset, commands = _read_ui_commands_since(
            _ui_commands_path(self.cfg.data_dir), self._ui_command_offset)
        return commands

    async def handle_ui_command(self, command) -> bool:
        command = _normalize_ui_command(command)
        if command is None:
            return False
        if command["kind"] == "buy":
            return await self.manual_buy_top()
        if command["kind"] == "buy_mint":
            return await self.manual_buy_mint(
                command["mint"], command.get("sol"),
                bool(command.get("force")))
        if command["kind"] == "card":
            return await self.publish_coin_card(command["mint"])
        if command["kind"] == "hold":
            return self.toggle_hold(command["mint"])
        if command["kind"] == "sell":
            return await self.manual_sell_mint(
                command["mint"], command["fraction"], command["label"])
        return False

    def toggle_hold(self, mint: str | None) -> bool:
        """Flip the operator-HOLD flag on an open position: judgment exits
        stand down (only rug reflexes / reaper / manual sells may close)."""
        pos = self.trader.positions.get(mint or "")
        if pos is None:
            self.log(f"✋ hold: no open position for {str(mint)[:8]}")
            self._ui_reply({"kind": "hold_reply", "mint": mint or "",
                            "ok": False,
                            "msg": "no open position — hold works on "
                                   "the open book"})
            return False
        pos.hold = not getattr(pos, "hold", False)
        state = "ON — bot exits stand down" if pos.hold else "off — normal exits resume"
        self.alert(f"✋ HOLD {state}: {pos.symbol}")
        self._ui_reply({"kind": "hold_reply", "mint": pos.mint, "ok": True,
                        "msg": f"HOLD {state}: {pos.symbol}"})
        self.audit.write("trade", "hold-toggle", mint=pos.mint,
                         symbol=pos.symbol,
                         decision="hold" if pos.hold else "release",
                         reason="operator")
        self.trader.save()
        return True

    def _publish_radar(self):
        if not self.trader.persist:
            return
        top_series = None
        if self.ranked:
            lead = self.ranked[0]
            series = price_values(self.scanner.price_hist.get(lead.mint, []))
            if len(series) >= 2:
                top_series = [lead.symbol, series]
        ws_mb = sum(f.bytes_in for f in
                    (self.ws, getattr(self, "poolfeed", None),
                     getattr(self, "programfeed", None),
                     getattr(self, "tapefeed", None)) if f) / 1e6
        # stamp the roster-vs-watch wallet split on every published token
        # (and on held mints, so the POSITIONS column reads in-process too)
        stamp = list(self.ranked or [])
        stamp += [t for m in self.trader.positions
                  if (t := self.scanner.tokens.get(m)) is not None]
        for t in stamp:
            from .field_provenance import write_fields
            roster, watch = self.coin_wallet_split(t)
            write_fields(t, {'in_roster': roster, 'in_watch': watch},
                         source='social', received_at=time.time())
        dump_radar(os.path.join(self.cfg.data_dir, RADAR_FILE),
                   self.ranked, self.scanner.scans,
                   self.scanner.last_scan_s, top_series,
                   ws_mb=round(ws_mb, 1))
        # publish the growth board so the passive `top` viewer can render
        # page 3 without an engine (same pattern as radar.json)
        self._update_growth()
        try:
            rows = self.growth_board()
            path = os.path.join(self.cfg.data_dir, LAUNCHES_LIVE_FILE)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"t": time.time(), "rows": rows}, f)
            os.replace(tmp, path)
        except OSError:
            pass

    def _load_growth(self):
        """Restore the growth tracker so a restart doesn't reset the board."""
        self._growth = {}
        try:
            with open(os.path.join(self.cfg.data_dir, GROWTH_TRACK_FILE),
                      encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                self._growth = {m: e for m, e in raw.items()
                                if isinstance(e, dict)}
        except (OSError, ValueError):
            self._growth = {}

    def _save_growth(self):
        path = os.path.join(self.cfg.data_dir, GROWTH_TRACK_FILE)
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._growth, f)
            os.replace(tmp, path)
        except OSError:
            pass

    def _note_coin_wallet(self, ev) -> None:
        """Fold a tracked wallet's event into the per-coin display ledger.

        BUYS add, SELLS subtract — a wallet that fully exits stops counting
        as "in" the coin. Amount-less buys still register (1 wei of proof
        beats losing the sighting). Display bookkeeping only.
        """
        if not ev.mint or not ev.wallet:
            return
        # lazy init: some tests drive scan/publish on a partially-built App
        book = self.__dict__.setdefault("_coin_wallets", {})
        d = book.setdefault(ev.mint, {})
        bought, net = d.get(ev.wallet, (0.0, 0.0))
        amt = float(ev.token_amount or 0.0)
        if (ev.side or "").upper() == "BUY":
            bought += amt or 1e-9
            net += amt or 1e-9
        else:
            net -= amt
        d[ev.wallet] = (bought, net)
        d["_t"] = time.time()
        if len(book) > 2000:                    # same bound as _hold_flow
            stale = sorted(book, key=lambda m: book[m].get("_t", 0))[:500]
            for m in stale:
                book.pop(m, None)

    def coin_wallet_split(self, tok) -> tuple[int, int]:
        """(roster_n, watch_n): how many of OUR wallets are in this coin.

        Union of the tape-proven smart set (tok.smart_buyers — proven graded
        wallets seen on the coin's tape, plus convergence quorums) and the
        streamed-event ledger (every wallet we subscribe to: roster + watch
        tier + sensors + slow + gmgn-collector; net > 0 = still in).
        roster = the copy roster (tracked.json); watch = everything else.
        """
        ours = {w for w in (getattr(tok, "smart_buyers", None) or ())
                if isinstance(w, str)}
        d = (getattr(self, "_coin_wallets", None)
             or {}).get(getattr(tok, "mint", None)) or {}
        ours |= {w for w, rec in d.items()
                 if w != "_t" and isinstance(rec, (tuple, list))
                 and rec[1] > 0}
        roster = getattr(getattr(self, "store", None), "wallets", {}) or {}
        r_n = sum(1 for w in ours if w in roster)
        return r_n, len(ours) - r_n

    def _update_growth(self):
        """Fold the current radar mcaps into the per-mint tracker: session
        high-water, a trailing-24h day baseline, and the source's chg_h24."""
        now = time.time()
        if getattr(self, "_growth", None) is None:
            self._growth = {}
        launches = getattr(getattr(self, "launchlane", None), "launches", {}) \
            or {}
        for t in (self.ranked or []):
            mint = getattr(t, "mint", None)
            mc = float(getattr(t, "market_cap_usd", 0) or 0)
            if not mint or mc <= 0:
                continue
            chg24 = getattr(t, "chg_h24", None)
            liq = float(getattr(t, "liquidity_usd", 0) or 0)
            # REAL coin age (graduation-aware) from the token, not session time
            age_min = None
            try:
                age_min = t.trade_age_min if t.trade_age_min is not None \
                    else t.age_min
            except Exception:
                age_min = None
            # tier-split smart money on the coin: 🧠 copyable roster wallets
            # vs 👁 watch-only wallets — same split as the radar column,
            # streamed buys included (coin_wallet_split, 2026-08-04)
            copy_n, watch_n = self.coin_wallet_split(t)
            e = self._growth.get(mint)
            if e is None:
                self._growth[mint] = {
                    "symbol": getattr(t, "symbol", "") or mint[:4],
                    "birth_mcap": mc, "birth_t": now,
                    "peak_mcap": mc, "last_mcap": mc, "last_t": now,
                    "day_base_mcap": mc, "day_base_t": now,
                    "smart_copy": copy_n, "smart_watch": watch_n,
                    "chg24": chg24, "age_min": age_min, "liq": liq,
                    # age_real True = age_min is the coin's real age (from the
                    # token); False = fell back to session first-seen (mark ~)
                    "age_real": age_min is not None,
                    # approx birth unless we caught it on the launchpad now
                    "approx": mint not in launches}
            else:
                e["last_mcap"] = mc
                e["last_t"] = now
                e["peak_mcap"] = max(e.get("peak_mcap", mc), mc)
                e["chg24"] = chg24
                e["liq"] = liq
                # keep the high-water of each tier so a coin that briefly had
                # smart money still shows it
                e["smart_copy"] = max(int(e.get("smart_copy") or 0), copy_n)
                e["smart_watch"] = max(int(e.get("smart_watch") or 0), watch_n)
                if age_min is not None:
                    e["age_min"] = age_min
                    e["age_real"] = True
                if getattr(t, "symbol", ""):
                    e["symbol"] = t.symbol
                # roll the day baseline forward when it ages past 24h
                if (now - float(e.get("day_base_t") or now)) > 24 * 3600:
                    e["day_base_mcap"] = mc
                    e["day_base_t"] = now
        # prune coins not seen for >48h so the tracker can't grow unbounded
        cutoff = now - 48 * 3600
        for mint in [m for m, e in self._growth.items()
                     if float(e.get("last_t") or 0) < cutoff]:
            self._growth.pop(mint, None)
        self._save_growth()

    def growth_board(self, limit: int = 50) -> list:
        from .launch import growth_rows
        stage = _stage_by_mint(getattr(self, "launchlane", None),
                               self.cfg.launch, self.ranked)
        return growth_rows(getattr(self, "_growth", None) or {}, time.time(),
                           stage, _launch_involved(self.trader, self.prices),
                           limit=limit)

    def _strategy_targets(self) -> list:
        """Category 1E task 5 (under discovery.strategy_dedupe — its OWN
        flag, so the scheduler can arm without it): each CHANGED market
        observation runs the ranked strategies once — however many
        sources nominated the mint and however many wakeups re-serve the
        same unchanged observation. Dedupe, not a cooldown: a newer
        generation (real market move, verdict/phase flip, enrichment
        finding, flow trigger) evaluates again. Flag off: every ranked
        token, exactly as before."""
        if not getattr(self.scanner, "strategy_dedupe", False):
            return self.ranked
        evaluated = self._evaluated_obs_gen
        return [tok for tok in self.ranked
                if evaluated.get(tok.mint)
                != self.scanner.observation_generation(tok.mint)]

    def _mark_strategies_evaluated(self, targets, failed) -> None:
        """Validator W3: a generation is consumed only AFTER the strategy
        pass actually ran for the token. A timed-out lane leaves its
        token unmarked (retried next wakeup — the legacy rhythm), and an
        exception anywhere in the pass skips this marking entirely, so
        nothing silently advances past an unevaluated observation."""
        if not getattr(self.scanner, "strategy_dedupe", False):
            return
        evaluated = self._evaluated_obs_gen
        for tok in targets:
            if tok.mint in failed:
                continue
            evaluated[tok.mint] = \
                self.scanner.observation_generation(tok.mint)
        alive = set(getattr(self.scanner, "tokens", None) or ())
        if alive:
            for mint in [m for m in evaluated if m not in alive]:
                del evaluated[mint]

    async def _strategy_call(self, label: str, tok: Token,
                             coro) -> bool:
        """True when the lane ran to completion; False on the swallowed
        timeout (the caller keeps the token retryable — validator W3)."""
        timeout = max(0.1, float(getattr(self.cfg.copy,
                                         "strategy_timeout_s", 20.0)))
        try:
            await asyncio.wait_for(coro, timeout=timeout)
            return True
        except asyncio.TimeoutError:
            self.log(f"⏱ {label} timed out for {tok.symbol} after "
                     f"{timeout:.0f}s")
            self.audit.write(
                "strategy", label,
                mint=tok.mint,
                decision="skip",
                reason="entry-timeout",
                evidence={"timeout_s": timeout, "token": token_snapshot(tok)},
            )
            return False

    def _scan_stage_start(self, name: str) -> float:
        self.audit.write(
            "runtime", "scan-stage",
            decision="start",
            reason=name,
            evidence={"scan": self.scanner.scans + 1},
        )
        return time.time()

    def _scan_stage_done(self, name: str, started: float) -> None:
        elapsed = time.time() - started
        if elapsed < 5.0:
            return
        self.log(f"🐢 scan stage {name} took {elapsed:.0f}s")
        self.audit.write(
            "runtime", "scan-stage",
            decision="slow",
            reason=name,
            evidence={"scan": self.scanner.scans,
                      "elapsed_s": round(elapsed, 1)},
        )

    def _shadow_mints_due_for_price(self, prices: dict[str, float],
                                    now: float) -> list[str]:
        """Shadow marks only need Jupiter when a scoring checkpoint is due."""
        shadow = getattr(self.trader, "shadow", None)
        marks = getattr(shadow, "marks", None)
        if isinstance(marks, list):
            due: dict[str, tuple[float, int]] = {}
            priced = set(prices)
            for idx, mark in enumerate(marks):
                if not isinstance(mark, dict):
                    continue
                mint = mark.get("mint")
                if not mint or mint in priced:
                    continue
                try:
                    t0 = float(mark.get("t0") or 0.0)
                except (TypeError, ValueError):
                    continue
                due_at = None
                for delay, key in ((900, "p15"), (3600, "p60"),
                                   (14400, "p240")):
                    if (outcome_status(mark, key) == PENDING
                            and now >= t0 + delay):
                        due_at = t0 + delay
                        break
                if due_at is None:
                    continue
                prev = due.get(mint)
                if prev is None or (due_at, idx) < prev:
                    due[mint] = (due_at, idx)
            return [mint for mint, _meta in
                    sorted(due.items(), key=lambda item: item[1])]
        if shadow is None:
            return []
        try:
            return sorted(set(shadow.pending_mints()) - set(prices))
        except AttributeError:
            return []

    def _price_fill_mints(self, prices: dict[str, float],
                          now: float) -> list[str]:
        open_need = [m for m in self.trader.positions if m not in prices]
        open_need += [m for m in getattr(self.trader, "micro_bags", {})
                      if m not in prices and m not in open_need]
        # ghost-held mints (real bot exited, ghost still riding) price on the
        # same sweep — a handful of extra free Jupiter lookups at most
        ghost = getattr(self.trader, "ghost", None)
        if ghost is not None:
            open_need += [m for m in ghost.pending_mints()
                          if m not in prices
                          and m not in self.trader.positions]
        # Shadow owns a single durable due-claim scheduler. Mixing its future
        # checkpoints into the generic scan fill spent API calls early and let
        # one provider batch mutate rows it never attempted.
        return open_need

    async def on_event(self, ev):
        from .gmgn_vote_feed import CrossFeedVoteDedupe
        dedupe = self.__dict__.get("_gmgn_vote_dedupe")
        if dedupe is None:
            dedupe = CrossFeedVoteDedupe()
            self._gmgn_vote_dedupe = dedupe
        if not dedupe.accept(
                source=getattr(ev, "source", "chain"), sig=ev.sig,
                wallet=ev.wallet, mint=ev.mint, side=ev.side,
                ts=ev.ts or time.time(), now=time.time()):
            self.audit.write(
                "ingest", "drop", wallet=ev.wallet, mint=ev.mint,
                decision="drop", reason="gmgn-cross-feed-duplicate",
                evidence={"sig": ev.sig, "source": ev.source})
            return
        tok = self.scanner.tokens.get(ev.mint)
        sym = (tok.symbol if tok and tok.symbol else ev.mint)
        label = (self.tracker.wallets.get(ev.wallet, "") or "").split(" ", 1)[0]
        label_part = f" {label}" if label else ""
        self.log(f"👁{label_part} {ev.wallet} {ev.side} {sym} "
                 f"{ev.sol_amount:.2f} SOL")
        self._note_coin_wallet(ev)
        _ro = getattr(getattr(self, "store", None), "roster", None)
        if _ro is not None:
            _ro.note_event(ev.wallet, ev.ts)
        _kp = getattr(self, "kol_presence", None)
        if _kp is not None:
            _kp.note_event(ev)
        if ev.side == "BUY":
            # mooner flag: every tracked buy feeds the pile counter
            self.moonerflag.note_buy(ev.mint, ev.wallet, ev.ts or time.time(),
                                     tok=tok)
        if ev.wallet in self.slow_wallets:
            # slow roster routes to its own lane — never the fast copy path
            await self.trader.on_slow_event(ev, await S.sol_price())
        else:
            if (ev.wallet in self.sensor_wallets
                    or ev.wallet in getattr(self, "gmgn_watch_wallets", set())):
                role = "sensor"
            elif ev.wallet in self.watch_wallets:
                role = "watcher"
            else:
                role = "roster"
            # A GMGN row never starts a provider call. It can second a roster
            # leader using the daemon's already-maintained SOL mark only.
            sol_price = (self.sol if ev.source == "gmgn_feed"
                         else await S.sol_price())
            await self.trader.on_wallet_event(
                ev, sol_price, copy_allowed=(role == "roster"),
                observed_role=role)
        self._sync_pool_subs()

    def _jupiter_dust_rows(self, now: float) -> list[dict]:
        rows: list[dict] = []
        for mint, bag in (getattr(self.trader, "micro_bags", {}) or {}).items():
            px = float(self.prices.get(mint) or bag.get("last_px") or 0.0)
            rows.append({
                "mint": mint,
                # micro_bags are counterfactual paper remainders. No field in
                # this book is authoritative evidence of a wallet balance.
                "kind": "paper",
                "value_usd": px * float(bag.get("qty") or 0.0),
                "activity_at": float(self._pool_last.get(mint) or 0.0),
                "last_checked": float(self._jupiter_dust_at.get(mint) or 0.0),
            })
        ghost = getattr(self.trader, "ghost", None)
        if ghost is not None:
            for mint in ghost.pending_mints():
                rows.append({"mint": mint, "kind": "ghost",
                             "last_checked": self._jupiter_dust_at.get(mint, 0.0)})
        # One mint can appear in multiple research books. Keep its strongest
        # category and let prioritize_dust apply value/activity promotion.
        by_mint: dict[str, dict] = {}
        strength = {"paper": 3, "ghost": 4, "shadow": 5}
        for row in rows:
            old = by_mint.get(row["mint"])
            if old is None or strength.get(row["kind"], 5) < strength.get(
                    old["kind"], 5):
                by_mint[row["mint"]] = row
        return list(by_mint.values())

    def _jupiter_position_order(self, now: float) -> tuple[list[str], set[str]]:
        rows = []
        risky = set()
        for mint, pos in self.trader.positions.items():
            price = float(self.prices.get(mint) or 0.0)
            pnl = pos.pnl_pct(price) if price else 0.0
            tok = self.scanner.tokens.get(mint)
            entry_liq = float(getattr(pos, "entry_liq", 0.0) or 0.0)
            live_liq = float(getattr(tok, "liquidity_usd", 0.0) or 0.0)
            liq_change = ((live_liq / entry_liq - 1) * 100
                          if entry_liq and live_liq else 0.0)
            path = list(getattr(pos, "path", []) or [])
            prior_price = float(path[-2][1]) if len(path) >= 2 else price
            sharp_move = (abs(price / prior_price - 1) * 100
                          if price and prior_price else 0.0)
            trail_pct = float(self.cfg.exits.trail_pct)
            near_trail = bool(pos.took_profit and pos.peak_price and price
                              and price <= pos.peak_price
                              * (1 - max(0.0, trail_pct - 5.0) / 100))
            row = {
                "mint": mint, "opened": pos.opened,
                "last_quote": self._jupiter_quote_at.get(mint, 0.0),
                "pool_activity_at": self._pool_last.get(mint, 0.0),
                "pnl_pct": pnl,
                "stop_pct": float(self.cfg.exits.stop_loss_pct),
                "liquidity_change_pct": liq_change,
                "urgent": bool(getattr(pos, "risk_flags", []))
                          or sharp_move >= 10.0 or near_trail,
            }
            rows.append(row)
            if prioritize_positions([row], now=now) and (
                    0 < now - pos.opened <= 60
                    or 0 <= now - row["pool_activity_at"] <= 10
                    or pnl <= row["stop_pct"] + 5
                    or abs(liq_change) >= 20 or row["urgent"]):
                risky.add(mint)
        return prioritize_positions(rows, now=now), risky

    async def _refresh_shadow_batch(self, batch: list[str], lane: str) -> None:
        shadow = self.trader.shadow
        attempted = set(batch) & set(shadow.pending_mints())
        self._push_price_observation_role(attempted, "shadow")
        try:
            prices = await S.jup_fresh_prices(batch, lane=lane)
        finally:
            self._pop_price_observation_role(attempted, "shadow")
        changed = shadow.fill(
            prices, attempted_mints=attempted, source=f"jupiter:{lane}",
            observed_at=time.time())
        if changed:
            self.trader.save()

    async def _refresh_shadow_claim(self, claim, lane: str) -> None:
        """Resolve exactly one durable claim; no other shadow rows can move."""
        batch = list(claim.mints)
        self._push_price_observation_role(batch, "shadow")
        try:
            prices = await S.jup_fresh_prices(batch, lane=lane)
        finally:
            self._pop_price_observation_role(batch, "shadow")
        self.trader.shadow.fill_claim(
            claim.claim_id, prices, attempted_mints=set(batch),
            source=f"jupiter:{lane}", observed_at=time.time())

    async def _jupiter_priority_cycle(self) -> None:
        """One 1-second full-book mark and work-conserving quote cycle."""
        now = time.time()
        mints = list(self.trader.positions)[:40]
        # Price V3 accepts 50 ids. Including SOL in the same urgent request
        # breaks the scanner cold-start cycle without spending another call.
        marks = await S.jup_position_marks(mints + [S.SOL_MINT])
        sol_mark = marks.get(S.SOL_MINT)
        if sol_mark is not None and sol_mark.fresh:
            self.sol = sol_mark.value
        fresh = 0
        stale_ages = []
        tick_marks = []
        taps = getattr(self, "fomo_taps", None)
        for mint in mints:
            mark = marks.get(mint)
            if mark is None:
                continue                         # unknown, never a false zero
            if not mark.fresh:
                stale_ages.append(mark.age_s(now))
                continue                         # preserve self.prices as-is
            fresh += 1
            self._merge_price(mint, mark.value, mark.observed_at)
            if mark.liquidity_usd is not None:
                liquidity = getattr(self, "jupiter_liquidity", None)
                if liquidity is None:
                    liquidity = self.jupiter_liquidity = {}
                liquidity[mint] = (mark.liquidity_usd, mark.observed_at)
            if taps is None:
                tick_marks.append(
                    (mint, mark.value, self.scanner.tokens.get(mint),
                     self.sol, None))
        if taps is not None:
            # part 6a: the freshest valid mark per held coin with
            # provenance. SHADOW returns exactly the fresh Jupiter marks
            # above (and writes mark/shadow rows); LIVE returns the
            # freshest in-band mark. Nothing here touches self.prices or
            # a Token field. A tap failure falls back to today's rule.
            try:
                # 09-26: the tick's clock is taken AFTER the await above
                # — the marks' receipt stamps postdate `now`, and an age
                # of now - receipt read 0.0 on every exit
                fires = taps.marks_cycle(
                    positions=self.trader.positions, marks=marks,
                    tokens=self.scanner.tokens, now=time.time())
            except Exception as exc:
                taps.note_crash(exc)
                fires = None
            if fires is None:
                for mint in mints:
                    mark = marks.get(mint)
                    if mark is not None and mark.fresh:
                        tick_marks.append(
                            (mint, mark.value, self.scanner.tokens.get(mint),
                             self.sol, None))
            else:
                mode = taps.marks_mode()
                for mint, fire in fires.items():
                    provenance = fire.as_dict()
                    provenance["mode"] = mode
                    tick_marks.append(
                        (mint, fire.price, self.scanner.tokens.get(mint),
                         self.sol, provenance))

        tasks = []
        quote_calls = 0
        order, risky = self._jupiter_position_order(now)
        jcfg = self.cfg.jupiter
        selection_rows = [
            {"mint": mint, "risky": mint in risky,
             "last_quote": self._jupiter_quote_attempt_at.get(mint, 0.0)}
            for mint in order
            if mint not in self._jupiter_quote_in_flight
        ]
        selected = select_position_quotes(
            selection_rows, limit=max(0, int(jcfg.quotes_per_second)))
        for mint in selected:
            pos = self.trader.positions.get(mint)
            if pos is None or pos.qty <= 0:
                continue
            raw = int(pos.qty * 10 ** pos.decimals)
            if raw <= 0:
                continue
            priority = ("urgent_position" if mint in risky
                        else "normal_position")
            # Reserve the fairness turn before the detached request starts.
            # Success freshness stays separate in _jupiter_quote_at.
            self._jupiter_quote_attempt_at[mint] = time.time()
            self._jupiter_quote_in_flight.add(mint)

            async def quote_one(mint=mint, pos=pos, raw=raw,
                                priority=priority):
                try:
                    quote = await S.jup_quote(
                        mint, S.SOL_MINT, raw, self.cfg.copy.slippage_bps,
                        priority=priority)
                    observed_at = time.time()
                    record_quote_observation(
                        self._jupiter_quote_at, mint, quote, observed_at)
                    self.trader.prime_route_quote(pos, raw, quote,
                                                  self.sol, observed_at)
                finally:
                    self._jupiter_quote_in_flight.discard(mint)

            quote_task = asyncio.create_task(quote_one())
            quote_task.add_done_callback(
                lambda _finished, mint=mint:
                self._jupiter_quote_in_flight.discard(mint))
            tasks.append(quote_task)
            quote_calls += 1

        # Exit ladders can wait on route checks or a real close. They must not
        # stretch the full-book mark cadence, and the same mint must never run
        # two ladders concurrently. Marks are already applied above; a skipped
        # busy mint is evaluated from its latest mark on the next cycle.
        tick_in_flight = getattr(self, "_jupiter_tick_in_flight", None)
        if tick_in_flight is None:
            tick_in_flight = self._jupiter_tick_in_flight = set()
        for mint, price, tok, sol_price, provenance in tick_marks:
            if mint in tick_in_flight:
                continue
            tick_in_flight.add(mint)

            async def evaluate_mark(mint=mint, price=price, tok=tok,
                                    sol_price=sol_price,
                                    provenance=provenance):
                try:
                    # the mark's provenance rides only when the taps are
                    # wired (part 6a); the bare call is today's exactly
                    if provenance is None:
                        await self.trader.tick(
                            mint, price, tok, sol_price,
                            allow_route_fetch=False)
                    else:
                        await self.trader.tick(
                            mint, price, tok, sol_price,
                            allow_route_fetch=False, mark=provenance)
                finally:
                    self._jupiter_tick_in_flight.discard(mint)

            tick_task = asyncio.create_task(evaluate_mark())
            tick_task.add_done_callback(
                lambda _finished, mint=mint:
                self._jupiter_tick_in_flight.discard(mint))
            tasks.append(tick_task)

        hot = []
        if S.jupiter_lane_configured(FREE_CANDIDATES):
            candidates = [t.mint for t in self.ranked
                          if t.mint not in self.trader.positions]
            active_hot = getattr(self, "_jupiter_hot_task", None)
            if candidates and (active_hot is None or active_hot.done()):
                batch_size = max(
                    1, min(50, int(jcfg.candidate_batch_size)))
                cursor = int(getattr(self, "_jupiter_hot_cursor", 0))
                cursor %= len(candidates)
                rotated = candidates[cursor:] + candidates[:cursor]
                hot = rotated[:batch_size]
                self._jupiter_hot_cursor = (
                    cursor + len(hot)) % len(candidates)
                active_hot = asyncio.create_task(S.jup_fresh_prices(
                    hot, lane=FREE_CANDIDATES))
                self._jupiter_hot_task = active_hot
                tasks.append(active_hot)

        background_tasks = getattr(self, "_jupiter_background_tasks", None)
        if background_tasks is None:
            background_tasks = self._jupiter_background_tasks = {}

        # One durable shadow claim globally, at most 50 distinct mints/minute.
        # Reserve one idle background lane before generic dust so future marks
        # never enter the 1-second scheduler and two organizations cannot claim
        # the same checkpoint concurrently.
        claim_due = getattr(self.trader.shadow, "claim_due", None)
        if callable(claim_due):
            for shadow_lane in (FREE_DUST_A, FREE_DUST_B, DEVELOPER):
                active = background_tasks.get(shadow_lane)
                if (S.jupiter_lane_configured(shadow_lane)
                        and (active is None or active.done())):
                    claim = claim_due(now=now, limit=50, lane=shadow_lane)
                    if claim is not None:
                        active = asyncio.create_task(
                            self._refresh_shadow_claim(claim, shadow_lane))
                        background_tasks[shadow_lane] = active
                        tasks.append(active)
                    break
        expire = getattr(self.trader.shadow, "expire_unattempted", None)
        if callable(expire):
            expire(now=now)

        dust_rows = self._jupiter_dust_rows(now)
        dust = prioritize_dust(dust_rows, now=now)
        batch_size = max(1, min(50, int(jcfg.dust_batch_size)))
        take = dust[:2 * batch_size]
        dust_submitted = 0
        for lane, batch in ((FREE_DUST_A, take[:batch_size]),
                            (FREE_DUST_B, take[batch_size:])):
            active = background_tasks.get(lane)
            if (batch and S.jupiter_lane_configured(lane)
                    and (active is None or active.done())):
                for mint in batch:
                    self._jupiter_dust_at[mint] = now
                active = asyncio.create_task(
                    self._fetch_existing_ghost_prices(
                        batch, fresh=True, lane=lane))
                background_tasks[lane] = active
                tasks.append(active)
                dust_submitted += len(batch)
        # Any Developer slots not needed by the open book remain available
        # to useful background work. These calls enter at the lowest priority,
        # so an actual trade submitted mid-cycle still takes the next slot.
        developer_batches = developer_background_batches(
            position_batch=bool(mints), quote_calls=quote_calls,
            pending_quote_calls=len(self._jupiter_quote_in_flight),
            mints=dust[len(take):])
        active_developer = background_tasks.get(DEVELOPER)
        if (developer_batches
                and (active_developer is None or active_developer.done())):
            async def run_developer_background(batches=developer_batches):
                tasks = [
                    self._fetch_existing_ghost_prices(
                        batch, fresh=True, lane=DEVELOPER,
                        priority="background")
                    for batch in batches
                ]
                await asyncio.gather(*tasks)

            active_developer = asyncio.create_task(run_developer_background())
            background_tasks[DEVELOPER] = active_developer
            tasks.append(active_developer)
        for task in tasks:
            self._track_jupiter_task(task)

        if now - self._jupiter_status_at >= 60.0:
            self._jupiter_status_at = now
            age_now = time.time()
            quote_ages = [max(0.0, age_now - self._jupiter_quote_at[mint])
                          for mint in mints if mint in self._jupiter_quote_at]
            attempt_ages = [max(
                0.0, age_now - self._jupiter_quote_attempt_at[mint])
                            for mint in mints
                            if mint in self._jupiter_quote_attempt_at]
            quote_target_s = max(0.1, float(getattr(
                jcfg, "healthy_quote_target_s", 5.0)))
            self.audit.write(
                "runtime", "jupiter-priority", decision="observe",
                reason="organization-cadence",
                evidence={"organizations": S.jupiter_status(),
                          "positions": len(mints), "fresh_marks": fresh,
                          "unknown_marks": sum(
                              1 for mint in mints if mint not in marks),
                          "stale_marks": len(stale_ages),
                          "max_price_age_s": max(stale_ages, default=0.0),
                          "max_quote_age_s": max(quote_ages, default=0.0),
                          "max_quote_attempt_age_s": max(
                              attempt_ages, default=0.0),
                          "unquoted_positions": len(mints) - len(quote_ages),
                          "healthy_quote_target_s": quote_target_s,
                          "positions_over_quote_target": (
                              len(mints) - len(quote_ages)
                              + sum(age > quote_target_s
                                    for age in quote_ages)),
                          "in_flight_quotes": len(
                              self._jupiter_quote_in_flight),
                          "dust_backlog": max(
                              0, len(dust) - dust_submitted)})

    def _record_price_observation(self, *, mint: str, price: float,
                                  observed_at: float, instrument: str,
                                  roles=(), context: str = "",
                                  liquidity_usd=None,
                                  amount_raw: int | None = None) -> None:
        store = self.price_candles
        if store is None:
            return
        active_roles = set(roles or ())
        if mint in self.trader.positions:
            active_roles.add("position")
        if mint in (getattr(self.trader, "micro_bags", {}) or {}):
            active_roles.add("bag")
        if any(tok.mint == mint for tok in (self.ranked or ())):
            active_roles.add("radar")
        active_roles.update(
            role for role, count in
            self.__dict__.get("_price_observation_roles", {}).get(
                mint, {}).items()
            if count > 0)
        if not active_roles:
            return
        try:
            store.observe(
                mint, price, observed_at, instrument=instrument,
                roles=active_roles, context=context,
                liquidity_usd=liquidity_usd, amount_raw=amount_raw)
        except Exception as exc:
            self._log_price_candle_failure("observation", exc)

    def _record_radar_candles(self) -> None:
        for tok in self.ranked or ():
            observed_at = float(
                getattr(tok, "_pair_market_seen_at", 0.0) or 0.0)
            if observed_at <= 0 or not tok.price_usd:
                continue
            self._record_price_observation(
                mint=tok.mint, price=tok.price_usd,
                observed_at=observed_at, instrument="radar-market",
                roles=("radar",),
                context=",".join(sorted(tok.sources))[:128],
                liquidity_usd=tok.liquidity_usd or None)

    def _push_price_observation_role(self, mints, role: str) -> None:
        by_mint = self.__dict__.setdefault("_price_observation_roles", {})
        for mint in set(mints):
            counts = by_mint.setdefault(mint, {})
            counts[role] = counts.get(role, 0) + 1

    def _pop_price_observation_role(self, mints, role: str) -> None:
        by_mint = self.__dict__.setdefault("_price_observation_roles", {})
        for mint in set(mints):
            counts = by_mint.get(mint)
            if not counts:
                continue
            remaining = counts.get(role, 0) - 1
            if remaining > 0:
                counts[role] = remaining
            else:
                counts.pop(role, None)
            if not counts:
                by_mint.pop(mint, None)

    async def _fetch_existing_fill_prices(self, mints: list[str]) -> dict:
        """Fetch the already-budgeted fill batch while labeling ghost rows."""
        return await self._fetch_existing_ghost_prices(
            mints, fresh=False, lane=FREE_CANDIDATES,
            priority="candidate_enrichment")

    async def _fetch_existing_ghost_prices(
            self, mints: list[str], *, fresh: bool, lane: str,
            priority: str = "background") -> dict:
        """Label ghost observations around an existing Jupiter request."""
        ghost = getattr(self.trader, "ghost", None)
        try:
            pending = set(ghost.pending_mints()) if ghost is not None else set()
        except Exception:
            pending = set()
        ghost_mints = set(mints) & pending
        self._push_price_observation_role(ghost_mints, "ghost")
        try:
            if fresh:
                return await S.jup_fresh_prices(
                    mints, lane=lane, priority=priority)
            return await S.jup_prices(mints, lane=lane, priority=priority)
        finally:
            self._pop_price_observation_role(ghost_mints, "ghost")

    def _log_price_candle_failure(self, operation: str,
                                  exc: BaseException) -> None:
        try:
            self.log(f"price candles {operation} failed: {exc}")
        except Exception:
            pass

    def _start_price_candles(self) -> None:
        """Attach research storage without making daemon startup depend on it."""
        try:
            from .price_candles import PriceCandleStore
            self.price_candles = PriceCandleStore(
                self.cfg.data_dir, self.log, retention_days=90)
        except Exception as exc:
            self.price_candles = None
            S.set_price_observer(None)
            self.trader.price_observer = None
            self._log_price_candle_failure("startup", exc)
            return
        S.set_price_observer(self._record_price_observation)
        self.trader.price_observer = self._record_price_observation

    def _flush_price_candles(self) -> None:
        store = self.price_candles
        if store is None:
            return
        try:
            store.flush()
            store.checkpoint()
        except Exception as exc:
            self._log_price_candle_failure("periodic flush", exc)

    def _persist_shutdown_state(self) -> None:
        """Research storage may fail; authoritative trader state still saves."""
        try:
            if self.price_candles is not None:
                self.price_candles.close()
        except Exception as exc:
            self._log_price_candle_failure("shutdown", exc)
        finally:
            self.trader.save()
        self.clusters.save(force=True)
        self.audit.close()
        self.log("state saved. bye.")

    def _track_jupiter_task(self, task: asyncio.Task) -> None:
        """Retain and reap detached scheduler submissions without warnings."""
        self._jupiter_tasks.add(task)

        def done(finished: asyncio.Task) -> None:
            self._jupiter_tasks.discard(finished)
            try:
                finished.result()
            except (asyncio.CancelledError, Exception):
                pass

        task.add_done_callback(done)

    def _build_maintenance_snapshot(
            self, sol_price: float) -> MaintenanceSnapshot:
        now = time.time()
        prices = {}
        open_mints = set(getattr(
            getattr(self, "trader", None), "positions", {}))
        for tok in self.ranked:
            observed_at = float(
                getattr(tok, "_pair_market_seen_at", 0.0) or 0.0)
            if (tok.price_usd and observed_at > 0
                    and tok.mint not in open_mints
                    and now - tok.seen_at < 120):
                prices[tok.mint] = PriceObservation(
                    float(tok.price_usd), observed_at)
        self._discovery_epoch = (
            self.__dict__.get("_discovery_epoch", 0) + 1)
        return MaintenanceSnapshot.build(
            epoch=self._discovery_epoch,
            created_at=now,
            sol_price=sol_price,
            prices=prices,
            tokens=self.scanner.tokens,
        )

    def _maintenance_soft_deadline_s(self) -> float:
        """Resolved epoch soft deadline (`maintenance_soft_deadline_s`):
        None derives 0.75 x maintenance_timeout_s, and explicit-or-
        derived clamps to [30, maintenance_timeout_s - 10] so the
        governor always fires before the axe with room left to sweep a
        little and save; an unparseable knob falls back to the
        derivation."""
        cfg = getattr(self, "cfg", None)
        timeout_s = float(getattr(cfg, "maintenance_timeout_s", 120) or 120)
        raw = getattr(cfg, "maintenance_soft_deadline_s", None)
        try:
            soft_s = float(raw)
            if not math.isfinite(soft_s):
                raise ValueError(raw)
        except (TypeError, ValueError):
            soft_s = 0.75 * timeout_s
        hi = max(5.0, timeout_s - 10.0)
        return min(max(soft_s, min(30.0, hi)), hi)

    def _maintenance_price_reuse_s(self) -> float:
        """Resolved `maintenance_price_reuse_s`: seconds a held mint's
        shared mark may be old and still be served to the exit sweep
        from RAM instead of the epoch's Jupiter batch. <= 0, missing or
        unparseable = off (the fetch list is exactly what it was)."""
        raw = getattr(getattr(self, "cfg", None),
                      "maintenance_price_reuse_s", 0)
        try:
            reuse_s = float(raw)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(reuse_s) or reuse_s <= 0:
            return 0.0
        return reuse_s

    async def _maintenance_cycle(
            self, snapshot: MaintenanceSnapshot) -> None:
        """Maintenance-context wrapper: the epoch's whole task tree runs
        with bounded admission armed; any exit path resets the flag so
        serial mode can never leak it into the scan task."""
        from .maintenance import MAINTENANCE_CONTEXT
        context_token = MAINTENANCE_CONTEXT.set(True)
        try:
            await self._maintenance_cycle_inner(snapshot)
        finally:
            MAINTENANCE_CONTEXT.reset(context_token)

    async def _maintenance_cycle_inner(
            self, snapshot: MaintenanceSnapshot) -> None:
        stage_t = self._scan_stage_start("price-fill")
        now = time.time()
        # epoch soft-deadline governor (2026-08-31 night 2: the phases
        # before the exit sweep ate 75-105s under a saturated Jupiter
        # queue, so the maintenance_timeout_s axe kept falling while the
        # sweep was inside its own budget — 7/7 epochs died, no done
        # rows, no saves). Past the deadline the epoch stops STARTING
        # skippable phases and drives to the save: every epoch ENDS as a
        # done row, degrading coverage honestly instead of dying.
        epoch_start_mono = time.monotonic()
        soft_deadline_mono = (epoch_start_mono
                              + self._maintenance_soft_deadline_s())
        app_phases_skipped: list[str] = []
        pre_refresh_skips: list[str] = []
        cfg = getattr(self, "cfg", None)
        timeout_s = float(getattr(cfg, "maintenance_timeout_s", 120) or 120)
        admission_s = float(getattr(cfg, "maintenance_admission_timeout_s",
                                    10.0) or 10.0)
        # phase round-robin (2026-09-01 queue relief): measured 6h, the
        # governor shed bag-pairs / pool-subs / prune on 216 of 219
        # epochs — prune NEVER ran. With the knob on, the skippable phase
        # whose turn it is still runs past the soft deadline (bounded by
        # its own budget and the hard-axe guard below); the rest are shed
        # as before, so each runs at least every 4th pressured epoch. The
        # turn lives in RAM and advances whenever the turn-holder ran —
        # on its turn or normally. Position exits are never in the
        # rotation: the sweep keeps its guaranteed slot exactly as today.
        rr_enabled = bool(getattr(cfg, "maintenance_phase_round_robin",
                                  False))
        rr_phase = None
        rr_until_mono = None
        rr_index = 0
        app_phases_served_rr: list[str] = []
        if rr_enabled:
            from .maintenance import RR_AXE_MARGIN_S, RR_PHASES
            try:
                rr_index = int(
                    self.__dict__.get("_maintenance_rr_index", 0) or 0)
            except (TypeError, ValueError):
                rr_index = 0
            rr_phase = RR_PHASES[rr_index % len(RR_PHASES)]
            # hard-axe guard: a turn is served only while its admission
            # bound plus the sweep floor / save still fit under the
            # worker's maintenance_timeout_s axe
            rr_until_mono = (epoch_start_mono + timeout_s - admission_s
                             - RR_AXE_MARGIN_S)

        def soft_over(phase: str) -> bool:
            if time.monotonic() < soft_deadline_mono:
                return False
            if (rr_phase == phase and rr_until_mono is not None
                    and time.monotonic() < rr_until_mono):
                app_phases_served_rr.append(phase)   # its turn: runs
                return False
            app_phases_skipped.append(phase)
            return True

        breadcrumb = self.__dict__.get("_maintenance_phase")

        def note(phase: str = "", label: str = "") -> None:
            if breadcrumb is None:
                return
            try:
                if phase:
                    breadcrumb.enter(phase, label)
                elif label:
                    breadcrumb.label(label)
            except Exception:
                pass

        note("price-fill")
        if breadcrumb is not None:
            try:
                breadcrumb.reset_skips()
            except Exception:
                pass
        from .maintenance import admit_maintenance

        def held_mints() -> list[str]:
            held = list(self.trader.positions)
            held.extend(
                mint for mint in
                (getattr(self.trader, "micro_bags", {}) or {})
                if mint not in self.trader.positions)
            return held

        def is_holding(mint: str) -> bool:
            return (mint in self.trader.positions
                    or mint in
                    (getattr(self.trader, "micro_bags", {}) or {}))

        class SnapshotPrice(float):
            """A discovery price that loses authority on a concurrent open."""

            def __new__(cls, value, mint):
                instance = super().__new__(cls, value)
                instance.mint = mint
                return instance

            def __bool__(self):
                return super().__bool__() and not is_holding(self.mint)

        def shared_after_snapshot(mint: str) -> float:
            snapshot_observation = snapshot.prices.get(mint)
            cutoff = (snapshot_observation.observed_at
                      if snapshot_observation is not None
                      else snapshot.created_at)
            try:
                shared_price = float(self.prices.get(mint, 0.0))
                shared_observed_at = float(
                    self.__dict__.get("_price_observed_at", {}).get(
                        mint, 0.0))
            except (TypeError, ValueError):
                return 0.0
            if (math.isfinite(shared_price) and shared_price > 0
                    and math.isfinite(shared_observed_at)
                    and shared_observed_at > cutoff):
                return shared_price
            return 0.0

        # price-fill mark reuse (2026-09-01 queue relief,
        # `maintenance_price_reuse_s`): the 1Hz priority loop and the
        # pool ticks stamp self.prices through _merge_price; a held mint
        # whose mark is at most reuse_s old is served from that mark and
        # left OUT of the network batch. The stamp IS the loop's flag: a
        # stale (fresh=False) or unknown mark is never merged, so its
        # stamp does not advance and the mint ages out of the window. 0
        # = off — the fetch list is byte-identical to before.
        reuse_s = self._maintenance_price_reuse_s()
        reused_marks: set[str] = set()

        def reusable_mark(mint: str, at: float) -> float:
            if reuse_s <= 0:
                return 0.0
            try:
                mark = float(self.prices.get(mint, 0.0))
                mark_observed_at = float(
                    self.__dict__.get("_price_observed_at", {}).get(
                        mint, 0.0))
            except (TypeError, ValueError):
                return 0.0
            if (math.isfinite(mark) and mark > 0
                    and math.isfinite(mark_observed_at)
                    and mark_observed_at > 0
                    and at - mark_observed_at <= reuse_s):
                return mark
            return 0.0

        def shared_or_reused(mint: str, at: float) -> float:
            shared_price = shared_after_snapshot(mint)
            if shared_price:
                return shared_price
            reused_price = reusable_mark(mint, at)
            if reused_price:
                reused_marks.add(mint)
            return reused_price

        initial_holdings = set(held_mints())
        prices = {
            mint: observation.value
            for mint, observation in snapshot.prices.items()
            if mint not in initial_holdings
        }
        trusted_holdings = set()
        for mint in initial_holdings:
            shared_price = shared_or_reused(mint, now)
            if shared_price:
                prices[mint] = shared_price
                trusted_holdings.add(mint)

        need = self._price_fill_mints(prices, now)
        attempted = set(need)
        fetched_observations = {}

        def accept_fetched(fetched, observed_at: float) -> set[str]:
            accepted = set()
            for mint, price in fetched.items():
                known = snapshot.tokens.get(mint)
                # A quote 99.9% below last-known on a freshly seen liquid
                # token is index lag or migration, not an exit price.
                if (known and known.price_usd and known.liquidity_usd > 1000
                        and now - known.seen_at < 120
                        and price < known.price_usd * 0.001):
                    continue
                prices[mint] = price
                fetched_observations[mint] = PriceObservation(
                    price, observed_at)
                accepted.add(mint)
            return accepted

        if need and not soft_over("price-fill"):
            note(label=f"jup-price-batch:{len(need)}")
            _ok, fetched = await admit_maintenance(
                self._fetch_existing_fill_prices(need), admission_s,
                breadcrumb)
            accepted = accept_fetched(fetched or {}, time.time())
            trusted_holdings.update(accepted & set(held_mints()))

        # Entries can land while the first provider request is suspended.
        # Rebuild membership once and give those mints the same shared-or-fill
        # treatment without turning maintenance into an unbounded retry loop.
        late_holdings = held_mints()
        late_need = []
        for mint in late_holdings:
            if mint in trusted_holdings:
                continue
            shared_price = shared_or_reused(mint, time.time())
            if shared_price:
                prices[mint] = shared_price
                trusted_holdings.add(mint)
            else:
                prices.pop(mint, None)
                if mint not in attempted:
                    late_need.append(mint)
        if late_need and not soft_over("price-fill:late"):
            note(label=f"jup-price-batch:late:{len(late_need)}")
            _ok, fetched = await admit_maintenance(
                self._fetch_existing_fill_prices(late_need), admission_s,
                breadcrumb)
            accepted = accept_fetched(fetched or {}, time.time())
            trusted_holdings.update(accepted & set(held_mints()))

        final_holdings = set(held_mints())
        for mint in final_holdings:
            if mint in trusted_holdings:
                continue
            shared_price = shared_or_reused(mint, time.time())
            if shared_price:
                prices[mint] = shared_price
                trusted_holdings.add(mint)
            else:
                # A still-newer open is safely deferred to the next cycle;
                # it never inherits pre-open snapshot price authority.
                prices.pop(mint, None)
        for mint, observation in snapshot.prices.items():
            if mint not in final_holdings:
                prices.setdefault(mint, observation.value)

        snapshot_only = set(snapshot.prices) - set(fetched_observations)
        snapshot_only.difference_update(trusted_holdings)
        for mint in snapshot_only:
            if mint in prices:
                prices[mint] = SnapshotPrice(prices[mint], mint)
        self._scan_stage_done("price-fill", stage_t)

        stage_t = self._scan_stage_start("position-refresh")
        for mint, observation in snapshot.prices.items():
            if mint in final_holdings:
                continue
            self._merge_price(
                mint, observation.value, observation.observed_at)
        for mint, observation in fetched_observations.items():
            self._merge_price(
                mint, observation.value, observation.observed_at)
        # budgeted graceful epoch (1A breach fix): arm the soft work
        # budget — 0.6 of the hard timeout, checked between probe items —
        # so the epoch always ENDS as a completed one with a remainder
        # instead of being timeout-cancelled at maintenance_timeout_s
        self.trader.maintenance_deadline_s = \
            time.time() + 0.6 * timeout_s
        # the governor's seam into the trader: refresh gates its own
        # pre-sweep phases and composes the exit sweep's effective
        # budget against the SAME deadline instant the app governs by
        self.trader.maintenance_soft_deadline_mono = soft_deadline_mono
        if rr_enabled:
            # the round-robin seam: only the mark-sweep turn is the
            # trader's to serve; the same hard-axe guard bounds it
            self.trader.maintenance_rr_phase = (
                rr_phase if rr_phase == "mark-sweep" else None)
            self.trader.maintenance_rr_until_mono = rr_until_mono
        await self.trader.refresh(
            prices, snapshot.tokens, snapshot.sol_price)
        self._maintenance_remainder = dict(
            getattr(self.trader, "last_maintenance_remainder", None) or {})
        if reuse_s > 0:
            self._maintenance_remainder["price_fill_reused"] = len(
                reused_marks)
        pre_refresh_skips = list(app_phases_skipped)
        self._scan_stage_done("position-refresh", stage_t)
        try:
            # the save, _publish_radar and the done row are UNSKIPPABLE:
            # they are the whole point of the governor. Everything after
            # them is next-epoch work when the deadline has passed.
            note("save")
            self.trader.save()
            self._publish_radar()
            if not soft_over("bag-pairs"):
                note("bag-pairs", "dex-pair-lookup")
                await admit_maintenance(self._resolve_bag_pairs(),
                                        admission_s, breadcrumb)
            if not soft_over("pool-subs"):
                self._sync_pool_subs()
            if not soft_over("prune"):
                self._prune_prices()
        finally:
            if breadcrumb is not None and isinstance(
                    self._maintenance_remainder, dict):
                # the done row reports the WHOLE epoch's skips
                self._maintenance_remainder["admission_skips"] = dict(
                    breadcrumb.skips)
            remainder = self.__dict__.get("_maintenance_remainder")
            if isinstance(remainder, dict):
                # ...and the whole epoch's governor verdict: app-side
                # skips wrap the trader-side ones in epoch order
                trader_skipped = list(
                    remainder.get("phases_skipped", None) or [])
                remainder["phases_skipped"] = (
                    pre_refresh_skips + trader_skipped
                    + app_phases_skipped[len(pre_refresh_skips):])
                remainder["soft_deadline_hit"] = bool(
                    remainder.get("soft_deadline_hit", False)
                    or app_phases_skipped)
                if rr_enabled:
                    trader_served = list(
                        remainder.get("phases_served_rr", None) or [])
                    remainder["phases_served_rr"] = (
                        trader_served + app_phases_served_rr)
                    # the turn advances whenever the turn-holder ran —
                    # on its turn or normally; a turn the axe guard
                    # refused is kept for the next epoch
                    if rr_phase not in remainder["phases_skipped"]:
                        self._maintenance_rr_index = rr_index + 1
            note("idle")

    async def _offer_maintenance(
            self, snapshot: MaintenanceSnapshot) -> None:
        self._maintenance_offered_mono = time.monotonic()   # K2 clock
        worker = getattr(self, "_maintenance_worker", None)
        enabled = bool(getattr(self.cfg, "async_maintenance_enabled", False))
        if not enabled or worker is None:
            await self._maintenance_cycle(snapshot)
            return
        worker.offer(snapshot)

    def _maintenance_snapshot_max_wait_s(self) -> float:
        """Resolved `maintenance_snapshot_max_wait_s` (K2): how long the
        maintenance clock waits for a discovery-built snapshot before
        building one itself. None or unparseable derives scan_interval_s
        (the normal one-per-scan cadence); <= 0 = off."""
        cfg = getattr(self, "cfg", None)
        try:
            interval = float(getattr(cfg, "scan_interval_s", 45) or 45)
        except (TypeError, ValueError):
            interval = 45.0
        raw = getattr(cfg, "maintenance_snapshot_max_wait_s", None)
        if raw is None:
            return interval
        try:
            wait_s = float(raw)
        except (TypeError, ValueError):
            return interval
        if not math.isfinite(wait_s):
            return interval
        return wait_s if wait_s > 0 else 0.0

    async def _maintenance_clock_loop(self, stop: asyncio.Event) -> None:
        """K2 (2026-09-10): maintenance's OWN clock. Snapshots are offered
        only at the tail of a discovery epoch (scan_cycle / incremental),
        so a provider hung inside scanner.scan() held the bags / prune /
        leader-keep sweeps for up to scan_timeout_s. When no snapshot was
        offered within maintenance_snapshot_max_wait_s this task builds
        one from the last known token map and prices and offers it; the
        worker's latest-wins coalescing and its own timeout bound it
        exactly like a discovery offer. Async mode only: serial
        maintenance runs inside discovery by design and must never run
        beside it."""
        worker = getattr(self, "_maintenance_worker", None)
        if worker is None or not bool(
                getattr(self.cfg, "async_maintenance_enabled", False)):
            return
        wait_s = self._maintenance_snapshot_max_wait_s()
        if wait_s <= 0:
            return
        self._maintenance_offered_mono = time.monotonic()
        while not stop.is_set():
            last = float(self.__dict__.get("_maintenance_offered_mono", 0.0))
            due_in = last + wait_s - time.monotonic()
            if due_in > 0:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=due_in)
                except asyncio.TimeoutError:
                    pass
                continue
            solp = float(getattr(self, "sol", 0.0) or 0.0)
            try:
                snapshot = self._build_maintenance_snapshot(solp)
            except Exception as exc:
                self.log(f"maintenance self-clock: snapshot failed {exc!r}")
                self._maintenance_offered_mono = time.monotonic()
                continue
            self._write_runtime_audit(
                "maintenance-self-clock", "offered",
                "no-snapshot-within-max-wait",
                {"epoch": snapshot.epoch, "max_wait_s": wait_s,
                 "since_last_offer_s": round(time.monotonic() - last, 1),
                 "prices": len(snapshot.prices),
                 "tokens": len(snapshot.tokens)})
            await self._offer_maintenance(snapshot)

    def _category2_pending_mints(self) -> set[str]:
        """2E class 2: exits already ORDERED but not yet booked (the paper
        single-flight pending marker on the position). Entries are
        synchronous today, so pending-entry has nothing to read yet."""
        pending: set[str] = set()
        for mint, pos in self.trader.positions.items():
            if (getattr(pos, "evidence", None)
                    or {}).get("paper_exit_pending"):
                pending.add(mint)
        return pending

    def _discovery_now(self) -> float:
        return time.monotonic()

    async def _wait_for_next_discovery(
            self, stop: asyncio.Event, delay_s: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay_s)
        except asyncio.TimeoutError:
            pass

    # ---- category 1B port: the serialized discovery owner (stage 3,
    # behind discovery.wake_enabled). One task owns full scans and
    # incremental epochs; pending durable work wakes it within
    # incremental_wake_s; repeated wakeups coalesce.

    def submit_discovery_nomination(
            self, nomination: DiscoveryNomination) -> NominationResult:
        """Persist source-neutral optional work and wake its sole owner."""
        return self.submit_discovery_nominations((nomination,))[0]

    def submit_discovery_nominations(
            self, nominations) -> tuple[NominationResult, ...]:
        """Persist one producer batch and register policy-generation wakes.

        The scanner applies the same admission verdicts as the callback
        drain; evidence-only nominations (fomo:*) are durable provenance
        and never wake the owner."""
        nominations = tuple(nominations)
        nominate = getattr(self.scanner, "nominate_discovery", None)
        if nominate is None:
            work = getattr(self.scanner, "discovery_work", None)
            if work is None:
                return (NominationResult.REJECTED,) * len(nominations)
            nominate = work.nominate_many
        results = tuple(nominate(nominations))
        discovery_cfg = getattr(self.cfg, "discovery", None)
        wake_armed = getattr(discovery_cfg, "wake_enabled", False) is True
        work = getattr(self.scanner, "discovery_work", None)
        policy = [(nomination, result)
                  for nomination, result in zip(nominations, results)
                  if result is not NominationResult.REJECTED
                  and is_policy_nomination(nomination)]
        if wake_armed and policy and work is not None:
            requested_at = self._discovery_now()
            requests = self.__dict__.setdefault(
                "_discovery_wake_requests", {})
            for nomination, _result in policy:
                current = work.get(nomination.mint)
                generation = getattr(current, "_generation", 0)
                key = (nomination.mint, generation)
                inherited = [
                    at for prior, at in requests.items()
                    if prior[0] == nomination.mint]
                for prior in tuple(requests):
                    if prior[0] == nomination.mint and prior != key:
                        requests.pop(prior, None)
                requests.setdefault(key, min((requested_at, *inherited)))
            self._discovery_wake_requested_at = min(requests.values())
            wake = self.__dict__.get("_discovery_wake")
            if wake is None:
                wake = self._discovery_wake = asyncio.Event()
            wake.set()
        if any(result is not NominationResult.REJECTED
               for result in results):
            self._publish_discovery_health()
        return results

    def _capture_discovery_wakes(self):
        requests = self.__dict__.get("_discovery_wake_requests")
        if requests:
            return frozenset(requests)
        requested_at = self.__dict__.get("_discovery_wake_requested_at")
        if requested_at is None:
            return frozenset()
        return frozenset({("__legacy__", requested_at)})

    def _consume_discovery_wakes(self, captured) -> None:
        requests = self.__dict__.get("_discovery_wake_requests")
        if requests is not None:
            for key in captured:
                requests.pop(key, None)
            if requests:
                self._discovery_wake_requested_at = min(requests.values())
                return
            self.__dict__.pop("_discovery_wake_requests", None)
        legacy = next((key[1] for key in captured
                       if key and key[0] == "__legacy__"), None)
        if (legacy is None or self.__dict__.get(
                "_discovery_wake_requested_at") == legacy):
            self.__dict__.pop("_discovery_wake_requested_at", None)
        if "_discovery_wake_requested_at" not in self.__dict__:
            wake = self.__dict__.get("_discovery_wake")
            if wake is not None:
                wake.clear()

    def _publish_discovery_health(self) -> None:
        """Let passive viewers read clocks owned by this daemon process."""
        work = getattr(self.scanner, "discovery_work", None)
        sync = getattr(work, "sync", None)
        if sync is not None:
            try:
                sync()
            except Exception:
                pass
        writer = getattr(diag_mod, "write_discovery_health_snapshot", None)
        if writer is not None:
            # 1E (2026-09-09): the wallet feed's liveness rides the same
            # snapshot so pulsecheck can see an open-but-silent socket
            # (MirrorFeed reads from the primary leg, like every other
            # attribute). None when there is no feed — never invented.
            wallet_ws = None
            liveness = getattr(getattr(self, "ws", None), "liveness", None)
            if liveness is not None:
                try:
                    wallet_ws = liveness()
                except Exception:
                    wallet_ws = None
            try:
                writer(self.cfg, self.scanner, wallet_ws=wallet_ws)
            except Exception:
                pass

    async def _wait_for_wake_or_stop(
            self, stop: asyncio.Event, delay_s: float) -> None:
        wake = self.__dict__.get("_discovery_wake")
        if wake is None:
            wake = self._discovery_wake = asyncio.Event()
        await wait_for_event_or_stop(wake, stop, delay_s)

    def _incremental_discovery_due(self) -> bool:
        store = getattr(self.scanner, "discovery_work", None)
        if store is None:
            return False
        if getattr(store, "mutation_locked", False):
            return False
        if store.due(now=time.time(), limit=1):
            return True
        source_due = getattr(self.scanner, "source_work_due", None)
        return bool(source_due is not None
                    and source_due(self._discovery_now()))

    def _next_discovery_owner_delay(
            self, now: float, next_full_at: float) -> float:
        discovery_cfg = getattr(self.cfg, "discovery", None)
        delays = [
            max(0.1, float(getattr(
                discovery_cfg, "incremental_wake_s",
                INCREMENTAL_DISCOVERY_WAKE_S))),
            max(0.0, next_full_at - now),
        ]
        next_source = getattr(self.scanner, "next_source_due_at", None)
        if next_source is not None:
            deadline = next_source()
            if deadline is not None:
                delays.append(max(0.0, deadline - now))
        store = getattr(self.scanner, "discovery_work", None)
        health = getattr(store, "health", None)
        if (health is not None
                and not getattr(store, "mutation_locked", False)):
            try:
                retry_at = health(now=time.time()).get("next_attempt_at")
                if retry_at is not None:
                    delays.append(max(0.0, retry_at - time.time()))
            except (AttributeError, TypeError, ValueError):
                pass
        return min(delays)

    async def _run_full_discovery_epoch(self) -> None:
        await self.scan_cycle()

    async def _run_incremental_discovery_epoch(self):
        """One bounded due-work pass: collect due sources, resolve due
        inbox work through the merge authority (acks on genuine
        examination, exactly like the full scan), re-rank what changed
        and run the ranked strategies once for it."""
        captured_wakes = self._capture_discovery_wakes()
        discovery_cfg = getattr(self.cfg, "discovery", None)
        batch_limit = max(1, int(getattr(
            discovery_cfg, "incremental_batch_mints", 20) or 20))
        source_due = getattr(self.scanner, "source_work_due", None)
        collect = getattr(self.scanner, "collect_due_sources", None)
        if (collect is not None and source_due is not None
                and source_due(self._discovery_now())):
            await collect()
        result = await self.scanner.resolve_pending(
            now=time.time(), limit=batch_limit)
        attempted_generations = dict(result.attempted_generations)
        serviced_wakes = frozenset(
            key for key in captured_wakes
            if result.attempted and (
                key[0] == "__legacy__"
                or (key[0] in attempted_generations
                    and key[1] <= attempted_generations[key[0]])))
        self._consume_discovery_wakes(serviced_wakes)
        if not result.changed:
            return result
        now = time.time()
        eligible = []
        for mint in result.changed:
            token = self.scanner.tokens.get(mint)
            if token is None or not self.scanner._radar_ok(token, now):
                continue
            safety.score(token, self.cfg)
            eligible.append(token)
        changed = set(result.changed)
        ranked_by_mint = {token.mint: token for token in self.ranked
                         if token.mint not in changed}
        ranked_by_mint.update((token.mint, token) for token in eligible)
        self.ranked = sorted(ranked_by_mint.values(),
                             key=lambda token: token.score, reverse=True)
        self._publish_radar()
        if not eligible:
            return result
        solp = float(getattr(self, "sol", 0.0) or 0.0)
        if getattr(self.scanner, "strategy_dedupe", False):
            evaluated = self._evaluated_obs_gen
            targets = [token for token in eligible
                       if evaluated.get(token.mint)
                       != self.scanner.observation_generation(token.mint)]
        else:
            targets = eligible
        failed = await self._run_ranked_strategies(
            targets, solp, second_look=False)
        self._mark_strategies_evaluated(targets, failed)
        snapshot = self._build_maintenance_snapshot(solp)
        await self._offer_maintenance(snapshot)
        self._publish_radar()
        return result

    def _tap_nominations(self, next_full_at) -> None:
        """Part 6b: one live-feed nomination tick. The owner loop's
        deadline is on the monotonic clock while the tap measures leads
        on the wall clock (feed receipts are wall stamps), so the
        deadline is converted here — the 09-26 day book's 19,832 leads
        of exactly 0.0 were monotonic minus wall, clamped to zero."""
        taps = getattr(self, "fomo_taps", None)
        if taps is None:
            return
        try:
            from .fomo_taps import wall_deadline
            wall_now = time.time()
            deadline = None
            if next_full_at is not None:
                deadline = wall_deadline(next_full_at,
                                         mono_now=self._discovery_now(),
                                         wall_now=wall_now)
            taps.nomination_tick(self.scanner, feeds=self, now=wall_now,
                                 next_full_at=deadline)
        except Exception as exc:
            taps.note_crash(exc)

    async def _discovery_owner_loop(self, stop: asyncio.Event) -> None:
        """Serialize full scans and due-only incremental work in one task."""
        wake = self.__dict__.get("_discovery_wake")
        if wake is None:
            wake = self._discovery_wake = asyncio.Event()
        next_full_at = self._discovery_now()
        previous_full_started = None
        full_attempt = 0
        incremental_attempt = 0

        while not stop.is_set():
            now = self._discovery_now()
            target_interval = float(self.cfg.scan_interval_s)
            # part 6b: the live-feed nomination tap runs on every wake of
            # the owner loop (at most incremental_wake_s apart), BEFORE
            # the due check, so a LIVE nomination is examined on this very
            # wake. SHADOW only writes what it would have done.
            self._tap_nominations(next_full_at)
            if now < next_full_at and self._incremental_discovery_due():
                incremental_attempt += 1
                started = now
                wake_requested_at = self.__dict__.get(
                    "_discovery_wake_requested_at")
                due_source = getattr(
                    self.scanner, "due_source_requested_at", None)
                source_requested_at = (
                    due_source(started) if due_source is not None else None)
                if (source_requested_at is not None
                        and source_requested_at <= started):
                    wake_requested_at = min(
                        request for request in (
                            wake_requested_at, source_requested_at)
                        if request is not None)
                wake_delay = (None if wake_requested_at is None else
                              max(0.0, started - wake_requested_at))
                outcome = "complete"
                timeout = max(10.0, float(getattr(
                    self.cfg, "scan_timeout_s",
                    max(120.0, target_interval * 3))))
                try:
                    await asyncio.wait_for(
                        self._run_incremental_discovery_epoch(),
                        timeout=timeout)
                except asyncio.TimeoutError:
                    outcome = "timeout"
                    self.log(f"incremental scan timeout after "
                             f"{timeout:.0f}s")
                except Exception as exc:
                    outcome = "error"
                    self.log(f"incremental scan error: {exc!r}")
                self._publish_discovery_health()
                duration = max(0.0, self._discovery_now() - started)
                self._write_runtime_audit(
                    "discovery-incremental-epoch", outcome,
                    "pending-discovery-work",
                    {"attempt": incremental_attempt,
                     "wake_epoch_kind": "incremental",
                     "wake_delay_s": wake_delay,
                     "duration_s": duration,
                     "batch_limit": max(1, int(getattr(
                         getattr(self.cfg, "discovery", None),
                         "incremental_batch_mints", 20) or 20))})
                continue

            if now >= next_full_at:
                started = now
                full_wake_requested_at = self.__dict__.get(
                    "_discovery_wake_requested_at")
                due_source = getattr(
                    self.scanner, "due_source_requested_at", None)
                source_requested_at = (
                    due_source(started) if due_source is not None else None)
                if source_requested_at is not None:
                    full_wake_requested_at = min(
                        request for request in (
                            full_wake_requested_at, source_requested_at)
                        if request is not None)
                start_gap = (None if previous_full_started is None else
                             max(0.0, started - previous_full_started))
                previous_full_started = started
                full_attempt += 1
                outcome = "complete"
                timeout = max(10.0, float(getattr(
                    self.cfg, "scan_timeout_s",
                    max(120.0, target_interval * 3))))
                try:
                    await asyncio.wait_for(
                        self._run_full_discovery_epoch(), timeout=timeout)
                    if self.headless:
                        green = sum(
                            1 for token in self.ranked
                            if token.verdict == "🟢")
                        self.log(f"📡 scan #{self.scanner.scans}: "
                                 f"{len(self.ranked)} on radar, "
                                 f"{green} green, "
                                 f"{self.scanner.last_scan_s:.0f}s")
                except asyncio.TimeoutError:
                    outcome = "timeout"
                    self.log(f"⏱ scan timeout after {timeout:.0f}s")
                    self._write_runtime_audit(
                        "scan-timeout", "timeout", "scan-cycle",
                        {"timeout_s": timeout})
                except Exception as exc:
                    outcome = "error"
                    import traceback
                    self.log(f"scan error: {exc!r}")
                    try:
                        with open(os.path.join(
                                self.cfg.data_dir, "errors.log"),
                                "a", encoding="utf-8") as f:
                            f.write(f"--- {time.strftime('%F %T')}\n")
                            f.write(traceback.format_exc())
                    except OSError:
                        pass

                self._publish_discovery_health()
                finished = self._discovery_now()
                pending_after_full = self._incremental_discovery_due()
                if pending_after_full:
                    full_wake_delay = (
                        None if full_wake_requested_at is None else
                        max(0.0, started - full_wake_requested_at))
                else:
                    during_full_request = self.__dict__.get(
                        "_discovery_wake_requested_at")
                    serviced_requests = [request for request in (
                        full_wake_requested_at, during_full_request)
                        if request is not None]
                    serviced_at = (min(serviced_requests)
                                   if serviced_requests else None)
                    full_wake_delay = (None if serviced_at is None else
                                       max(0.0, started - serviced_at))
                    self._consume_discovery_wakes(
                        self._capture_discovery_wakes())
                duration = max(0.0, finished - started)
                deadline_miss = (0.0 if start_gap is None else
                                 max(0.0, start_gap - target_interval))
                processing_overrun = max(
                    0.0, duration - target_interval)
                evidence = {
                    "attempt": full_attempt,
                    "wake_epoch_kind": (
                        "full" if full_wake_delay is not None else None),
                    "wake_delay_s": full_wake_delay,
                    "target_interval_s": target_interval,
                    "start_gap_s": start_gap,
                    "duration_s": duration,
                    "deadline_miss_s": deadline_miss,
                    "processing_overrun_s": processing_overrun,
                    **self._maintenance_evidence(
                        self.__dict__.get("_discovery_epoch")),
                }
                self._write_runtime_audit(
                    "discovery-epoch", outcome, "discovery-cadence",
                    evidence)
                if deadline_miss > 0:
                    self._write_runtime_audit(
                        "discovery-deadline-miss", "missed",
                        "discovery-start-late", evidence)

                next_full_at += target_interval
                while next_full_at <= finished:
                    next_full_at += target_interval
                continue

            delay = self._next_discovery_owner_delay(now, next_full_at)
            await self._wait_for_wake_or_stop(stop, delay)

    async def _configured_discovery_loop(self, stop: asyncio.Event) -> None:
        discovery_cfg = getattr(self.cfg, "discovery", None)
        if getattr(discovery_cfg, "wake_enabled", False) is True:
            await self._discovery_owner_loop(stop)
            return
        await self._discovery_loop(stop)

    def _maintenance_evidence(self, epoch: int | None) -> dict:
        worker = getattr(self, "_maintenance_worker", None)
        remaining = dict(
            self.__dict__.get("_maintenance_remainder", None) or {})
        return {
            "epoch": epoch,
            "worker_active_epoch": (
                worker.active_epoch if worker is not None else None),
            "worker_pending_epoch": (
                worker.pending_epoch if worker is not None else None),
            "coalesced_count": (
                worker.coalesced if worker is not None else 0),
            "timeout_count": worker.timeouts if worker is not None else 0,
            # 1A graceful epochs: the done row reports what the soft
            # budget carried over, so telemetry can watch it reach zero
            "remaining": remaining,
            # epoch soft-deadline governor: whether the last completed
            # epoch crossed its deadline, and which phases it shed
            "soft_deadline_hit": bool(
                remaining.get("soft_deadline_hit", False)),
            "phases_skipped": list(
                remaining.get("phases_skipped", None) or []),
            # phase round-robin (knob-gated): which shed-eligible phases
            # this epoch still ran on their turn; absent when the knob
            # is off so the flag-off row keeps its exact shape
            **({"phases_served_rr": list(
                remaining.get("phases_served_rr", None) or [])}
               if "phases_served_rr" in remaining else {}),
            # bounded admission: per-phase skip counters for this epoch
            "admission_skips": dict(getattr(
                self.__dict__.get("_maintenance_phase"), "skips", None)
                or {}),
            # hang-hunt breadcrumb: which phase was running when this
            # row was written, since when, and the last awaited label
            **(self.__dict__["_maintenance_phase"].snapshot()
               if self.__dict__.get("_maintenance_phase") is not None
               else {"phase": None, "phase_age_s": None,
                     "last_label": ""}),
        }

    def _write_runtime_audit(
            self, action: str, decision: str, reason: str,
            evidence: dict) -> None:
        try:
            self.audit.write(
                "runtime", action, decision=decision, reason=reason,
                evidence=evidence)
        except Exception:
            pass

    def _maintenance_lifecycle_event(
            self, kind: str, snapshot: MaintenanceSnapshot) -> None:
        decisions = {
            "maintenance-start": "start",
            "maintenance-done": "complete",
            "maintenance-timeout": "timeout",
            "maintenance-error": "error",
            "maintenance-coalesced": "coalesced",
        }
        try:
            asyncio.get_running_loop().call_soon(
                self._write_runtime_audit,
                kind,
                decisions.get(kind, "observe"),
                "maintenance-worker",
                self._maintenance_evidence(snapshot.epoch),
            )
        except Exception:
            pass

    async def _discovery_loop(self, stop: asyncio.Event) -> None:
        previous_started = None
        attempt = 0
        while not stop.is_set():
            target_interval = float(self.cfg.scan_interval_s)
            started = self._discovery_now()
            start_gap = (None if previous_started is None
                         else max(0.0, started - previous_started))
            previous_started = started
            attempt += 1
            outcome = "complete"
            timeout = max(10.0, float(getattr(
                self.cfg, "scan_timeout_s",
                max(120.0, target_interval * 3))))
            try:
                await asyncio.wait_for(self.scan_cycle(), timeout=timeout)
                if self.headless:
                    g = sum(1 for t in self.ranked if t.verdict == "🟢")
                    self.log(f"📡 scan #{self.scanner.scans}: "
                             f"{len(self.ranked)} on radar, {g} green, "
                             f"{self.scanner.last_scan_s:.0f}s")
            except asyncio.TimeoutError:
                outcome = "timeout"
                self.log(f"⏱ scan timeout after {timeout:.0f}s")
                self._write_runtime_audit(
                    "scan-timeout", "timeout", "scan-cycle",
                    {"timeout_s": timeout})
            except Exception as exc:
                outcome = "error"
                import traceback
                self.log(f"scan error: {exc!r}")
                try:
                    with open(os.path.join(self.cfg.data_dir, "errors.log"),
                              "a", encoding="utf-8") as f:
                        f.write(f"--- {time.strftime('%F %T')}\n")
                        f.write(traceback.format_exc())
                except OSError:
                    pass

            duration = max(0.0, self._discovery_now() - started)
            deadline_miss = (0.0 if start_gap is None else
                             max(0.0, start_gap - target_interval))
            processing_overrun = max(0.0, duration - target_interval)
            evidence = {
                "attempt": attempt,
                "target_interval_s": target_interval,
                "start_gap_s": start_gap,
                "duration_s": duration,
                "deadline_miss_s": deadline_miss,
                "processing_overrun_s": processing_overrun,
                **self._maintenance_evidence(
                    self.__dict__.get("_discovery_epoch")),
            }
            self._write_runtime_audit(
                "discovery-epoch", outcome, "discovery-cadence", evidence)
            if deadline_miss > 0:
                self._write_runtime_audit(
                    "discovery-deadline-miss", "missed",
                    "discovery-start-late", evidence)

            wait = max(5.0, target_interval - duration)
            await self._wait_for_next_discovery(stop, wait)

    async def scan_cycle(self):
        stage_t = self._scan_stage_start("scanner")
        self.ranked = await self.scanner.scan()
        self._record_radar_candles()
        self._scan_stage_done("scanner", stage_t)
        stage_t = self._scan_stage_start("sol-price")
        solp = await S.sol_price()
        self.sol = solp
        self._scan_stage_done("sol-price", stage_t)
        self._publish_radar()
        stage_t = self._scan_stage_start("strategy")
        targets = self._strategy_targets()
        self._prepare_ranked_evidence()
        failed_strategies = await self._run_ranked_strategies(
            targets, solp, second_look=True)
        # W3: generations are consumed only now — after the whole pass
        # ran; an exception above never reaches this line, so nothing
        # advances past an unevaluated observation
        self._mark_strategies_evaluated(targets, failed_strategies)
        self._scan_stage_done("strategy", stage_t)
        snapshot = self._build_maintenance_snapshot(solp)
        await self._offer_maintenance(snapshot)
        self._publish_radar()

    def _prepare_ranked_evidence(self):
        runtime = getattr(self, "category2", None)
        if runtime is not None:
            runtime.prepare_context()
        else:
            from .evidence_context import prepare_social_context
            prepare_social_context(self.scanner, self.trader,
                getattr(self, "kolbook", None), self.audit, self.log)

    async def _run_ranked_strategies(self, targets, solp, *,
                                     second_look: bool) -> set[str]:
        """Consume prepared token evidence; return failed strategy mints.

        Incremental epochs skip the full-pass second-look action. Neither
        path polls or constructs KOL/confluence evidence here.
        """
        failed_strategies: set[str] = set()
        for tok in targets:
            # market-structure phase 1: RECORD accumulation/ignition sightings
            # (spec 2026-07-08) — the shadow ledger scores whether entering on
            # whale accumulation beats the green baseline; nothing trades here
            if tok.phase in ("quiet-accum", "ignition"):
                self.trader.shadow.mark(f"phase-{tok.phase}", tok)
                self.audit.write(
                    "market", "phase",
                    mint=tok.mint,
                    decision="measure",
                    reason=tok.phase,
                    evidence=token_snapshot(tok),
                )
                # accum-confluence (audit 2026-07-24: 39% went 10x): the
                # mooner flag pings, the paper lane measures with money
                self.moonerflag.note_scan(tok)
                if not await self._strategy_call(
                        "accum", tok, self.trader.maybe_accum(tok, solp)):
                    failed_strategies.add(tok.mint)
        for tok in targets:
            if tok.verdict == "🟢":
                self.trader.shadow.mark("green", tok)
                lane = getattr(self, "launchlane", None)
                if lane is not None:
                    # record-only: big-dev-buy launch still standing at 2h+
                    lane.insider_survivor_check(tok)
                if tok.score >= 70 and tok.mint not in self._alerted:
                    self._alerted.add(tok.mint)
                    # age_min is None for book re-promotions with no birth
                    # timestamp — an unknown age must never abort the scan
                    age = (f"{tok.age_min:.0f}m" if tok.age_min is not None
                           else "?")
                    self.alert(f"🟢 {tok.symbol} score {tok.score:.0f} "
                               f"(trend {tok.trend:+.0f}) "
                               f"liq ${tok.liquidity_usd:,.0f} "
                               f"age {age}  {tok.mint}")
                if not await self._strategy_call(
                        "fresh-green", tok,
                        self.trader.maybe_fresh_green(tok, solp)):
                    failed_strategies.add(tok.mint)
                # 4th trigger: re-enter a green coin the memory book already
                # knows (refused-then-cleaned / insider-survivor / confluence
                # stack) — the brain/HBULL/TrumpCoin "saw it early, never
                # re-looked" gap. NO regime gate; safety gates all apply.
                if not await self._strategy_call(
                        "re-look", tok,
                        self.trader.maybe_re_look(tok, solp)):
                    failed_strategies.add(tok.mint)
        for tok in targets:
            if len(tok.inflow_proven) >= self.cfg.copy.min_inflow_proven:
                if tok.mint not in self._inflow_alerted:
                    self._inflow_alerted.add(tok.mint)
                    self.alert(f"🧲 smart inflow: {len(tok.inflow_proven)} "
                               f"proven trader(s) bought {tok.symbol} "
                               f"(${sum(tok.inflow_proven.values()):,.0f})  "
                               f"{tok.mint}")
                if not await self._strategy_call(
                        "smart-inflow", tok,
                        self.trader.maybe_smart_inflow(tok, solp)):
                    failed_strategies.add(tok.mint)
        for tok in targets:
            # whale-FOMO paper lane: big independent money with no smart
            # wallets in sight — pre-filter on the cheap flow fields so the
            # audit trail only carries tokens the lane could plausibly take
            if tok.large_buyers >= 2 and tok.whale_net_sol > 0:
                if not await self._strategy_call(
                        "whale-fomo", tok,
                        self.trader.maybe_whale_fomo(tok, solp)):
                    failed_strategies.add(tok.mint)
        if second_look:
            await self.trader.run_second_look(solp)
        return failed_strategies

    # ---- dashboard

    def render(self):
        self.clamp_position_scroll(
            ui.trade_position_max_rows(console.width, console.height))
        return ui.build(
            console,
            mode="LIVE" if self.trader.executor else "PAPER",
            daemon=None,
            ws_live=(self.ws.connected if self.ws else None),
            pushes=(self.ws.notifications if self.ws else 0),
            sol=self.sol,
            scan_n=self.scanner.scans,
            scan_s=self.scanner.last_scan_s,
            scan_age=None,
            tokens=self.ranked,
            trader=self.trader,
            prices=self.prices,
            feed=list(self.loglines),
            n_wallets=len(self.tracker.wallets),
            n_watch=len(self.watch_wallets) or None,
            db=self.traderdb.counts(),
            roster=self.store.wallets,
            slow_roster=self.store.slow,
            breaker=self.trader.breaker_status(self.sol),
            attach_mode=False,
            charts={"token": (
                (self.ranked[0].symbol,
                 price_values(self.scanner.price_hist.get(self.ranked[0].mint,
                                                          [])))
                if self.ranked else None)},
            page=self.page,
            ledger_closes=self.trader.recent_close_rows(),
            selected_position_mint=self.selected_position_mint(),
            position_scroll=self.position_scroll,
            lanes=lanes_snapshot(self.cfg, self.trader,
                                 self._lane_reasons.get(self.cfg)),
            token_registry=self.scanner.tokens,
            trade_rows=self.trader.recent_trade_rows(),
            launch_pipeline=self.growth_board(),
        )

    async def watch(self, minutes: float | None = None):
        if self.trader.executor is not None:
            report = await self.trader.executor.verify_integrity(self.trader)
            if not report.ok:
                reason = report.reason
                self.log(f"⛔ live startup blocked: {reason}")
                raise RuntimeError(f"live state integrity blocked: {reason}")
            self.log("⚠ LIVE TRADING ARMED only after wallet, book, ledger and "
                     "journal integrity verification")
        stop = asyncio.Event()
        # graceful SIGTERM (./stop.sh, systemd): flush state instead of dying
        try:
            import signal
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
        if self.cfg.tracker.websocket:
            self.ws = WsFeed(self.cfg.rpc_url, self.tracker.enqueue_sig,
                             self.log, self.cfg.tracker.ws_max_subs,
                             name="wallet feed")
            self.poolfeed = WsFeed(self.cfg.rpc_url, self._on_pool_activity,
                                   lambda *_: None,
                                   max_subs=POOL_POSITION_SUBS,
                                   name="pool feed")
            # parallel money-feed lane: a second provider mirrors the wallet
            # and pool subscriptions so one provider's WS flap never costs
            # copy latency or a late exit tick (plan 2026-07-11, key 2)
            mirror_url = getattr(self.cfg, "mirror_ws_url", "") or ""
            if mirror_url:
                from .ws import MirrorFeed
                self.ws = MirrorFeed(self.ws, WsFeed(
                    mirror_url, self.tracker.enqueue_sig, self.log,
                    self.cfg.tracker.ws_max_subs, name="wallet feed (mirror)"))
                self.poolfeed = MirrorFeed(self.poolfeed, WsFeed(
                    mirror_url, self._on_pool_activity, lambda *_: None,
                    max_subs=POOL_POSITION_SUBS,
                    name="pool feed (mirror)"))
            self.tracker.ws = self.ws
            for w in self.tracker.wallets:
                self.ws.want(
                    w, priority=self.tracker.priorities.get(w, 100),
                    generation=self.tracker._wallet_generation.get(w))
            # pool-feed byte governor (tracker.pool_ws_mb_per_day, 0 = off):
            # the last unbudgeted WSS consumer — measured 2026-07-28 at
            # ~3,000 MB/day avg (125 MB/h over 93h, bursts to 839 MB/h)
            # ≈ 60k credits/day. Meters the Helius primary only (MirrorFeed
            # reads pass through).
            pool_budget = float(getattr(self.cfg.tracker,
                                        "pool_ws_mb_per_day", 0) or 0)
            if pool_budget > 0:
                from .feeds import PoolFeedGovernor
                self.poolgov = PoolFeedGovernor(
                    self.poolfeed, pool_budget,
                    os.path.join(self.cfg.data_dir, "pool-wss-spent.json"),
                    self.log)
            self._sync_pool_subs()              # restored positions subscribe now

        # experiment 3 (record-only, verdict 08-11): the AG stamp index
        # seeds its bounded backlog once here, before any loop runs — the
        # per-entry stamp itself only ever drains new bytes
        self.trader.ag.seed()
        # experiment 4 (record-only, verdict = start+7d): dev stamp pair —
        # same bounded-seed pattern over the same adapter file
        self.trader.devintel.seed()
        # x_heat evidence field: last hour of gmgn_x rows so a restart
        # never zeroes the rolling mention window
        self.trader.xheat.seed(self.audit.db_path)

        launchlane = programfeed = None
        if self.cfg.launch.enabled and self.trader.executor is None:
            from .feeds import HeliusMintTape, PumpPortalCreates, SpineShadow
            from .launch import LaunchLane
            launchlane = LaunchLane(self.cfg, self.rpc, self.trader, self.log,
                                    tiers=self.traderdb.tier,
                                    audit=self.audit)
            self.launchlane = launchlane    # scan loop: insider-survivor hook
            # discovery hand-backs: births that raised real money get one
            # radar look after the watch window; X-wave nominations (2+
            # handles on an unknown mint) enter discovery the same way
            self.scanner.launch_recheck = launchlane.recheck_due

            # newborn-gate birth clock: the lane's live create records are
            # the only EXACT birth stamps — pair sources reset pair age to
            # the new pool at graduation (Cowsem 07-30, refused at "0.62
            # min" while 130 min from birth)
            def _launch_birth(mint, _lane=launchlane):
                launch = _lane.launches.get(mint)
                return launch.t0 if launch else None
            self.trader.launch_birth = _launch_birth
            # exp 4: the launch tape outranks TG sheets as the dev source
            self.trader.devintel.launches = launchlane.launches.get
            # launch-taint + pro-buyer stamps read the same live records
            self.trader.launches = launchlane.launches.get
            self.scanner.x_wave = self.kolbook.wave_mints
            self.scanner.x_wave_ack = self.kolbook.wave_ack
            # exp 5 x-first REBUILD (2026-08-14, verdict = start+3d): one
            # fresh KOL call + zero tracked-wallet prints + unknown to the
            # radar -> one forced look; knob 0 keeps the experiment dark.
            # Dedupe/day-cap/meta are durable (kolbook); the boot line
            # below is the deploy proof the wiring is armed.
            # ENDED 2026-09-25 (Category 3 part 0): config.load pins the
            # knob to 0, and the drains below are wired only while it is
            # live — a replayed nomination in data/x-first-log.jsonl can
            # never reach the scanner or stamp a ledger row.
            self.kolbook.x_first_per_day = int(
                getattr(self.cfg.mooner, "x_first_per_day", 0) or 0)
            self.kolbook.wallet_seen = (
                lambda m: m in self.trader._hold_flow)
            if self.kolbook.x_first_per_day > 0:
                self.scanner.x_first = self.kolbook.x_first_mints
                self.trader.x_first = self.kolbook.x_first_state
                self.kolbook.arm_x_first()
                self.log("🧪 " + self.kolbook.x_first_status())
            # x-wave correlates with our own records before nominating:
            # rug-lineage coins shilled on X are refused at the door
            self.kolbook.blocked = self.trader.v2gate.reason
            # AG curated alerts -> radar eyes (Tier 1, user-approved
            # 2026-07-31): nomination only, every gate still judges
            from .agbook import AgNominator
            nominator = AgNominator()
            self.scanner.ag_nominate = nominator.mints
            self.scanner.ag_ack = nominator.ack       # 1B: after the inbox
            # v2 seam #3 (shadow): ears tee into a spine journal when
            # v2.spine_shadow is on; tee() is the plain callback when off
            self.spineshadow = SpineShadow(self.cfg, self.log)
            # streamed tape for radar leaders (radar.tape_stream): trades
            # fan out to a rolling window the enricher scores locally —
            # replaces the gecko pull that serialized the scan (audit B1)
            self.tapewindow = None
            tape_sink = launchlane.on_event
            if bool(getattr(self.cfg.radar, "tape_stream", False)):
                from .tape import TapeWindow
                self.tapewindow = window = TapeWindow()
                self.scanner.enricher.tape_window = window
                launchlane.radar_tape_wants = lambda: self.scanner.tape_wants
                def tape_sink(ev, _ll=launchlane.on_event, _w=window):
                    _ll(ev)
                    if ev.get("kind") == "trade":
                        try:
                            # note_event honors backfill-tagged block time
                            # (WARN-B): replay never stamps arrival time
                            _w.note_event(ev)
                        except Exception:
                            pass
                self.log("🎞 streamed tape on — radar leaders score from "
                         "the live window, gecko is fallback")
            # creates ride PumpPortal's free stream; the Helius program
            # firehose is dead money (26 GB/day ≈ 15M credits/mo at 20/MB).
            # The tape comes back per-mint, governed by a daily byte budget.
            # Extra subs on the SAME socket (pumpportal.* flags): free
            # migrations, plus the tracked-wallet account-trade mirror whose
            # (wallet, sig) pairs dedupe against the Helius wallet WS through
            # the tracker's shared seen-set (research 2026-07-11).
            ppcfg = getattr(self.cfg, "pumpportal", object())
            self.programfeed = programfeed = PumpPortalCreates(
                self.spineshadow.tee(launchlane.on_event, "pumpportal"),
                self.log,
                api_key=getattr(self.cfg, "pumpportal_key", ""),
                migrations=bool(getattr(ppcfg, "migrations", False)),
                account_trades=bool(getattr(ppcfg, "account_trades", False)),
                roster=lambda: set(self.tracker.wallets),
                roster_generation=lambda wallet: (
                    self.tracker._wallet_generation.get(wallet)),
                enqueue_sig=self.tracker.enqueue_sig,
                trade_events_per_day=int(
                    getattr(ppcfg, "trade_events_per_day", 20000)),
                spent_path=os.path.join(self.cfg.data_dir,
                                        "pumpportal-events.json"),
                roster_sync_s=float(getattr(ppcfg, "roster_sync_s", 60)),
                audit=self.audit)          # P3: displaced births are rows
            # foreign-launchpad births -> radar nominations (2026-07-22:
            # EVE/HOOD/poopfart class was invisible — we dropped their
            # free birth notices at the door)
            self.scanner.foreign_births = programfeed.drain_foreign
            # the tape rides launch.tape_rpc_url when set (post-upgrade: the
            # paid key, whose 10M pool absorbs the x5 budget), else key #2 —
            # a pool separate from HTTP reads either way
            tape_sink_teed = self.spineshadow.tee(tape_sink, "helius_tape")
            ration = str(getattr(self.cfg.launch, "tape_ration", "daily"))
            primary = HeliusMintTape(
                getattr(self.cfg.launch, "tape_rpc_url", "")
                or self.cfg.rpc_url_2 or self.cfg.rpc_url,
                tape_sink_teed,
                self.log,
                max_subs=self.cfg.launch.tape_max_subs,
                mb_per_day=self.cfg.launch.tape_mb_per_day,
                spent_path=os.path.join(self.cfg.data_dir,
                                        "tape-spent.json"),
                ration=ration)
            extra_feeds = []
            for i, row in enumerate(
                    getattr(self.cfg.launch, "tape_feeds", None) or []):
                if not isinstance(row, dict) or not row.get("rpc_url"):
                    continue
                label = str(row.get("name") or f"tape{i + 2}")
                extra_feeds.append(HeliusMintTape(
                    row["rpc_url"],
                    tape_sink_teed,
                    self.log,
                    max_subs=int(row.get("max_subs", 70)),
                    mb_per_day=float(row.get("mb_per_day", 600.0)),
                    spent_path=os.path.join(
                        self.cfg.data_dir,
                        str(row.get("spent_file", f"tape-spent-{label}.json"))),
                    ration=ration,
                    name=label))
            if extra_feeds:
                from .feeds import TapeFleet
                self.tapefeed = TapeFleet([primary] + extra_feeds)
                self.log(f"🎞 tape fleet: {1 + len(extra_feeds)} keys, "
                         f"{self.tapefeed.max_subs} sub slots, "
                         f"{primary.mb_per_day + sum(f.mb_per_day for f in extra_feeds):,.0f} MB/day combined")
            else:
                self.tapefeed = primary
            launchlane.tape = self.tapefeed
            self.log("🚀 launch lane armed (paper): watching pump.fun creates")

        # ---- category 1D: durable gap ledger + source-specific reconcilers.
        # RECORDING is always on: gap rows are health truth, written on rare
        # lifecycle events into a file the passive pulse can read. Every
        # recovery LANE stays dark until its own recovery.* flag arms it.
        from .feedgap import FeedGapStore, RecoveryBudget, TapeGapReconciler
        rcfg = getattr(self.cfg, "recovery", None)
        self.gapstore = FeedGapStore(
            os.path.join(self.cfg.data_dir, "feed-gaps.json"),
            say=self.log)
        boot_at = time.time()

        def _gap_event(kind):
            def enqueue(feed_name, shard, _generation, boundary):
                # provider loops never block or await recovery: enqueue a
                # small immutable event and return
                self._gap_events.append(
                    (kind, feed_name, shard, dict(boundary)))
            return enqueue

        def _wire_gap(feed_obj, feed_name=None, shard=None):
            if feed_name is not None:            # WsFeed legs name themselves
                feed_obj.gap_feed = feed_name
                feed_obj.gap_shard = shard
            feed_obj.on_gap_open = _gap_event("open")
            feed_obj.on_gap_reconnected = _gap_event("reconnected")

        def _feed_legs(feed):
            primary = getattr(feed, "_primary", None)
            return [primary, feed._mirror] if primary is not None else [feed]

        if self.ws is not None:
            # 2026-09-09 (1E): an open-but-silent wallet socket opens a
            # wallet-ws gap at the same threshold the pulse alert uses
            # (pulsecheck.wallet_ws_silent_s, 0 = off), so a dead stream
            # gets the same catch-up accounting as a disconnect
            silent_s = float(getattr(
                getattr(self.cfg, "pulsecheck", None),
                "wallet_ws_silent_s", 0) or 0)
            for leg in _feed_legs(self.ws):
                _wire_gap(leg, "wallet-ws", leg.name)
                leg.silent_gap_s = silent_s
        if self.poolfeed is not None:
            for leg in _feed_legs(self.poolfeed):
                _wire_gap(leg, "pool", leg.name)
        if launchlane is not None:
            tape_shards = (self.tapefeed.feeds
                           if hasattr(self.tapefeed, "feeds")
                           else [self.tapefeed])
            for shard_feed in tape_shards:
                _wire_gap(shard_feed.ws)         # already named tape/<shard>
            _wire_gap(programfeed)               # names itself pumpportal
            self.tapefeed.migrate_on_disconnect = bool(
                getattr(rcfg, "tape_migration", False)) \
                if hasattr(self.tapefeed, "migrate_on_disconnect") else False
            if bool(getattr(rcfg, "tape_backfill", False)):
                self.tapereconciler = TapeGapReconciler(
                    self.rpc, self.gapstore,
                    RecoveryBudget(
                        os.path.join(self.cfg.data_dir,
                                     "recovery-tape-spent.json"),
                        int(getattr(rcfg, "tape_rpc_per_day", 0) or 0),
                        say=self.log),
                    tape_sink_teed, self.log,
                    max_pages=int(getattr(rcfg, "max_pages_per_gap", 3) or 3),
                    max_mints=int(getattr(rcfg, "tape_max_mints", 12) or 12),
                    max_gap_age_s=float(
                        getattr(rcfg, "tape_max_gap_age_s", 900) or 900),
                    audit=self.audit)
                self.log("🩹 tape gap backfill armed (critical mints, "
                         f"{self.tapereconciler.budget.per_day}/day budget)")
            # recovered births/migrations enter the SAME durable discovery
            # inbox with pumpportal-backfill:* provenance; every gate judges.
            # P5 (2026-09-10): the hand-off is a durable, bounded spill —
            # appended BEFORE the reconciler marks its gap terminal, acked
            # by the scanner only after the inbox batch is durable, replayed
            # after a crash; a refused append is the reconciler's own
            # audited loss, never a silent displacement
            from .discovery_work import DiscoverySpill
            self._recovered_spill = DiscoverySpill(
                os.path.join(self.cfg.data_dir, "discovery-spill.jsonl"),
                max_rows=int(getattr(rcfg, "spill_max_rows", 5000) or 5000))
            self.scanner.recovered_nominations = self._recovered_spill.drain
            self.scanner.recovered_ack = self._recovered_spill.ack
            if bool(getattr(rcfg, "pump_reconcile", False)):
                from .feedgap import PumpGapReconciler
                self.pumpreconciler = PumpGapReconciler(
                    self.rpc, self.gapstore,
                    RecoveryBudget(
                        os.path.join(self.cfg.data_dir,
                                     "recovery-pump-spent.json"),
                        int(getattr(rcfg, "pump_rpc_per_day", 0) or 0),
                        say=self.log),
                    self._recovered_spill.append,
                    self.log,
                    max_pages=int(getattr(rcfg, "max_pages_per_gap", 3) or 3),
                    max_events=int(getattr(rcfg, "pump_max_events", 40)
                                   or 40),
                    max_gap_age_s=float(
                        getattr(rcfg, "pump_max_gap_age_s", 900) or 900),
                    audit=self.audit)
                self.log("🩹 pump stream reconciliation armed (outage-only, "
                         f"{self.pumpreconciler.budget.per_day}/day budget)")

        async def _dispatch_gap_recovery(gap_id: str, feed_name: str,
                                         wallet_catchup: bool):
            """Route one reconnected gap to its lane. Terminal states are
            earned: a lane that is off marks the truth (partial), never
            recovered."""
            gap = self.gapstore.get(gap_id)
            if gap is None or gap.terminal:
                return
            if feed_name == "wallet-ws":
                since = gap.boundary.get("disconnected_mono")
                if not isinstance(since, (int, float)):
                    self.gapstore.mark_partial(
                        gap.id, reason="no-monotonic-boundary")
                    return
                # re-attack V (2026-09-22, E8): the dispatch's own clock
                # is the instant a cursor commit must be at-or-after to
                # count as replay; every wallet tracked before the drop
                # is behind until then (a commit during the outage walked
                # only what was on chain at that moment)
                dispatched = time.monotonic()
                behind = self.tracker.wallets_behind(float(since), dispatched)
                if wallet_catchup and behind:
                    self.tracker.enqueue_gap_catchup(behind, gap.boundary)
                # recovery is proven by the sweep, not by the reconnect:
                # the watch below marks recovered only once every behind
                # wallet's exact cursor walker has caught up AND their
                # deferred tx-fetch retries have drained
                self._wallet_gap_watch[gap.id] = {
                    "since_mono": float(since), "behind": len(behind),
                    "wallets": tuple(behind), "dispatch_mono": dispatched}
            elif feed_name == "tape":
                if self.tapereconciler is not None:
                    snapshot = self._gap_snapshots.pop(
                        gap.id, None) or self._tape_critical_mints()
                    await self.tapereconciler.recover(gap, snapshot)
                else:
                    self.gapstore.mark_partial(
                        gap.id, reason="tape-backfill-off")
            elif feed_name == "pumpportal":
                if self.pumpreconciler is not None:
                    await self.pumpreconciler.recover(gap)
                else:
                    self.gapstore.mark_partial(
                        gap.id, reason="pump-reconcile-off")
            elif feed_name == "pool":
                # the pool lane never replays history — held mints get a
                # fresh CURRENT mark and quote; the intragap path stays
                # honestly unknown, so this gap is partial by design
                if bool(getattr(rcfg, "held_pool_refresh", False)):
                    refreshed = self._refresh_held_after_pool_gap(gap)
                    self.gapstore.mark_partial(
                        gap.id, reason="current-state-only",
                        rows=refreshed)
                else:
                    self.gapstore.mark_partial(
                        gap.id, reason="held-refresh-off")
            else:
                self.gapstore.mark_partial(gap.id, reason="no-reconciler")

        async def gap_recovery_loop():
            """Consume feed lifecycle events into the durable ledger and
            run each lane's bounded reconciler (category 1D)."""
            wallet_catchup = bool(
                getattr(rcfg, "wallet_reconnect_catchup", False))
            wallet_max_age = float(
                getattr(rcfg, "wallet_max_gap_age_s", 6 * 3600) or 0)
            # boot sweep: obligations inherited from a previous process are
            # resolved honestly — replayed where a lane can, marked where
            # it cannot; never silently dropped, never faked recovered
            for gap in list(self.gapstore.rows()):
                if gap.terminal or gap.started_at >= boot_at:
                    continue
                try:
                    if gap.feed == "wallet-ws":
                        if self.tracker.cursor_store is not None:
                            self.gapstore.mark_partial(
                                gap.id, reason="restart-replay-via-cursors")
                        else:
                            self.gapstore.mark_irrecoverable(
                                gap.id, reason="restart-without-cursors")
                    elif (gap.feed == "tape"
                            and self.tapereconciler is not None):
                        await self.tapereconciler.recover(
                            gap, self._tape_critical_mints())
                    elif (gap.feed == "pumpportal"
                            and self.pumpreconciler is not None):
                        await self.pumpreconciler.recover(gap)
                    elif gap.feed == "pool":
                        # the restart itself reprices the whole book; the
                        # intragap path is honestly unknown either way
                        if bool(getattr(rcfg, "held_pool_refresh", False)):
                            self.gapstore.mark_partial(
                                gap.id, reason="current-state-only",
                                rows=self._refresh_held_after_pool_gap(gap))
                        else:
                            self.gapstore.mark_partial(
                                gap.id, reason="held-refresh-off")
                    else:
                        self.gapstore.mark_partial(
                            gap.id, reason="no-reconciler")
                except Exception:
                    self.gapstore.mark_partial(
                        gap.id, reason="reconciler-error")
            # wallet cursors too old to replay were skipped at track():
            # one aggregated irrecoverable row keeps that span visible
            skipped = list(self.tracker.cursor_restore_skipped)
            if skipped:
                gap = self.gapstore.open_gap(
                    "wallet-ws", "restart", at=boot_at,
                    wallets=len(skipped),
                    oldest_age_s=round(max(age for _w, age in skipped), 1))
                self.gapstore.close_transport(gap.id, at=boot_at)
                self.gapstore.mark_irrecoverable(
                    gap.id, reason="gap-older-than-max-age")
            while not stop.is_set():
                while self._gap_events:
                    kind, feed_name, shard, boundary = \
                        self._gap_events.popleft()
                    try:
                        if kind == "open":
                            gap = self.gapstore.open_gap(
                                feed_name, shard,
                                at=boundary.get("disconnected_at"),
                                **boundary)
                            if feed_name == "tape":
                                # snapshot the critical set AT detection
                                self._gap_snapshots[gap.id] = \
                                    self._tape_critical_mints()
                                while len(self._gap_snapshots) > 50:
                                    self._gap_snapshots.pop(
                                        next(iter(self._gap_snapshots)))
                        else:
                            for gap in self.gapstore.open_gaps(feed_name):
                                if gap.shard != shard:
                                    continue
                                self.gapstore.close_transport(
                                    gap.id,
                                    at=boundary.get("reconnected_at"))
                                await _dispatch_gap_recovery(
                                    gap.id, feed_name, wallet_catchup)
                    except Exception as exc:
                        key = "gap-" + type(exc).__name__
                        if time.time() - self._tick_errs.get(key, 0) > 3600:
                            self._tick_errs[key] = time.time()
                            self.log(f"⚠ gap recovery {type(exc).__name__}:"
                                     f" {exc}")
                # wallet gaps resolve when the exact cursor walkers have
                # swept every wallet that was behind the boundary and the
                # bounded retry lane owes those wallets nothing
                self._sweep_wallet_gap_watch(wallet_max_age)
                # a failed ledger checkpoint retries here (FIX-3): the
                # truth lands on the next tick, not on the next outage
                self.gapstore.flush_if_dirty()
                try:
                    await asyncio.wait_for(stop.wait(), timeout=2.0)
                    return
                except asyncio.TimeoutError:
                    pass

        async def tick_loop():
            """Consume pool-activity triggers: fresh price + exit check in ~2s.

            Positions and fast-tier bags share this lane, because they are the
            same thing — held size with a live exit rule — and the bag half
            was the half being judged on hour-old prices."""
            while not stop.is_set():
                try:
                    mint = await asyncio.wait_for(self.poolq.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                try:
                    await self._pool_tick(mint)
                except Exception as exc:
                    # the 45s sweep backstops a failed tick, but a silent
                    # swallow hid persistent breakage with zero telemetry —
                    # log one line per exception type per hour
                    key = type(exc).__name__
                    last = self._tick_errs.get(key, 0.0)
                    if time.time() - last > 3600:
                        self._tick_errs[key] = time.time()
                        self.log(f"⚠ tick_loop {key}: {exc} "
                                 f"(exits ride the 45s sweep)")

        async def jupiter_priority_loop():
            """Fresh full-book marks plus prioritized amount quotes."""
            if not S.jupiter_lane_configured(DEVELOPER):
                return
            interval = max(0.2, float(
                self.cfg.jupiter.position_price_interval_s))
            while not stop.is_set():
                started = time.monotonic()
                try:
                    await self._jupiter_priority_cycle()
                except Exception as exc:
                    key = "jupiter-" + type(exc).__name__
                    last = self._tick_errs.get(key, 0.0)
                    if time.time() - last > 3600:
                        self._tick_errs[key] = time.time()
                        self.log(f"⚠ jupiter priority loop {type(exc).__name__}: "
                                 f"{exc}")
                wait = max(0.0, interval - (time.monotonic() - started))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass

        async def ui_command_loop():
            self._prime_ui_command_offset()
            while not stop.is_set():
                for command in self.poll_ui_commands():
                    try:
                        await self.handle_ui_command(command)
                    except Exception as exc:
                        # one bad command (or a save() hiccup) must not kill
                        # the operator's manual sell/hold channel forever
                        self.log(f"⚠ ui command failed "
                                 f"({command!r}): {exc}")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    pass

        async def scout_loop():
            every = float(self.cfg.scout.auto_every_min or 0) * 60
            if every <= 0:
                return
            if int(self.cfg.scout.winners_to_sample or 0) <= 0:
                self.log("⚠ scout.winners_to_sample is 0 — winner mining OFF, "
                         "wallet discovery will starve (2026-08-02 incident); "
                         "raise it unless deliberate")
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=every)
                    return
                except asyncio.TimeoutError:
                    pass
                winners = scout_mod.pick_winners(self.scanner.tokens,
                                                 self.cfg.scout)
                seasoned = [t for t in self.ranked
                            if t.pair_address and (t.age_min or 0) > 60]
                hot = [t.pair_address for t in
                       (seasoned or [t for t in self.ranked if t.pair_address])
                       ][: self.cfg.scout.pairs_to_sample]
                try:
                    for w, action, label in await scout_mod.revalidate(
                            self.cfg, self.rpc, self.store,
                            audit=self.audit):
                        if action == "demoted":
                            self.tracker.untrack(w)
                            self.alert(f"🧊 demoted {w}  {label} — "
                                       f"spot un-earned, copies stop")
                        elif action == "strike":
                            self.log(f"⚠️ strike on {w[:6]}… ({label})")
                        else:
                            self.log(f"✅ revalidated {w[:6]}… ({label})")
                except Exception as e:
                    self.log(f"revalidate error: {e!r}")
                try:
                    self.refresh_watch_tier()
                except Exception as e:
                    self.log(f"watch-tier refresh error: {e!r}")
                if not hot and not winners:
                    # an empty tick must only skip DISCOVERY — roster
                    # revalidation above already ran (the old order skipped
                    # both, so a starved feed also froze demotions)
                    continue
                try:
                    before = set(self.store.wallets)
                    before_sensors = set(self.store.sensors)
                    self.log("🔭 auto-scout sweep… winners: " + (", ".join(
                        f"{t.symbol}+{max(t.chg_h1, t.chg_h24):.0f}%"
                        for t in winners) or "none"))
                    lb = None
                    if launchlane is not None and launchlane.winner_buyers:
                        lb = launchlane.winner_buyers[:]
                        launchlane.winner_buyers.clear()
                    await scout_mod.run_scout(self.cfg, self.rpc, hot,
                                              self.store, winners=winners,
                                              launch_buyers=lb,
                                              audit=self.audit)
                    new = set(self.store.wallets) - before
                    sensors = set(self.store.sensors) - set(self.store.wallets)
                    new_sensors = sensors - before_sensors
                    removed_sensors = before_sensors - sensors - set(self.store.wallets)
                    for w in new:
                        self.sensor_wallets.discard(w)
                        self.tracker.track(w, grade_line(self.store.wallets[w]),
                                           priority=0)
                        self.alert(f"🧠 new smart wallet earned tracking: {w}  "
                                   f"{self.store.wallets[w].get('label', '')}")
                    for w in new_sensors:
                        self.sensor_wallets.add(w)
                        self.tracker.track(w, grade_line(self.store.sensors[w]),
                                           priority=50)
                        self.log(f"👁 sensor wallet added (watch only): {w}  "
                                 f"{self.store.sensors[w].get('label', '')}")
                    for w in removed_sensors:
                        if w in self.sensor_wallets:
                            self.sensor_wallets.discard(w)
                            self.tracker.untrack(w)
                    # slow roster sync: adopt_slow_passers ran inside
                    # run_scout; mirror its file truth into the feed + router
                    slow_now = set(self.store.slow) - set(self.store.wallets)
                    for w in slow_now - self.slow_wallets:
                        self.slow_wallets.add(w)
                        self.tracker.track(
                            w, self.store.slow[w].get("label", "slow"),
                            priority=10)
                        self.alert(f"🐢 slow trader joins the slow roster: {w}  "
                                   f"{self.store.slow[w].get('label', '')}")
                    for w in self.slow_wallets - slow_now:
                        self.slow_wallets.discard(w)
                        if w not in self.store.wallets and w not in self.store.sensors:
                            self.tracker.untrack(w)
                    self.refresh_watch_tier()
                    self._roster_housekeeping()
                    if not new:
                        self.log(f"🔭 auto-scout: none passed the bar "
                                 f"({len(self.store.graded)} wallets graded all-time)")
                except Exception as e:
                    self.log(f"scout error: {e!r}")

        async def copy_grade_loop():
            """Category 3 part 4a/4b: every copy_grade_every_min, grade
            every leader from OUR fills in the ledger (a thread: the walk
            reads every ledger generation), keep the grade on its roster
            row, arm the trader's gate, move a failing leader to sensor
            and a demoted sensor that earned its way back to leader. The
            first pass runs at start."""
            from . import copygrade as cg
            every = float(getattr(self.cfg.copy, "copy_grade_every_min", 60)
                          or 0) * 60
            if every <= 0:
                return
            first = True
            while not stop.is_set():
                if not first:
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=every)
                        return
                    except asyncio.TimeoutError:
                        pass
                first = False
                try:
                    rows = await asyncio.to_thread(cg.trade_rows,
                                                   self.cfg.data_dir)
                    demoted = [w for w, r in self.store.roster.rows.items()
                               if r.get("tier") == "sensor" and str(
                                   r.get("reason") or "").startswith(
                                   cg.RULE_PREFIX)]
                    shadow_rows = (await asyncio.to_thread(
                        cg._read_tail, os.path.join(self.cfg.data_dir,
                                                    cg.SHADOW_SCORED_FILE))
                        if demoted else [])
                    out = cg.run_once(self.cfg, self.store, self.trader,
                                      self.tracker, self.sensor_wallets,
                                      say=self.alert, rows=rows,
                                      shadow_rows=shadow_rows)
                    self.log(f"📇 copy-grade: {out['graded']} leaders graded, "
                             f"{out['failing']} failing, "
                             f"{out['small_sample']} small-sample, "
                             f"demoted {len(out['demoted'])}, comebacks "
                             f"{len(out['comebacks'])}, watched "
                             f"{len(out['watched'])}")
                    if out["demoted"] or out["comebacks"]:
                        self._roster_housekeeping()
                except Exception as e:
                    self.log(f"copy-grade error: {e!r}")

        async def bench_loop():
            """B1 (plan-grader-overhaul item 1): re-test the bench on its
            jittered per-wallet cadence. The sweep spends ONLY reval-pool
            spare-key rations under its own persisted daily governor
            (scout.bench_grades_per_day); landings ride record() — pass →
            adoption path, near → watch pool, fail → stays benched. Inert
            unless scout.bench_enabled."""
            if not bool(getattr(self.cfg.scout, "bench_enabled", False)):
                return
            every = 15 * 60         # the per-wallet clocks pace the load;
                                    # this only bounds detection latency
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=every)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    res = await scout_mod.bench_sweep(
                        self.cfg, self.store, progress=self.log,
                        audit=self.audit)
                    if res.get("checked"):
                        self.refresh_watch_tier()
                        self.log(f"🪑 bench sweep: {res['checked']} re-tested "
                                 f"— {res['passed']} comeback(s), "
                                 f"{res['near']} to the watch pool, "
                                 f"{res['failed']} stay benched")
                except Exception as e:
                    self.log(f"bench sweep error: {e!r}")

        async def miner_drip_loop():
            """C4 (plan-grader-overhaul §6): the wallet-miner's collected
            library (data/coin-winners.jsonl) drips through the judge at
            ~2,000-2,500 wallets/day — deduped against graded.json + the
            permanent grade history BEFORE any call, under its OWN
            persisted daily ration (scout.miner_grades_per_day) AND the
            C1 master governor's LOWEST-priority line (sheds first,
            always), on spare keys only. Collection side untouched.
            Inert unless scout.miner_drip."""
            if not bool(getattr(self.cfg.scout, "miner_drip", False)):
                return
            every = 15 * 60     # the rations pace the volume; this only
                                # bounds pickup latency
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=every)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    res = await minerdrip.sweep(
                        self.cfg, self.store, progress=self.log,
                        audit=self.audit)
                    if res.get("checked"):
                        self.log(f"⛏ miner drip: {res['checked']} judged "
                                 f"— {res['passed']} to the adoption "
                                 f"path, {res['near']} to the watch pool, "
                                 f"{res['deduped']} deduped free")
                except Exception as e:
                    self.log(f"miner drip error: {e!r}")

        async def ear_grader_loop():
            """Ear arrivals (GMGN TG / Cielo → v2 Wallet Book) flow into the
            grading queue via the bridge's ear-ungraded export. The ears were
            the widest wallet intake with ZERO judged output (2026-07-14:
            238 grades/day, none via ears) — and more graded wallets is the
            proven lever for the convergence quorum ($1.90/trade vs the
            8-cent single copy). Grade-only: adopt_import_passers adopts
            A-tier passers through the same audited path as imports."""
            scfg = self.cfg.scout
            per_run = int(getattr(scfg, "ear_grade_per_run", 0))
            if per_run <= 0:
                return
            every = max(5.0, float(getattr(scfg,
                                           "ear_grade_every_min", 60))) * 60
            path = os.path.join(self.cfg.data_dir, "v2", "ear-ungraded.txt")
            grade_url = getattr(getattr(self.cfg, "grade", object()),
                                "rpc_url", "") or ""
            alch = getattr(getattr(self.cfg, "alchemy", None),
                           "grader_url", "") or None
            grade_rpc = (Rpc(grade_url, fallback_url=alch) if grade_url
                         else self.rpc)
            try:                    # let the bridge write its first export
                await asyncio.wait_for(stop.wait(), timeout=120)
                return
            except asyncio.TimeoutError:
                pass
            while not stop.is_set():
                try:
                    cands = scout_mod.ear_candidates(
                        path, self.store, scfg.regrade_after_h, per_run)
                    if cands:
                        self.log(f"📡 ear grader: {len(cands)} never-judged "
                                 f"ear wallet(s) — chain grader decides")
                        for w in cands:
                            self.audit.write(
                                "scout", "nomination", wallet=w,
                                decision="grade", reason="tg-ear",
                                evidence={"via": "tg-ear"})
                        stats = await grade_wallets(
                            self, cands, rpc=grade_rpc, via="tg-ear",
                            progress=self.log)
                        if stats["graded"]:
                            self.refresh_watch_tier()
                        self.log(f"📡 ear grader: {stats['graded']} graded, "
                                 f"{stats['passed']} passed the bar")
                except Exception as e:
                    self.log(f"ear grader error: {e!r}")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=every)
                    return
                except asyncio.TimeoutError:
                    pass

        self._maintenance_worker = LatestMaintenanceWorker(
            self._maintenance_cycle,
            timeout_s=float(getattr(self.cfg, "maintenance_timeout_s", 120)),
            on_event=self._maintenance_lifecycle_event,
        )

        async def scan_loop():
            await self._configured_discovery_loop(stop)

        async def key1_meter():
            """Hourly streamed-volume report for the key-1 WSS feeds (wallet +
            pool). These were the only unmetered Helius consumers — the same
            blind spot that let the program firehose cap the first key."""
            feeds_ = [f for f in (self.ws, self.poolfeed) if f is not None]
            last = [f.bytes_in for f in feeds_]
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=3600)
                    return
                except asyncio.TimeoutError:
                    pass
                parts, total = [], 0.0
                for i, f in enumerate(feeds_):
                    mb = (f.bytes_in - last[i]) / 1e6
                    last[i] = f.bytes_in
                    total += mb
                    parts.append(f"{f.name} {mb:,.0f}")
                self.log(f"📊 key1 wss: {' + '.join(parts)} MB this hour "
                         f"(~{total * 20:,.0f} credits if metered)")

        async def own_ws_sync():
            """Seam §5: the Wallet Book's own-WS tier joins the wallet feed
            as watch-only sensors (priority 50). Add-and-remove follows the
            book's export; wallets v1 already tracks are never touched."""
            from .v2gate import OwnWsRoster
            roster = OwnWsRoster(self.cfg)
            if not roster.enabled:
                return
            mine: set[str] = set()
            while not stop.is_set():
                try:
                    want = roster.wallets()
                    ro = self.store.roster
                    for w in want - mine:
                        if w not in self.tracker.priorities:
                            self.tracker.track(w, "v2:own-ws", priority=50)
                            self.sensor_wallets.add(w)
                            mine.add(w)
                            ro.move(w, "own-ws", "own-ws-export",
                                    source="own-ws", by="app")
                    for w in mine - want:
                        self.tracker.untrack(w)
                        self.sensor_wallets.discard(w)
                        mine.discard(w)
                        # the lane lets go: the row retires if it sat in
                        # own-ws; a Store tier keeps its seat (roster.release)
                        ro.release(w, "own-ws", "own-ws-export-dropped")
                    ro.save()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(stop.wait(), timeout=300)
                    return
                except asyncio.TimeoutError:
                    pass

        async def gmgn_wallet_sync():
            """GMGN wallet-trade feed injected as size-blind watch-only votes.

            These wallets join gmgn_watch_wallets only and are deliberately
            not tracker.track()'d when watch_on_helius is false. GMGN does the
            indexing; this reader registers fresh, size-blind votes. A GMGN
            event returns before token resolution or trading, and cross-feed
            dedupe always prefers a later chain-truth event. The collector is
            private_feeds/gmgn_wallet_collect.py; this reader is independently
            gated by tracker.watch_votes_from_gmgn."""
            from contextlib import closing
            import sqlite3
            from .gmgn_vote_feed import (
                VoteFeedHealthState, feed_silence_reason, health_reason)
            from .gmgn_wallet_contract import fresh_timestamp, to_vote
            if not bool(getattr(
                    self.cfg.tracker, "watch_votes_from_gmgn", False)):
                return
            db_path = getattr(self.cfg, "gmgn_wallet_db",
                              "data/private_feeds/gmgn_wallet_trades_prod.db")
            watch_path = (getattr(
                self.cfg.tracker, "gmgn_watch_export", "") or os.path.join(
                    self.cfg.data_dir, "gmgn-watch-wallets.txt"))
            health_path = getattr(
                self.cfg, "gmgn_wallet_health",
                "data/private_feeds/gmgn-wallet-health.json")
            fresh_s = 120.0
            last_rowid = None
            feed_health = VoteFeedHealthState()
            last_feed_event_at = time.time()
            feed_silent = False
            from .watchmembership import (
                replace_membership, wallet_row_is_registered)
            while not stop.is_set():
                try:
                    try:
                        with open(watch_path, encoding="utf-8") as fh:
                            ordered = [w.strip() for w in fh if len(w.strip()) > 30]
                    except OSError:
                        ordered = []
                    replace_membership(self.gmgn_watch_wallets, ordered)
                    problem = health_reason(
                        health_path, ordered, now=time.time(), stale_s=900)
                    if problem is not None:
                        alert = feed_health.pause(problem)
                        if alert is not None:
                            self.alert(alert)
                        try:
                            await asyncio.wait_for(stop.wait(), timeout=4)
                            return
                        except asyncio.TimeoutError:
                            continue
                    with closing(sqlite3.connect(
                            f"file:{db_path}?mode=ro", uri=True,
                            timeout=5)) as conn:
                        if last_rowid is None:
                            row = conn.execute(
                                "select max(rowid) from wallet_trades").fetchone()
                            last_rowid = (row[0] or 0)  # skip history on startup
                        schema = {
                            row[1] for row in conn.execute(
                                "PRAGMA table_info(wallet_trades)")
                        }
                        cols = (
                            "rowid", "tx_hash", "wallet", "event_type",
                            "token_address", "token_symbol", "token_amount",
                            "quote_amount", "timestamp", "quote_address",
                            "raw_json",
                        )
                        select_cols = [
                            "rowid",
                            ("COALESCE(upstream_tx_hash, tx_hash) AS tx_hash"
                             if "upstream_tx_hash" in schema else "tx_hash"),
                            "wallet", "event_type",
                            "token_address", "token_symbol", "token_amount",
                            "quote_amount", "timestamp",
                            "quote_address" if "quote_address" in schema
                            else "NULL AS quote_address",
                            "raw_json" if "raw_json" in schema
                            else "NULL AS raw_json",
                        ]
                        rows = conn.execute(
                            f"select {', '.join(select_cols)} "
                            "from wallet_trades where rowid>? "
                            "order by rowid limit 500",
                            (last_rowid,)).fetchall()
                    now = time.time()
                    # Do not claim recovery merely because the collector's
                    # health JSON is green. A prior reader error clears only
                    # after this process successfully opens and queries the DB.
                    alert = feed_health.recovered()
                    if alert is not None:
                        self.alert(alert)
                        last_feed_event_at = now
                    if rows:
                        if feed_silent:
                            self.alert("🟩 GMGN watch votes RECOVERED: trade feed moving")
                            self.audit.write(
                                "runtime", "gmgn-watch-feed",
                                decision="healthy", reason="events-resumed")
                        last_feed_event_at = now
                        feed_silent = False
                    else:
                        silence = feed_silence_reason(
                            last_event_at=last_feed_event_at, now=now,
                            silent_s=900.0)
                        if silence is not None and not feed_silent:
                            self.alert(f"🟥 GMGN watch feed WARNING: {silence}")
                            self.audit.write(
                                "runtime", "gmgn-watch-feed",
                                decision="unhealthy", reason=silence)
                        feed_silent = silence is not None
                    for values in rows:
                        row = dict(zip(cols, values))
                        last_rowid = row["rowid"]
                        if not wallet_row_is_registered(
                                row, self.gmgn_watch_wallets):
                            continue
                        sig = row["tx_hash"]
                        wallet = row["wallet"]
                        mint = row["token_address"]
                        sym = row["token_symbol"]
                        tamt = row["token_amount"]
                        ts = fresh_timestamp(
                            row["timestamp"], now=now, max_age_s=fresh_s)
                        if not (sig and mint and ts):
                            continue
                        vote = to_vote(row)
                        if vote is None:
                            continue
                        ev = WalletEvent(
                            wallet=wallet, side=str(vote["side"]), mint=mint,
                            token_amount=0.0, sol_amount=0.0, sig=sig,
                            ts=float(ts), symbol=(sym or "?"),
                            source="gmgn_feed",
                            source_lag_s=max(0.0, now - float(ts)),
                        )
                        await self.on_event(ev)
                except asyncio.TimeoutError:
                    pass
                except Exception as exc:
                    alert = feed_health.pause(
                        f"reader error {type(exc).__name__}")
                    if alert is not None:
                        self.alert(alert)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=4)
                    return
                except asyncio.TimeoutError:
                    pass

        async def manual_sync():
            """Operator-pinned copy wallets (data/manual-wallets.json) join the
            feed at priority 0, copy-enabled (NOT sensors), hot-reloaded ~15s via
            run.py wallet-add / wallet-remove. Scout-immune: they never enter
            store.wallets, so the scout's revalidate/cap never evicts them."""
            from .manual_wallets import ManualWalletRoster
            roster = ManualWalletRoster(self.cfg)
            mine: set[str] = set()
            while not stop.is_set():
                try:
                    want = roster.wallets()
                    ro = self.store.roster
                    for w in want - mine:
                        if w not in self.tracker.priorities:
                            self.tracker.track(w, "manual", priority=0)
                        mine.add(w)
                        ro.move(w, "leader", "manual-wallet", source="manual",
                                by="app")
                    for w in mine - want:
                        # only drop what we added and the scout/config don't own
                        if (w not in self.store.wallets
                                and w not in (self.cfg.tracked_wallets or [])):
                            self.tracker.untrack(w)
                            if (ro.get(w) or {}).get("by") == "app":
                                ro.move(w, "retired", "manual-removed",
                                        by="app")
                        mine.discard(w)
                    ro.save()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(stop.wait(), timeout=15)
                    return
                except asyncio.TimeoutError:
                    pass

        async def wallet_wss_governor():
            """Daily byte budget for the wallet feed — the tape governor's
            twin (measured 2026-07-07: ungoverned wallet WSS was ~2/3 of the
            paid key's burn). Over budget: sensor-tier subs (priority >= 50)
            shed; the earned roster and positions keep streaming. UTC
            midnight re-arms. tracker.ws_mb_per_day 0/absent = off."""
            budget = float(getattr(self.cfg.tracker, "ws_mb_per_day", 0) or 0)
            if budget <= 0:
                return
            spent_path = os.path.join(self.cfg.data_dir, "wallet-wss-spent.json")

            def _carry(d):
                """Day spend survives restarts (2026-07-07 burn incident)."""
                try:
                    with open(spent_path, encoding="utf-8") as fh:
                        row = json.load(fh)
                    return float(row["mb"]) if int(row.get("day", -1)) == d else 0.0
                except (OSError, ValueError, KeyError):
                    return 0.0

            day, start, shed = None, 0, False
            carry = 0.0
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=300)
                    return
                except asyncio.TimeoutError:
                    pass
                d = time.gmtime().tm_yday
                if d != day:
                    day, start = d, self.ws.bytes_in
                    carry = _carry(d)
                    if shed:
                        shed = False
                        for w, pr in self.tracker.priorities.items():
                            if pr >= 50:
                                self.ws.want(
                                    w, priority=pr,
                                    generation=(
                                        self.tracker._wallet_generation.get(w)))
                        self.log("☀ wallet feed budget reset — sensor tier "
                                 "resubscribed")
                spent = carry + (self.ws.bytes_in - start) / 1e6
                try:
                    tmp = spent_path + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as fh:
                        json.dump({"day": day, "mb": round(spent, 2)}, fh)
                    os.replace(tmp, spent_path)
                except OSError:
                    pass
                if not shed and spent >= budget:
                    shed = True
                    dropped = 0
                    for w, pr in list(self.tracker.priorities.items()):
                        if pr >= 50:
                            self.ws.unwant(w)
                            dropped += 1
                    self.log(f"🌧 wallet feed budget ({budget:.0f} MB/day) "
                             f"spent — shed {dropped} sensor wallets until "
                             f"UTC midnight")

        # Both scouting and GMGN safety lookups use the full launch index.
        # Finish its cold read before either consumer starts; subsequent
        # lookups drain only new rows on the owning event-loop thread.
        from . import gmgn_cache, insider
        if (getattr(self.cfg.scout, "insider_screen_enabled", True)
                or gmgn_cache.ENABLED or gmgn_cache.AG_BAD_FRAC > 0):
            index_started = time.monotonic()
            index = await asyncio.to_thread(
                insider.load_launch_index, self.cfg.data_dir)
            self.log(f"Launch index ready: {len(index)} mints in "
                     f"{time.monotonic() - index_started:.2f}s")

        tasks = [asyncio.create_task(scan_loop()),
                 asyncio.create_task(self._maintenance_worker.run(stop)),
                 asyncio.create_task(self._maintenance_clock_loop(stop)),
                 asyncio.create_task(self.tracker.run(stop)),
                 asyncio.create_task(scout_loop()),
                 asyncio.create_task(ear_grader_loop()),
                 asyncio.create_task(bench_loop()),
                 asyncio.create_task(copy_grade_loop()),
                 asyncio.create_task(miner_drip_loop()),
                 asyncio.create_task(tick_loop()),
                 asyncio.create_task(jupiter_priority_loop()),
                 asyncio.create_task(ui_command_loop())]
        category2 = getattr(self, "category2", None)
        if category2 is not None:
            # category 2 lifecycle (2J): starts with the workers above and
            # is cancelled by the same shutdown finally — enrichment
            # latency lives on this task, never on the scan task
            tasks.append(asyncio.create_task(category2.run(stop)))
        if self.trader.executor is not None:
            tasks.append(asyncio.create_task(live_recovery_loop(
                self.trader.executor, self.trader, stop, self.log)))
        # position warden (warden.enabled + alchemy.warden_url): re-verifies
        # authorities/t22/top10 on HELD coins — entry safety is a snapshot.
        # The "has positions" gate lives inside its loop (budget guard), so
        # positions opened after startup are still warded.
        from .positionwarden import PositionWarden
        warden = PositionWarden(self.cfg, self.trader, self.log,
                                audit=self.audit)
        if warden.should_run:
            tasks.append(asyncio.create_task(warden.run(stop)))
            self.log(f"🛡 position warden on — held-coin safety re-checks "
                     f"every {warden.interval_s:.0f}s on the warden key")
        if self.ws is not None:
            tasks.append(asyncio.create_task(self.ws.run(stop)))
            tasks.append(asyncio.create_task(key1_meter()))
            tasks.append(asyncio.create_task(wallet_wss_governor()))
            tasks.append(asyncio.create_task(own_ws_sync()))
            tasks.append(asyncio.create_task(manual_sync()))
        if bool(getattr(self.cfg.tracker, "watch_votes_from_gmgn", False)):
            tasks.append(asyncio.create_task(gmgn_wallet_sync()))
        async def pool_wss_governor():
            """Re-judge the pool-feed budget between position events —
            _sync_pool_subs only runs on open/close/restore, but the byte
            spend accrues continuously while subscribed."""
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=60)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    self._sync_pool_subs()
                except Exception:
                    pass

        if self.poolfeed is not None:
            tasks.append(asyncio.create_task(self.poolfeed.run(stop)))
            if self.poolgov is not None:
                tasks.append(asyncio.create_task(pool_wss_governor()))
        tasks.append(asyncio.create_task(gap_recovery_loop()))
        if launchlane is not None:
            tasks.append(asyncio.create_task(launchlane.run(stop)))
            tasks.append(asyncio.create_task(programfeed.run(stop)))
            tasks.append(asyncio.create_task(self.tapefeed.run(stop)))
        self._start_price_candles()

        async def candle_loop():
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=15.0)
                    return
                except asyncio.TimeoutError:
                    pass
                self._flush_price_candles()

        if self.price_candles is not None:
            tasks.append(asyncio.create_task(candle_loop()))
        deadline = time.time() + minutes * 60 if minutes else None
        try:
            if self.headless:
                while not stop.is_set():
                    if deadline and time.time() >= deadline:
                        break
                    await asyncio.sleep(1)
            else:
                from rich.live import Live
                sell_pending = False
                with _TopKeyboard() as keys, Live(
                        self.render(), console=console, screen=True,
                        refresh_per_second=2) as live:
                    keys.enable_mouse()
                    while not stop.is_set():
                        if deadline and time.time() >= deadline:
                            break
                        key = keys.read_key()
                        while key:
                            if _is_arrow(key):
                                self.page, _q = _top_page_after_key(
                                    self.page, key)
                                sell_pending = False
                                key = keys.read_key()
                                continue
                            max_pos_rows = ui.trade_position_max_rows(
                                console.width, console.height)
                            action, handled = _trade_mouse_action_after_key(
                                self.page, key, console.width,
                                console.height, len(self.trader.positions),
                                position_scroll=self.position_scroll,
                                panel_width=console.width
                                - ui.trade_lanes_width(console.width))
                            if handled:
                                sell_pending = False
                            else:
                                wheel = _mouse_wheel_delta(key)
                                if (ui.page_key(self.page) == "trade"
                                        and wheel is not None):
                                    self.move_position_cursor(-wheel)
                                    self.clamp_position_scroll(max_pos_rows)
                                    action, handled = None, True
                                else:
                                    action, sell_pending, handled = (
                                        _watch_trade_action_after_key(
                                            self.page, sell_pending, key))
                            if handled:
                                if action:
                                    kind, value, label = action
                                    if kind == "buy":
                                        await self.manual_buy_top()
                                    elif kind == "hold":
                                        self.toggle_hold(
                                            self.selected_position_mint())
                                    elif kind == "sell":
                                        await self.manual_sell_selected(
                                            value, label)
                                    elif kind == "select":
                                        self.select_position_index(value)
                                        self.clamp_position_scroll(max_pos_rows)
                            else:
                                # Non-arrow page keys: s/d/e and 1-5.
                                old_page = self.page
                                self.page, quit_viewer = _top_page_after_key(
                                    self.page, key)
                                if self.page != old_page:
                                    sell_pending = False
                                if quit_viewer:
                                    stop.set()
                                    break
                            key = keys.read_key()
                        live.update(self.render())
                        await asyncio.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            for t in tasks:
                t.cancel()
            for t in self._jupiter_tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self._jupiter_tasks:
                await asyncio.gather(*self._jupiter_tasks,
                                     return_exceptions=True)
            S.set_price_observer(None)
            self.trader.price_observer = None
            self._persist_shutdown_state()


# ------------------------------------------------------------------ commands

async def cmd_scan(app: App):
    if daemon_pid(app.cfg.data_dir):
        app.make_passive()
    await app.scan_cycle()
    console.print(ui.radar_table(app.ranked, wide=console.width >= ui.WIDE_AT,
                                 max_rows=15, width=console.width))
    console.print(f"[dim]{len(app.scanner.tokens)} tokens tracked · "
                  f"scan {app.scanner.last_scan_s:.1f}s · "
                  f"api errors {HTTP.errors or 'none'}[/]")


class _PassiveTraderCache:
    """Rebuild the read-only Trader only when its files change on disk.

    cmd_top used to construct a fresh Trader on every render tick AND up to
    three more per keypress — each one a full parse of trader_state.json
    (2.1 MB, ~20 ms measured 2026-07-11) plus ghost state.  The daemon owns
    those files; between writes the parsed object cannot differ, so a
    (mtime_ns, size) stamp over the state files is an exact invalidator.
    """

    _FILES = ("trader_state.json", "ghost_state.json")

    def __init__(self, cfg, data_dir: str):
        self.cfg = cfg
        self.data_dir = data_dir
        self._stamp: tuple | None = None
        self._trader = None

    def _current_stamp(self) -> tuple:
        stamp = []
        for name in self._FILES:
            try:
                st = os.stat(os.path.join(self.data_dir, name))
                stamp.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamp.append(None)
        return tuple(stamp)

    def get(self):
        stamp = self._current_stamp()
        if self._trader is None or stamp != self._stamp:
            from .trader import Trader
            self._trader = Trader(self.cfg, self.data_dir, persist=False)
            self._stamp = stamp
        return self._trader


_launches_cache: dict = {}


async def cmd_top(app: App):
    """Read-only live dashboard attached to the running watch daemon.

    Renders from the daemon's published files (radar.json, watch.log, trader
    state) — no engine, no writes, safe to run alongside it. Ctrl-C detaches;
    the daemon doesn't notice.
    """
    from rich.live import Live

    data = app.cfg.data_dir
    trader_cache = _PassiveTraderCache(app.cfg, data)
    health_monitor = ServiceHealthMonitor()

    class _StoreCache:
        """Store() re-parses graded.json (4.5k wallets) — reload only when
        a roster file actually changes, not once per rendered frame."""

        def __init__(self):
            self.store = None
            self.stamp = None

        def get(self):
            s = self.store or scout_mod.Store(data)
            stamp = tuple(_safe_mtime(p) for p in
                          (s.path, s.slow_path, s.graded_path,
                           s.sensors_path))
            if self.store is None or stamp != self.stamp:
                self.store = scout_mod.Store(data)
                self.stamp = stamp
            return self.store

    def _safe_mtime(p):
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0.0

    _store_cache = _StoreCache()

    # header `watch N` = the watch tier the daemon actually streams — its
    # own export (watch-tier.json, written at every daemon start). mtime-
    # cached like the store; unreadable file renders as absence, never 0.
    _watch_cache: dict = {}

    def watch_tier_count() -> int | None:
        p = os.path.join(data, "watch-tier.json")
        m = _safe_mtime(p)
        if not m:
            return None
        if _watch_cache.get("m") != m:
            try:
                with open(p, encoding="utf-8") as fh:
                    _watch_cache["n"] = len(json.load(fh)["watch"]) or None
            except Exception:
                _watch_cache["n"] = None
            _watch_cache["m"] = m
        return _watch_cache.get("n")

    logpath = os.path.join(data, "watch.log")
    prices: dict[str, float] = {}
    solp = 0.0
    last_px = 0.0
    diag_cache = diag_mod.DiagnosticProbeCache()
    diag_force = False
    lane_reasons = _LaneReasonCache()
    feed_scroll = 0
    trades_scroll = 0
    memehound_scroll = 0
    wallets_scroll = 0
    service_scroll = 0
    position_cursor = 0
    position_scroll = 0
    # Page-3 selection spans positions and bags in one shared viewport.
    book_cursor = 0
    book_scroll = 0
    # page-2 coin search: the viewer stays passive — lookups and money
    # orders go out on ui_commands.jsonl, the daemon answers on
    # ui_replies.jsonl and this state renders whatever came back
    search = {"active": False, "text": "", "status": "", "card": None,
              "pending": ""}
    replies_path = os.path.join(data, UI_REPLIES_FILE)
    try:
        replies_offset = os.path.getsize(replies_path)
    except OSError:
        replies_offset = 0

    def poll_replies():
        nonlocal replies_offset
        try:
            size = os.path.getsize(replies_path)
        except OSError:
            return
        if size == replies_offset:
            return
        if size < replies_offset:      # rotated underneath us
            replies_offset = 0
        try:
            with open(replies_path, encoding="utf-8") as f:
                f.seek(replies_offset)
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if (not isinstance(row, dict)
                            or row.get("mint") != search["pending"]):
                        continue
                    if row.get("kind") == "card":
                        search["card"] = row
                        if str(search["status"]).startswith("asking"):
                            search["status"] = ""
                    elif row.get("kind") in ("buy_reply", "sell_reply",
                                             "hold_reply"):
                        # fills and refusals land on the page-2 status
                        # line verbatim — the owner sees the outcome
                        # without hunting watch.log
                        search["status"] = str(row.get("msg") or "")
                replies_offset = f.tell()
        except OSError:
            pass

    def local_card(mint: str) -> dict:
        """File-truth fallback card — what the viewer can see without the
        daemon: the radar row, the open book and the ledger. Stamps stay
        absent and render as dots."""
        t = trader_cache.get()
        ranked, _meta = load_radar(os.path.join(data, RADAR_FILE))
        tok = next((tk for tk in ranked
                    if getattr(tk, "mint", "") == mint), None)
        pos = t.positions.get(mint)
        card: dict = {
            "kind": "card", "mint": mint,
            "symbol": (getattr(tok, "symbol", "") or "")
            or (getattr(pos, "symbol", "") or "")
            or next((str(r.get("symbol") or "") for r in ledger_closes(t)
                     if r.get("mint") == mint), "") or mint[:6],
            "held": pos is not None,
            "bag": mint in (getattr(t, "micro_bags", None) or {}),
        }
        if tok is not None:
            card["price"] = tok.price_usd or None
            card["mcap"] = tok.market_cap_usd or tok.fdv or None
            card["liq"] = tok.liquidity_usd or None
        elif pos is not None and prices.get(mint):
            card["price"] = prices.get(mint)
        if pos is not None:
            card["pos"] = {"sol": float(getattr(pos, "sol_in", 0.0) or 0.0),
                           "entry": float(pos.entry_price or 0.0),
                           "reason": str(pos.reason or "")}
        closes = [r for r in ledger_closes(t) if r.get("mint") == mint]
        net = 0.0
        for r in closes:
            try:
                net += float(r.get("pnl_usd") or 0.0)
            except (TypeError, ValueError):
                pass
        card.update(opens=0, closes=len(closes),
                    pnl=(net if closes else None))
        return card

    def submit_search():
        text = search["text"].strip()
        search["active"] = False
        if not text:
            return
        kind, payload = _parse_search_submit(text)
        if kind == "error":
            search["status"] = str(payload)
            return
        t = trader_cache.get()
        if kind in ("sell", "hold"):
            # the exits resolve against the open book only, then ride the
            # same ui_commands channel the page-1 keys always used
            query = payload["query"] if kind == "sell" else payload
            mint, sym, err = _match_held_position(
                query, t.positions,
                t.micro_bags if kind == "sell" else None)
            if err:
                search["status"] = err
                return
            if not daemon_alive():
                search["status"] = "daemon down — nobody to take the order"
                return
            search["pending"] = mint
            if kind == "hold":
                append_ui_command(data, {"kind": "hold", "mint": mint})
                search["status"] = (f"sent: hold {sym} — waiting on "
                                    f"the daemon")
            else:
                append_ui_command(data, {"kind": "sell", "mint": mint,
                                         "fraction": payload["fraction"],
                                         "label": payload["label"]})
                search["status"] = (f"sent: sell {payload['label']}% {sym}"
                                    f" — waiting on the daemon")
            return
        ranked, _meta = load_radar(os.path.join(data, RADAR_FILE))
        query = payload["query"] if kind == "buy" else payload
        matches = _search_matches(query, ranked, t.positions,
                                  ledger_closes(t))
        if not matches:
            search["status"] = (f"nothing called {query} in radar, book "
                                f"or ledger — paste the mint")
            return
        if len(matches) > 1:
            search["status"] = (" or ".join(
                f"{sym} {m[:4]}…{m[-4:]}" for m, sym in matches[:4])
                + " — paste the mint")
            return
        mint, sym = matches[0]
        search["pending"] = mint
        if kind == "buy":
            if not daemon_alive():
                search["status"] = "daemon down — nobody to take the order"
                return
            cmd = {"kind": "buy_mint", "mint": mint,
                   "force": payload["force"]}
            if payload["sol"] is not None:
                cmd["sol"] = payload["sol"]
            append_ui_command(data, cmd)
            search["status"] = f"sent: buy {sym} — waiting on the daemon"
            return
        search["card"] = local_card(mint)
        if daemon_alive():
            append_ui_command(data, {"kind": "card", "mint": mint})
            search["status"] = "asking the daemon for stamps"
        else:
            search["status"] = "daemon down — file numbers only"

    async def refresh_prices():
        """Prime/read mark prices for open positions in the passive viewer."""
        nonlocal solp, last_px
        try:
            solp = await S.sol_price()
        except Exception:
            pass
        mints = list(trader_cache.get().positions)
        if mints:
            try:
                prices.update(await S.jup_prices(mints))
            except Exception:
                pass
        last_px = time.time()

    def daemon_alive() -> bool:
        return daemon_pid(data) is not None

    def selected_mint_for(trader) -> str | None:
        nonlocal position_cursor, position_scroll
        mints = [pos.mint for pos in ui.ordered_positions_by_pnl(
            trader.positions, prices)]
        if not mints:
            position_cursor = 0
            position_scroll = 0
            return None
        position_cursor %= len(mints)
        max_rows = ui.trade_position_max_rows(console.width, console.height)
        position_scroll = max(
            0, min(position_scroll, max(0, len(mints) - max_rows)))
        if position_cursor < position_scroll:
            position_scroll = position_cursor
        elif position_cursor >= position_scroll + max_rows:
            position_scroll = position_cursor - max_rows + 1
        return mints[position_cursor]

    def book_mints(t) -> list[str]:
        return [ui._row_mint(row) for row in ui.book_holding_rows(t, prices)]

    def book_state_for(t) -> str | None:
        """Selected mint in the one positions-plus-bags viewport."""
        nonlocal book_cursor, book_scroll
        mints = book_mints(t)
        if not mints:
            book_cursor = 0
            book_scroll = 0
            return None
        book_cursor = max(0, min(book_cursor, len(mints) - 1))
        n_positions = len(getattr(t, "positions", {}) or {})
        n_bags = len(ui.micro_bag_rows(t, prices))
        max_rows = ui.book_holdings_max_rows(
            console.height, has_positions=bool(n_positions),
            has_bags=bool(n_bags), search_line=True,
            card=bool(search.get("card")),
            card_status=bool(search.get("card") and search.get("status")))
        book_scroll = max(0, min(book_scroll,
                                 max(0, len(mints) - max_rows)))
        if book_cursor < book_scroll:
            book_scroll = book_cursor
        elif book_cursor >= book_scroll + max_rows:
            book_scroll = book_cursor - max_rows + 1
        return mints[book_cursor]

    # ledger closes only change when the ledger file does — cache the parsed
    # rows on its (mtime_ns, size) instead of re-reading ~1 MB every tick
    # (~12 ms measured 2026-07-11)
    ledger_unset = object()
    ledger_stamp: object = ledger_unset
    ledger_rows: list[dict] = []

    trade_rows_cache: list[dict] = []

    def ledger_closes(t) -> list[dict]:
        nonlocal ledger_stamp, ledger_rows, trade_rows_cache
        from .trader import LEDGER
        try:
            st = os.stat(os.path.join(data, LEDGER))
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        if stamp != ledger_stamp:
            ledger_rows = t.recent_close_rows()
            trade_rows_cache = t.recent_trade_rows()
            ledger_stamp = stamp
        return ledger_rows

    def launch_pipeline_rows() -> list[dict]:
        try:
            path = os.path.join(data, LAUNCHES_LIVE_FILE)
            st = os.stat(path)
            key = (st.st_mtime, st.st_size)
            if _launches_cache.get("key") == key:
                return _launches_cache["rows"]
            with open(path, encoding="utf-8") as f:
                rows = (json.load(f) or {}).get("rows", []) or []
            _launches_cache["key"], _launches_cache["rows"] = key, rows
            return rows
        except (OSError, ValueError):
            return []

    def render():
        poll_replies()
        health = health_monitor.get()
        if ui.page_key(app.page) == "pulse":
            from .pulse import build_pulse     # passive page: files only
            return build_pulse(data, app.cfg, height=console.height,
                               health=health, service_scroll=service_scroll,
                               discovery_rows=diag_mod
                               .discovery_health_rows(app.cfg))
        t = trader_cache.get()                 # reparsed only when files change
        selected_mint = selected_mint_for(t)
        # The book page owns one cursor across positions and bags.
        on_book = ui.page_key(app.page) == "book"
        book_mint = book_state_for(t) if on_book else None
        ranked, meta = load_radar(os.path.join(data, RADAR_FILE))
        try:
            tail_n = _top_tail_line_count(app.page, feed_scroll,
                                          trades_scroll,
                                          memehound_scroll)
            tail = tail_file_lines(logpath, tail_n)
        except OSError:
            tail = []
        diagnostics = diag_mod.passive_snapshot(
            app.cfg, app, meta, active_rows=diag_cache.rows,
            active_at=diag_cache.at)
        _attach_store = _store_cache.get()     # fast + slow rosters, mtime-cached
        return ui.build(
            console,
            mode=None,
            daemon=daemon_alive(),
            ws_live=None,
            pushes=0,
            sol=solp,
            scan_n=meta.get("scans", 0),
            scan_s=meta.get("scan_s", 0.0),
            scan_age=(time.time() - meta["t"]) if meta.get("t") else None,
            tokens=ranked,
            trader=t,
            prices=prices,
            feed=tail,
            n_wallets=len(app.tracker.wallets),
            n_watch=watch_tier_count(),
            db=app.traderdb.counts(),
            roster=_attach_store.wallets,
            slow_roster=_attach_store.slow,
            diagnostics=diagnostics,
            breaker=t.breaker_status(solp),
            attach_mode=True,
            charts={"token": tuple(meta["top_series"])
                    if meta.get("top_series") else None},
            page=app.page,
            feed_scroll=feed_scroll,
            trades_scroll=trades_scroll,
            memehound_scroll=memehound_scroll,
            wallets_scroll=wallets_scroll,
            ledger_closes=ledger_closes(t),
            selected_position_mint=selected_mint,
            position_scroll=position_scroll,
            lanes=lanes_snapshot(app.cfg, t, lane_reasons.get(app.cfg)),
            trade_rows=trade_rows_cache,
            launch_pipeline=launch_pipeline_rows(),
            search=search,
            book_selected_mint=book_mint,
            book_scroll=book_scroll,
            health=health,
        )

    await refresh_prices()
    # Self-reload (viewer only — the watch daemon has no counterpart to
    # this): poll our own source mtimes; on a settled change, or on the
    # `r` key, unwind the terminal contexts and re-exec in place.
    reload_watch = selfreload.SourceWatcher()
    if selfreload.generation():
        console.print(f"[dim]viewer reloaded — generation "
                      f"{selfreload.generation()}, pid {os.getpid()}[/dim]")
    while True:
        try:
            with _TopKeyboard() as keys, Live(render(), console=console,
                                              screen=True,
                                              refresh_per_second=TOP_REFRESH_PER_SECOND) as live:
                keys.enable_mouse()
                running = True
                while True:
                    diag_force = False
                    key = keys.read_key()
                    while key:
                        if _is_arrow(key):
                            # Navigation wins over every page-local state,
                            # including an active book command line.
                            old_page = app.page
                            app.page, _q = _top_page_after_key(app.page, key)
                            if app.page != old_page:
                                feed_scroll = trades_scroll = 0
                                memehound_scroll = wallets_scroll = 0
                                search.update(active=False, text="", status="",
                                              card=None, pending="")
                            key = keys.read_key()
                            continue
                        pk = ui.page_key(app.page)
                        if pk == "book" and search.get("active"):
                            if key == "\x1b":
                                search.update(active=False, text="")
                            elif key in ("\r", "\n"):
                                submit_search()
                            elif key in ("\x7f", "\x08"):
                                search["text"] = search["text"][:-1]
                            elif len(key) == 1 and key.isprintable():
                                if len(search["text"]) < 64:
                                    search["text"] += key
                            key = keys.read_key()
                            continue
                        if pk == "book" and key == "/":
                            search.update(active=True, text="", status="")
                            key = keys.read_key()
                            continue
                        if (pk == "book" and key == "\x1b"
                                and (search.get("card")
                                     or search.get("status"))):
                            search.update(card=None, status="", pending="",
                                          text="")
                            key = keys.read_key()
                            continue
                        if pk == "book" and key in ("\r", "\n"):
                            # Enter opens a sell command for whichever holding
                            # the shared positions-plus-bags cursor selected.
                            t_book = trader_cache.get()
                            mint = book_state_for(t_book)
                            pos = t_book.positions.get(mint) if mint else None
                            bag = ((getattr(t_book, "micro_bags", {}) or {})
                                   .get(mint)) if mint else None
                            if pos is not None or bag is not None:
                                sym = (str(getattr(pos, "symbol", "")
                                           or mint[:6]) if pos is not None
                                       else str(bag.get("symbol")
                                                or mint[:6]))
                                search.update(active=True,
                                              text=f"sell {sym} ", status="")
                                key = keys.read_key()
                                continue
                        # 2) reload (global, any page)
                        if key in ("r", "R"):
                            raise _ReloadRequested("reload key pressed")
                        # 3) mouse clicks (radar row select / buttons)
                        top_trader = trader_cache.get()
                        if pk == "book":
                            book_rows_now = ui.book_holding_rows(
                                top_trader, prices)
                            selected_now = (book_rows_now[max(
                                0, min(book_cursor, len(book_rows_now) - 1))]
                                if book_rows_now else {})
                            action, mouse_handled = (
                                _book_mouse_action_after_key(
                                    app.page, key, console.width,
                                    console.height, len(book_rows_now),
                                    book_scroll=book_scroll,
                                    holding_kind=str(
                                        selected_now.get("kind")
                                        or "position"),
                                    held=bool(selected_now.get("held"))))
                            if mouse_handled:
                                if action and action[0] == "select":
                                    book_cursor = int(action[1])
                                    book_state_for(top_trader)
                                else:
                                    command = _ui_command_for_trade_action(
                                        action, book_state_for(top_trader))
                                    if command and daemon_alive():
                                        append_ui_command(data, command)
                                key = keys.read_key()
                                continue
                        action, mouse_handled = _trade_mouse_action_after_key(
                            app.page, key, console.width, console.height,
                            len(top_trader.positions),
                            position_scroll=position_scroll,
                            panel_width=console.width
                            - ui.trade_lanes_width(console.width),
                            health_rows=1)
                        if mouse_handled:
                            if action and action[0] == "select":
                                position_cursor = int(action[1])
                                selected_mint_for(top_trader)
                            else:
                                command = _ui_command_for_trade_action(
                                    action, selected_mint_for(top_trader))
                                if command and daemon_alive():
                                    append_ui_command(data, command)
                            key = keys.read_key()
                            continue
                        # 4) j/k, PgUp/PgDn, wheel = list movement
                        if pk == "book":
                            nxt = _book_cursor_after_key(
                                book_cursor, key,
                                len(ui.book_holding_rows(top_trader, prices)))
                            if nxt is not None:
                                book_cursor = nxt
                                key = keys.read_key()
                                continue
                        elif pk == "trade":
                            wheel = _mouse_wheel_delta(key)
                            d = (1 if key in ("j", "J")
                                 else -1 if key in ("k", "K")
                                 else -wheel if wheel is not None else None)
                            if d is not None:
                                mints = [pos.mint for pos in
                                         ui.ordered_positions_by_pnl(
                                             top_trader.positions, prices)]
                                if mints:
                                    position_cursor = (
                                        position_cursor + d) % len(mints)
                                    selected_mint_for(top_trader)
                                key = keys.read_key()
                                continue
                        elif pk == "pulse":
                            from .pulse import service_viewport_rows
                            health = health_monitor.get()
                            service_scroll, handled = _service_scroll_after_key(
                                service_scroll, key, len(health.rows),
                                service_viewport_rows(console.height))
                            if handled:
                                key = keys.read_key()
                                continue
                        else:
                            scrolls, handled = _top_flow_scrolls_after_key(
                                app.page, (feed_scroll, trades_scroll,
                                           memehound_scroll, wallets_scroll),
                                key, console.width, console.height)
                            (feed_scroll, trades_scroll, memehound_scroll,
                             wallets_scroll) = scrolls
                            if handled:
                                key = keys.read_key()
                                continue
                        # 5) hold action on the radar
                        if pk == "trade" and key in ("h", "H"):
                            mint = selected_mint_for(trader_cache.get())
                            if mint and daemon_alive():
                                append_ui_command(data, {"kind": "hold",
                                                         "mint": mint})
                            key = keys.read_key()
                            continue
                        # 6) non-arrow navigation: s/d/e, 1-5, q
                        old_page = app.page
                        app.page, quit_viewer = _top_page_after_key(
                            app.page, key)
                        if app.page != old_page:
                            feed_scroll = 0
                            trades_scroll = 0
                            memehound_scroll = 0
                            wallets_scroll = 0
                            service_scroll = 0
                            search.update(active=False, text="",
                                          status="", card=None, pending="")
                        elif pk == "diag" and key == "4":
                            # 4 pressed while already on health: force a probe
                            # refresh (the old d/D binding is gone — d is
                            # growth now)
                            diag_force = True
                        if quit_viewer:
                            running = False
                            break
                        key = keys.read_key()
                    if not running:
                        break
                    if (ui.page_key(app.page) == "diag"
                            and diag_cache.needs_refresh(force=diag_force)):
                        await diag_cache.refresh(app.cfg, app, force=diag_force)
                    if time.time() - last_px > 10:
                        await refresh_prices()
                    if reload_watch.due():
                        raise _ReloadRequested("code updated")
                    live.update(render())
                    # data cadence stays ~1 s, but wake early the moment a key
                    # arrives so page switches feel immediate instead of waiting
                    # out the sleep (worst-case key latency was tick + render)
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline and not keys.pending():
                        await asyncio.sleep(0.05)
        except KeyboardInterrupt:
            return
        except _ReloadRequested as req:
            # Live + keyboard contexts unwound above: main screen, cooked
            # mode and mouse reporting are already restored here.
            console.print(f"[yellow]{req} — reloading[/yellow]")
            error = selfreload.reexec()  # returns only on refusal/failure
            console.print(f"[red]reload failed — {error}; keeping the "
                          f"running code[/red]")
            reload_watch.rebaseline()    # this burst is spent; don't retrigger
            continue
        return  # 'q' quit fell out of the with block


async def cmd_check(app: App, mint: str):
    if daemon_pid(app.cfg.data_dir):
        app.make_passive()
    tok = await app.scanner.deep_check(mint)
    console.print(ui.radar_table([tok], wide=console.width >= ui.WIDE_AT,
                                 max_rows=1, width=console.width))
    lines = [
        f"mint       {tok.mint}",
        f"name       {tok.name}  ·  dex {tok.dex}  ·  pair {tok.pair_address[:12]}…",
        f"authority  mint renounced: {tok.mint_renounced}  ·  "
        f"freeze renounced: {tok.freeze_renounced}",
        f"program    {'Token-2022' if tok.token2022 else 'SPL Token'}"
        + (f"  ·  ⚠️ {', '.join(tok.t22_traps)}" if tok.t22_traps else "")
        + (f"  ·  transfer tax {tok.xfer_fee_bps / 100:.2f}%"
           if tok.xfer_fee_bps else ""),
        f"holders    top10 (excl. pool): "
        + (f"{tok.top10_pct:.1f}%" if tok.top10_pct is not None
           else "unavailable on this RPC"),
        f"honeypot   round-trip retains "
        + (f"{tok.roundtrip_pct:.1f}%" if tok.roundtrip_pct is not None
           else "no route yet"),
        f"rugcheck   risk {tok.rug_score} · {', '.join(tok.rug_risks) or 'no flags'}",
        f"verdict    {tok.verdict}  (safety {tok.safety} · momentum {tok.momentum})",
    ]
    console.print(Panel("\n".join(lines), border_style="dim"))


async def cmd_wallet(app: App, addr: str):
    with console.status("reading wallet history from chain…"):
        events = await wallet_history(app.rpc, addr, max_swaps=20, max_tx=30,
                                      cache=walletcache.for_cfg(app.cfg))
    t = Table(expand=True, border_style="dim")
    for col in ("time", "side", "mint", "qty", "SOL"):
        t.add_column(col)
    for ev in events:
        t.add_row(time.strftime("%m-%d %H:%M", time.localtime(ev.ts)), ev.side,
                  ev.mint[:10] + "…", f"{ev.token_amount:,.0f}",
                  f"{ev.sol_amount:.3f}")
    console.print(t)
    g = scout_mod.grade(events, addr)
    ok = scout_mod.passes(g, app.cfg.scout)
    console.print(Panel(
        f"closed {g.closed_trades} · win rate {g.win_rate:.0%} · "
        f"net {g.net_sol:+.2f} SOL · best x{g.best_multiple} · "
        f"median hold {g.median_hold_min}m · open {g.open_positions}\n"
        f"{'✅ passes smart-money bar' if ok else '❌ below smart-money bar'}"
        f" (needs ≥{app.cfg.scout.min_closed_trades} closed, "
        f"≥{app.cfg.scout.min_win_rate:.0%} wr, "
        f"≥{app.cfg.scout.min_net_sol} SOL net)",
        title=f"grade: {addr[:10]}…", border_style="dim"))


async def grade_wallets(app, wallets: list[str], *, rpc=None, progress=None,
                        via: str = "import", line: str = "lists"):
    """Grade wallet imports defensively: bounded, resumable, grade-only.

    `via` tags the graded.json rows with the nomination channel ("import"
    for wallet files, "tg-ear" for the TG/Cielo ears, etc.) — provenance
    for later hit-rate analysis; all ride the same adopt_import_passers
    adoption path. `line` is the master grading governor's budget line
    (C1): batch imports/ears/dune ride "lists"; the miner drip passes
    "miner" so it sheds first, always."""
    rpc = rpc or app.rpc
    scfg = app.cfg.scout
    # C1 (scout.master_grading_governor): one shared day budget across every
    # grading consumer; a refusal stops the batch (rerun safely resumes)
    gov = gradegovernor.for_cfg(app.cfg)
    # C2 (scout.grade_on_spares): batch grading rides the reval-pool spare
    # keys (free Helius, gTFA fast path intact) with the Alchemy grader key
    # as overflow. The paid key (grade.rpc_url / app.rpc) stops being
    # routine: imports/ears/dune/miner are not roster-priority work, so a
    # dry pool sheds the remainder instead (plan §7 last-resort rule).
    spares = bool(getattr(scfg, "grade_on_spares", False))
    spare_pool = revalpool.for_cfg(app.cfg) if spares else None
    overflow_rpc = None
    if spares:
        _alch = getattr(app.cfg, "alchemy", None)
        _url = getattr(_alch, "grader_url", "") or ""
        if _url:
            overflow_rpc = Rpc(
                _url,
                day_call_budget=int(getattr(
                    _alch, "grader_wide_day_call_budget", 0) or 0),
                persist_path=os.path.join(
                    getattr(app.cfg, "data_dir", "data"),
                    "alchemy-grader-wide-spent.json"),
                label="alchemy-grader")
    # B3 (scout.preserve_entry_mcap): import/ear re-grades never compute an
    # entry profile — the record must merge, not wipe (audit -grading §8)
    app.store._keep_entry_mcap = bool(
        getattr(scfg, "preserve_entry_mcap", False))
    # C5: seatings record their provenance while cohort tagging is on
    app.store._stamp_seats = bool(getattr(scfg, "cohort_tagging", False))
    gcfg = getattr(app.cfg, "grade", object())
    timeout_s = max(0.001, float(getattr(gcfg, "wallet_timeout_s", 75)))
    retry_timeout_s = max(timeout_s, float(
        getattr(gcfg, "wallet_retry_timeout_s", timeout_s)))
    timeout_retries = max(0, int(getattr(gcfg, "timeout_retries", 1)))
    tx_chunk_size = max(1, int(getattr(gcfg, "tx_batch_size", 5)))
    fresh = [w for w in wallets
             if not app.store.graded_recently(w, scfg.regrade_after_h)]
    # Category 3 part 2: every wallet in the batch is a proposal with
    # exactly one ending (the passive/CLI fakes carry no ledger)
    ledger = getattr(app.store, "discovery", None)
    source = roster_mod.source_of_via(via)
    props: dict[str, dict] = {}
    if ledger is not None:
        fresh_set = set(fresh)
        for w in wallets:
            props[w] = ledger.propose(w, source, via=via)
            if w not in fresh_set:
                ledger.settle(props[w], "refused", "graded-recently")

    def _end(w, outcome, reason, passed=None, **ev):
        if ledger is not None and w in props:
            ledger.settle(props[w], outcome, reason, passed=passed,
                          evidence=ev or None)

    def _park(w, why):
        # a governor / dry-pool drop waits on the bench with a next-day
        # clock instead of on an operator rerun
        b = getattr(app.store, "_bench", None)
        if b is None:
            return
        now = time.time()
        b.add(w, why, now=now, next_due=now + 86400.0)
        ro = getattr(app.store, "roster", None)
        if ro is not None:
            ro.move(w, "bench", f"dropped-{why}", source=via, by="store")
    stats = {
        "requested": len(wallets),
        "fresh": len(fresh),
        "skipped_recent": len(wallets) - len(fresh),
        "graded": 0,
        "positive": 0,
        "passed": 0,
        "timeout": 0,
        "retried": 0,
        "failed": 0,
        "shed": 0,
        "keepers": [],
        "failures": [],
    }
    say = progress or (lambda *_: None)

    for i, w in enumerate(fresh):
        if gov is not None and not gov.allow(line):
            stats["shed"] = len(fresh) - i
            say(f"  master grading governor out of ration ({line}) — "
                f"{stats['shed']} wallet(s) wait; rerun safely resumes")
            for left in fresh[i:]:
                _park(left, "governor")
                _end(left, "dropped", "governor", line=line,
                     retry="bench-next-day")
            break
        grpc = rpc
        if spares:
            grpc = (spare_pool.pick() if spare_pool else None) or overflow_rpc
            if grpc is None:
                stats["shed"] = len(fresh) - i
                say(f"  spare grading keys dry — {stats['shed']} wallet(s) "
                    f"wait (the paid key is never routine); rerun resumes")
                for left in fresh[i:]:
                    _park(left, "spare-pool-dry")
                    _end(left, "dropped", "spare-pool-dry",
                         retry="bench-next-day")
                break
        depth = scfg.swaps_per_wallet * 2
        try:
            events = None
            for attempt in range(timeout_retries + 1):
                cap = timeout_s if attempt == 0 else retry_timeout_s
                try:
                    # charged per call SENT, as the walk sends it
                    # (Category 3 part 1); the 30-call estimate is gone
                    with (gov.walk(line, grpc) if gov is not None
                          else contextlib.nullcontext()):
                        events = await asyncio.wait_for(
                            wallet_history(
                                grpc, w, depth, max_tx=depth + 10,
                                max_age_s=30 * 86400,
                                tx_chunk_size=tx_chunk_size,
                                cache=walletcache.for_cfg(app.cfg)),
                            timeout=cap,
                        )
                    break
                except asyncio.TimeoutError:
                    if attempt >= timeout_retries:
                        raise
                    stats["retried"] += 1
                    say(f"  retry {w[:6]}... after {cap:.0f}s timeout "
                        f"(cap {retry_timeout_s:.0f}s)")
            if events is None:
                continue
            g = scout_mod.grade(events, w)
            ok = scout_mod.passes(g, scfg)
            near = scout_mod.near_miss(g, scfg)
            app.store.record(g, ok, via, near=near)
            from .marketstructure import wallet_class
            row = getattr(app.store, "graded", {}).get(g.wallet)
            if row is not None:
                row["size_class"] = wallet_class(events)
            # B1 bench intake: an import/ear reject that seated no tier
            # keeps a scheduled re-test; near-misses live in the watch-tier
            # candidate pool instead (the `near` mark A4's door consumes).
            # getattr, not attribute: this helper accepts minimal store
            # objects (the passive/CLI paths and the test fakes), which
            # carry no bench arming at all — same guard as `graded` above.
            _bench_b1 = getattr(app.store, "_bench", None)
            if (_bench_b1 is not None and not ok and not near
                    and w not in app.store.wallets
                    and w not in app.store.sensors
                    and w not in app.store.slow):
                _bench_b1.add(w, "grade")
                _ro = getattr(app.store, "roster", None)
                if _ro is not None:
                    _ro.move(w, "bench", "grade-fail-benched", source=via,
                             by="store")
            app.store.save()
            _end(w, "graded", "passed" if ok else "near-miss" if near
                 else "below-bar", passed=ok)
            stats["graded"] += 1
            stats["positive"] += int(g.net_sol > 0 and g.closed_trades)
            stats["passed"] += int(ok)
            if g.net_sol > 0 and g.closed_trades:
                stats["keepers"].append(g)
            say(f"  {stats['graded']}/{len(fresh)} {w[:6]}… "
                f"{g.closed_trades} closed, {g.win_rate:.0%} wr, "
                f"{g.net_sol:+.2f} SOL")
        except asyncio.TimeoutError:
            stats["timeout"] += 1
            stats["failures"].append((w, "timeout"))
            final_cap = retry_timeout_s if timeout_retries else timeout_s
            say(f"  timeout {w[:6]}... after {final_cap:.0f}s")
            _end(w, "dropped", "timeout")
        except Exception as e:
            stats["failed"] += 1
            stats["failures"].append((w, f"{type(e).__name__}: {e}"))
            say(f"  error {w[:6]}… {type(e).__name__}: {e}")
            _end(w, "dropped", "error", error=type(e).__name__)
    if ledger is not None:
        ledger.flush()
    stats["keepers"].sort(key=lambda g: g.net_sol, reverse=True)
    return stats


async def cmd_grade(app: App, path: str, via: str = "import"):
    """Batch-grade a file of wallet addresses on the 30-day position ruler.

    Grade-only by design: results land in graded.json where the tiers feed
    the 🧲/smart-inflow signals — nobody joins the copy roster by being on
    a list, theirs or ours."""
    if daemon_pid(app.cfg.data_dir):
        app.make_passive()
    if app.passive:
        # cold attack F-1 (2026-09-21): grade's whole output IS the book
        # (graded.json, graded-history.jsonl, grading-spent.json) and the
        # daemon has no intake for a wallet list — its only polled intake,
        # v2/ear-ungraded.txt, is the bridge's own export. A passive grade
        # therefore wrote the daemon's files from its snapshot; now it
        # refuses before spending a call. Exit 2 so scripts notice.
        console.print("[red]grade needs the daemon's book: the daemon owns "
                      "graded.json — run `grade` from the daemon host after "
                      "stopping it, or let the daemon grade[/]")
        return 2
    try:
        with open(path) as fh:
            rows = [ln.strip() for ln in fh]
    except OSError as e:
        console.print(f"[red]cannot read {path}: {e}[/]")
        return 1
    wallets = [w for w in dict.fromkeys(rows) if w and not w.startswith("#")]
    gcfg = getattr(app.cfg, "grade", object())
    grade_url = getattr(gcfg, "rpc_url", "") or ""
    alch_grader = getattr(getattr(app.cfg, "alchemy", None),
                          "grader_url", "") or None
    rpc = (Rpc(grade_url, fallback_url=alch_grader)
           if grade_url else app.rpc)
    source = "separate grade RPC" if grade_url else "main app RPC"
    console.print(f"grading wallet import through {source} (via={via})")
    console.print(f"grading {len(wallets)} wallet(s) on the 30-day ruler…")
    stats = await grade_wallets(app, wallets, rpc=rpc, progress=console.print,
                                via=via)
    keepers = stats["keepers"]
    console.print(f"\n[b]{len(keepers)}[/] of {stats['graded']} showed positive "
                  f"realized PnL over 30d — tiered into the smart-money "
                  f"signals (graded.json), not the copy roster")
    if stats["skipped_recent"]:
        console.print(f"[dim]{stats['skipped_recent']} skipped: recently graded[/]")
    if stats["retried"]:
        console.print(f"[dim]{stats['retried']} timeout retry attempt(s) used[/]")
    if stats["timeout"] or stats["failed"]:
        console.print(f"[yellow]{stats['timeout']} timeout, "
                      f"{stats['failed']} failed; rerun safely resumes[/]")
    for g in keepers[:15]:
        console.print(f"  {g.wallet}  [dim]{scout_mod.label_for(g, 'import')}[/]")
    return 0


async def cmd_scout(app: App):
    if daemon_pid(app.cfg.data_dir):
        app.make_passive()
        # cold attack F-1 (2026-09-21): the book is the daemon's; a
        # passive scout shows its verdicts and persists none of them
        console.print("[yellow]daemon running: scout is read-only here — "
                      "grades are shown, not saved (the daemon owns the "
                      "book)[/]")
    await app.scan_cycle()
    for w, action, label in await scout_mod.revalidate(
            app.cfg, app.rpc, app.store, progress=console.print,
            audit=app.audit):
        if action == "demoted":
            console.print(f"🧊 demoted {w}  [dim]{label}[/]")
            app.tracker.untrack(w)
    # pairs need some age: traders on 2-minute-old pairs have no closed
    # round-trips to grade yet
    winners = scout_mod.pick_winners(app.scanner.tokens, app.cfg.scout)
    seasoned = [t for t in app.ranked
                if t.pair_address and (t.age_min or 0) > 60]
    hot = (seasoned or [t for t in app.ranked if t.pair_address]
           )[: app.cfg.scout.pairs_to_sample]
    console.print(f"winners: {', '.join(t.symbol for t in winners) or 'none'} · "
                  f"hot pairs: {', '.join(t.symbol for t in hot) or 'none'}")
    grades = await scout_mod.run_scout(app.cfg, app.rpc,
                                       [t.pair_address for t in hot],
                                       app.store, progress=console.print,
                                       winners=winners,
                                       audit=app.audit)
    kept = [g for g in grades if g.wallet in app.store.wallets]
    sensors = [g for g in grades if g.wallet in app.store.sensors]
    console.print(f"\n[b]{len(kept)}[/] wallet(s) earned tracking "
                  f"({len(app.store.wallets)} total in data/tracked.json); "
                  f"[b]{len(sensors)}[/] added as watch-only sensors")
    for w, meta in app.store.wallets.items():
        console.print(f"  {w}  [dim]{grade_line(meta)}[/]")


async def cmd_status(app: App) -> int:
    """Health check for humans and cron. Exit 0 = healthy, 1 = attention."""
    data = app.cfg.data_dir
    problems = []
    pid = daemon_pid(data)
    if pid:
        daemon = f"✓ running (pid {pid})"
    else:
        daemon = "✗ not running"
        problems.append("daemon down")
    scan_line = "✗ no radar.json yet"
    meta: dict = {}
    try:
        with open(os.path.join(data, RADAR_FILE), encoding="utf-8") as f:
            meta = json.load(f)
        age = time.time() - meta.get("t", 0)
        stale = age > 3 * float(app.cfg.scan_interval_s) + 30
        scan_line = (f"{'✗' if stale else '✓'} scan #{meta.get('scans')} "
                     f"({age:.0f}s ago)")
        if stale:
            problems.append("radar stale")
    except (OSError, ValueError):
        problems.append("no radar")
    s = app.trader.pnl_summary({})
    rate, n = app.trader.shadow.recent_hit_rate()
    min_regime = int(getattr(app.cfg.copy, "min_regime_samples", 6))
    sensors = len([w for w in app.store.sensors if w not in app.store.wallets])
    activity = activity_summary(data)
    audit_line, audit_problem = audit_status(app.cfg)
    if audit_problem:
        problems.append(audit_problem)
    logdb_line, logdb_problem = logdb_status(app.cfg)
    if logdb_problem:
        problems.append(logdb_problem)
    bus_line, bus_problem = event_bus_status(app.audit.bus)
    if bus_problem:
        problems.append(bus_problem)
    gcfg = getattr(app.cfg, "gmgn", None)
    rows = meta.get("rows") or []
    gmgn_rows = sum(1 for r in rows
                    if any(str(s).startswith("gmgn")
                           for s in (r.get("sources") or [])))
    from .feedhealth import age_fmt, gmgn_direct_row
    gmgn_health = gmgn_direct_row(
        data, enabled=bool(getattr(gcfg, "enabled", False)))
    gmgn_mark = {"ok": "✓", "stale": "!", "down": "✗", "off": "-"}[
        gmgn_health["state"]]
    if gmgn_health["state"] in {"stale", "down"}:
        problems.append(f"direct gmgn {gmgn_health['state']}")
    gmgn_line = (
        f"gmgn       {gmgn_mark} {gmgn_health['state']} "
        f"({age_fmt(gmgn_health['age_s'])}) · "
        f"budget {float(getattr(gcfg, 'rate_per_s', 0)):.1f}/s "
        f"burst {int(getattr(gcfg, 'burst', 0))} · "
        f"deep {int(getattr(gcfg, 'deep_max_per_scan', 0))}/scan · "
        f"radar {gmgn_rows}/{len(rows)}"
        if getattr(gcfg, "enabled", False)
        else "gmgn       - disabled"
    )
    gmgn_x_line, gmgn_x_problem = wallet_control.gmgn_x_status_line(
        run_root=wallet_control.DEFAULT_GMGN_ANDROID_RUN_ROOT,
        bridge_status_path=os.path.join(data, "gmgn_x_bridge", "status.json"),
    )
    if gmgn_x_problem:
        problems.append(gmgn_x_problem)
    du = sum(os.path.getsize(os.path.join(data, f))
             for f in os.listdir(data)
             if os.path.isfile(os.path.join(data, f))) if os.path.isdir(data) else 0
    console.print(Panel("\n".join([
        f"daemon     {daemon}",
        f"radar      {scan_line}",
        f"wallets    {len(app.store.wallets)} copy · {sensors} sensors · "
        f"{len(app.store.graded)} graded all-time · "
        f"{len(app.tracker.wallets)} subscribed",
        f"activity   scans {activity['scans']} · "
        f"launches {activity['launches']}/{activity['qualifiers']}/{activity['vetoes']} "
        f"(seen/qual/veto) · wallet events {activity['wallet_events']} · "
        f"paper {activity['paper_buys']}/{activity['paper_sells']} buy/sell",
        f"book       open {s['open']} · closed {s['closed']} · "
        f"realized ${s['realized_usd']:+.2f}",
        f"regime     {rate:.0%} hit over last {n} signals"
        + ("" if n >= min_regime else " (warming up)"),
        gmgn_line,
        gmgn_x_line,
        audit_line,
        logdb_line,
        bus_line,
        f"data dir   {du / 2**20:.1f} MB in {data}/",
        f"ws stream  {meta.get('ws_mb', 0):.0f} MB since daemon start "
        f"(~{meta.get('ws_mb', 0) * 20:,.0f} credits)",
        f"mode       {'LIVE ⚠️' if app.trader.executor else 'paper'}",
    ]), title=f"memehound v{__version__} status "
              f"{'🟢' if not problems else '🔴 ' + ', '.join(problems)}",
        border_style="green" if not problems else "red"))
    return 1 if problems else 0


async def cmd_trade_watchdog(app: App, interval_min: float, loop: bool,
                             write_changelog: bool,
                             delay_first: bool = False) -> int:
    """Check recent entry placement; log no-trade windows to the data dir."""
    first = True
    while True:
        if loop and delay_first and first:
            await asyncio.sleep(max(60.0, interval_min * 60))
        first = False
        report = trade_watchdog_report(app.cfg, interval_min)
        try:
            # 2026-09-21: the loud row after N empty windows; a broken
            # alarm must never stop the watchdog itself
            row = trade_watchdog_alarm_tick(app.cfg, report)
        except Exception as exc:
            row = None
            console.print(f"trade-watchdog: alarm step failed: {exc!r}")
        if row is not None:
            console.print(f"trade-watchdog: discord row "
                          f"{row['failures'][0]} written")
        if report["open_count"]:
            latest = report["opens"][-1]
            console.print(
                f"trade-watchdog: {report['open_count']} buy/buys in last "
                f"{interval_min:.0f}m; latest {latest.get('symbol') or latest.get('mint')} "
                f"{latest.get('mode', '')} {latest.get('reason', '')}"
            )
        else:
            note = format_trade_watchdog_note(report)
            # operational telemetry lives in the data dir — the repo
            # CHANGELOG is for humans describing code changes
            wrote = (append_changelog_note(
                note, root=app.cfg.data_dir,
                filename="trade-watchdog-notes.md")
                if write_changelog else False)
            console.print(
                "trade-watchdog: no new buys in last "
                f"{interval_min:.0f}m"
                + ("; watchdog notes updated" if wrote
                   else "; notes unchanged")
            )
        if not loop:
            return 0
        await asyncio.sleep(max(60.0, interval_min * 60))


async def cmd_report(app: App):
    mints = list(app.trader.positions) + list(app.trader.shadow.pending_mints())
    if mints:
        app.prices = await S.jup_prices(mints)
        app.trader.shadow.fill(app.prices)
    s = app.trader.pnl_summary(app.prices)
    chans: dict[str, list[int]] = {}
    for row in app.store.graded.values():
        c = chans.setdefault(row.get("via") or "hot-pair", [0, 0])
        c[0] += 1
        c[1] += bool(row.get("passed"))
    scout_line = " · ".join(f"{via}: {p}/{n} passed"
                            for via, (n, p) in sorted(chans.items())) or "—"
    for pos in app.trader.positions.values():
        now = app.prices.get(pos.mint, 0.0)
        if now:
            banked = float(getattr(pos, "realized_usd", 0.0) or 0.0)
            unrl = pos.unrealized_usd(now)
            net = banked + unrl
            console.print(f"  open: {trade_label(pos.symbol, pos.mint)} "
                          f"{pos.sol_in} SOL @ "
                          f"${pos.entry_price:.8f} → ${now:.8f} "
                          f"({pos.pnl_pct(now):+.1f}%, net ${net:+.2f}, "
                          f"unrl ${unrl:+.2f}, banked ${banked:+.2f})")
    open_net = s.get("open_total_usd", s.get("unrealized_usd", 0.0))
    open_banked = s.get("open_banked_usd", 0.0)
    total_pnl = s.get("total_pnl_usd",
                      s["realized_usd"] + s["unrealized_usd"])
    console.print(Panel(
        # closed/win-rate come from the persisted window (last ~200), not
        # lifetime — say so, the mislabel cost a day of confusion 07-12
        f"open {s['open']} · recent window: {s['closed']} closes · "
        f"win rate {s['win_rate'] if s['win_rate'] is not None else '—'}\n"
        f"lifetime realized ${s['realized_usd']:+.2f} · "
        f"unrealized ${s['unrealized_usd']:+.2f} · "
        f"open banked ${open_banked:+.2f} · "
        f"open net ${open_net:+.2f} · "
        f"total pnl ${total_pnl:+.2f} · "
        f"deployed today {s['day_spent_sol']} SOL\n"
        f"shadow ledger: {s['shadow']}\n"
        f"scout channels: {scout_line}\n"
        f"trader db: {app.traderdb.counts()}",
        title="performance", border_style="dim"))
    lanes = brief.lane_split(os.path.join(app.cfg.data_dir, "ledger.jsonl"))
    status = brief.lane_status(app.cfg)
    earning = list(brief.EARNING_LANES)
    experiment = sorted(n for n in set(lanes) | set(status)
                        if n not in brief.EARNING_LANES)

    def lane_lines(names):
        out = []
        for n in names:
            ls = lanes.get(n, {"closes": 0, "pnl_usd": 0.0,
                               "day_pnl_usd": 0.0})
            out.append(f"{n:12s} {ls['closes']:5d} closes · "
                       f"today ${ls['day_pnl_usd']:+8.2f} · "
                       f"lifetime ${ls['pnl_usd']:+8.2f} · "
                       f"{status.get(n, 'on')}")
        return out

    def lane_total(names):
        return sum(lanes.get(n, {}).get("pnl_usd", 0.0) for n in names)

    console.print(Panel(
        "\n".join(lane_lines(earning)),
        title=f"earning lanes (proven wallets) ${lane_total(earning):+.2f}",
        border_style="green"))
    console.print(Panel(
        "\n".join(lane_lines(experiment)),
        title=f"experiment lanes (paper R&D) ${lane_total(experiment):+.2f}",
        border_style="yellow"))


def cmd_hold(cfg, needle: str) -> int:
    """Toggle operator-HOLD on an open position from the CLI. The flip is
    delivered through the ui-command queue so the DAEMON mutates its own
    book (two engines must never share one book — make_passive doctrine)."""
    needle = (needle or "").strip()
    try:
        with open(os.path.join(cfg.data_dir, "trader_state.json"),
                  encoding="utf-8") as f:
            positions = json.load(f).get("positions") or {}
    except (OSError, ValueError):
        positions = {}
    matches = [(m, p) for m, p in positions.items()
               if m == needle or m.startswith(needle)
               or str(p.get("symbol", "")).upper() == needle.upper()]
    if not matches:
        console.print(f"no open position matches {needle!r} "
                      f"(open: {', '.join(p.get('symbol', '?') for p in positions.values()) or 'none'})")
        return 1
    if len(matches) > 1:
        console.print(f"ambiguous: {needle!r} matches "
                      + ", ".join(f"{p.get('symbol')}@{m[:8]}"
                                  for m, p in matches))
        return 1
    mint, pos = matches[0]
    if daemon_pid(cfg.data_dir) is None:
        console.print("no watch daemon running — hold only matters while "
                      "the daemon manages exits; start it first")
        return 1
    append_ui_command(cfg.data_dir, {"kind": "hold", "mint": mint})
    now_hold = not bool(pos.get("hold"))
    console.print(f"✋ hold toggle queued for {pos.get('symbol')}@{mint[:8]} "
                  f"(→ {'HOLD: bot exits stand down' if now_hold else 'released: normal exits resume'}; "
                  f"daemon applies it within ~1s; check the dashboard ✋)")
    return 0


def _add_wallet_control_runtime_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--env", default=wallet_control.cielo_telegram_bot.DEFAULT_ENV)
    parser.add_argument("--session", default=wallet_control.default_cielo_session())
    parser.add_argument("--bot", default=wallet_control.cielo_telegram_bot.DEFAULT_BOT)
    parser.add_argument("--wait-seconds", type=float, default=2.0)
    parser.add_argument("--limit", type=int, default=8)


def _add_wallet_control_parser(sub) -> None:
    parent = sub.add_parser(
        "wallet-control",
        help="add/remove wallets in external trackers",
    )
    providers = parent.add_subparsers(dest="provider", required=True)

    cielo_runtime = argparse.ArgumentParser(add_help=False)
    _add_wallet_control_runtime_args(cielo_runtime)
    cielo = providers.add_parser(
        "cielo",
        help="manage Cielo's Telegram wallet tracker bot",
    )
    cielo_sub = cielo.add_subparsers(dest="action", required=True)
    cielo_sub.add_parser("status", parents=[cielo_runtime],
                         help="send /start and print tracker status")
    cielo_sub.add_parser("list", parents=[cielo_runtime],
                         help="send /list and print tracked wallets")
    p = cielo_sub.add_parser("add", parents=[cielo_runtime],
                             help="add a wallet through /add")
    p.add_argument("wallet")
    p.add_argument("--label", default="")
    p.add_argument("--yes", action="store_true")
    p = cielo_sub.add_parser("remove", parents=[cielo_runtime],
                             help="remove a wallet through /delete")
    p.add_argument("wallet")
    p.add_argument("--yes", action="store_true")

    gmgn_runtime = argparse.ArgumentParser(add_help=False)
    gmgn_runtime.add_argument(
        "--gmgn-run-root",
        default=str(wallet_control.DEFAULT_GMGN_ANDROID_RUN_ROOT),
    )
    gmgn = providers.add_parser(
        "gmgn-android",
        aliases=["gmgn"],
        help="manage GMGN Android Track -> Wallet Tracker",
    )
    gmgn_sub = gmgn.add_subparsers(dest="action", required=True)
    gmgn_sub.add_parser("status", parents=[gmgn_runtime],
                        help="print Track -> Wallet Tracker readiness")
    gmgn_sub.add_parser("list", parents=[gmgn_runtime],
                        help="list wallets tracked in Track -> Wallet Tracker")
    p = gmgn_sub.add_parser("add", parents=[gmgn_runtime],
                            help="add a wallet through Track -> Wallet Tracker")
    p.add_argument("wallet")
    p.add_argument("--label", default="")
    p.add_argument("--yes", action="store_true")
    p = gmgn_sub.add_parser("remove", parents=[gmgn_runtime],
                            help="remove a wallet through Track -> Wallet Tracker")
    p.add_argument("wallet")
    p.add_argument("--yes", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="memehound",
        description="Solana memecoin radar, smart-wallet scout, copy-trader. "
                    "Paper mode unless triple-armed.")
    ap.add_argument("--config", default="config.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="one radar sweep, print the board")
    p = sub.add_parser("check", help="deep-dive one mint")
    p.add_argument("mint")
    p = sub.add_parser("wallet", help="recent trades + grade for a wallet")
    p.add_argument("addr")
    p = sub.add_parser("wallet-add",
                       help="pin a wallet to the copy roster (manual, "
                            "scout-immune, hot-reloaded into a live watch daemon)")
    p.add_argument("addr")
    p.add_argument("--label", default="", help="optional note for this wallet")
    p = sub.add_parser("wallet-remove",
                       help="unpin a manually added copy wallet")
    p.add_argument("addr")
    sub.add_parser("wallet-list", help="show manually pinned copy wallets")
    sub.add_parser("scout", help="discover + grade smart wallets, save winners")
    p = sub.add_parser("grade", help="batch-grade a file of wallet addresses "
                                     "(30-day ruler, grade-only)")
    p.add_argument("file", help="one address per line, # comments ok")
    p.add_argument("--via", default="import",
                   help="provenance tag on graded.json rows (e.g. "
                        "dune-20260804); default keeps the legacy 'import'")
    p = sub.add_parser("watch", help="run radar + tracker + trader")
    p.add_argument("--live", action="store_true",
                   help="arm live trading (also needs config + env key)")
    p.add_argument("--track", nargs="*", default=[],
                   help="extra wallet addresses to follow this session")
    p.add_argument("--minutes", type=float, default=None,
                   help="stop after N minutes (default: run until Ctrl-C)")
    p.add_argument("--headless", action="store_true",
                   help="log lines instead of the dashboard")
    p.add_argument("--page", default="trade",
                   choices=("1", "2", "3", "4", "5", "6", "7", "8",
                            "trade", "radar", "t",
                            "ledger", "trades", "history",
                            "book", "positions", "pos", "open", "p",
                            "bags", "bag", "tails", "remainders",
                            "diag", "diagnostics", "doctor", "health",
                            "pulse", "brain", "mission", "services",
                            "growth", "board", "launches", "pipeline",
                            "intel", "intelligence", "signals", "gmgn", "ops",
                            "wallets", "wallet", "walletintel",
                            "flow", "feed", "overview"),
                   help="dashboard page: 1/radar, 2/history, 3/book "
                        "(positions+bags+command field), 4/health, "
                        "5/services, d=growth board, e=wallet intel "
                        "(legacy positions/ops/bags/trades/flow aliases "
                        "still resolve)")
    p = sub.add_parser(
        "live-state-init",
        help="initialize an empty wallet/book integrity baseline (does not arm)")
    p.add_argument("--wallet", required=True,
                   help="public address whose empty token inventory is bound")
    p.add_argument("--yes", action="store_true",
                   help="confirm deliberate live-state initialization")
    p = sub.add_parser(
        "state-acknowledge",
        help="acknowledge quarantined corrupt paper state and start empty")
    p.add_argument("--yes", action="store_true",
                   help="confirm deliberate corrupt-state acknowledgement")
    sub.add_parser("report", help="PnL + shadow-ledger signal quality")
    sub.add_parser("brief", help="write data/briefs/<date>.md morning brief")
    p = sub.add_parser("hold", help="toggle operator-HOLD on an open position"
                                    " — bot exits stand down until released"
                                    " (the h key on the dashboard does the"
                                    " same)")
    p.add_argument("mint_or_symbol")
    sub.add_parser("status", help="health check (exit 0 healthy, 1 attention)")
    p = sub.add_parser("trade-watchdog",
                       help="check whether entries were placed recently; "
                            "append no-trade windows to "
                            "data/trade-watchdog-notes.md")
    p.add_argument("--interval-min", type=float, default=15.0,
                   help="lookback window and loop cadence")
    p.add_argument("--loop", action="store_true",
                   help="keep checking every interval")
    p.add_argument("--delay-first", action="store_true",
                   help="with --loop, wait one interval before first check")
    p.add_argument("--no-changelog", action="store_true",
                   help="report only; do not append no-trade windows")
    p = sub.add_parser(
        "replay-irrecoverable",
        help="re-queue signatures the tracker released as irrecoverable "
             "(ingest/irrecoverable-sig, transaction-fetch-miss-cap) into "
             "the durable owed rows of data/wallet-cursors.json so the next "
             "daemon start fetches them; refuses while the daemon runs")
    p.add_argument("--since", default="24h",
                   help="look-back over the events db: 24h, 90m, 2d, or "
                        "seconds (default 24h)")
    p.add_argument("--dry-run", action="store_true",
                   help="list the releases, write nothing")
    p = sub.add_parser(
        "roster-migrate",
        help="build the first data/roster.json (Category 3 part 3) from "
             "tracked/sensors/slow/watch-tier/own-ws/bench/manual + config; "
             "dry-run by default, --write needs the daemon stopped")
    p.add_argument("--dry-run", action="store_true", default=True,
                   help="print what would be written (the default)")
    p.add_argument("--write", action="store_true",
                   help="write data/roster.json (refused while the daemon "
                        "runs)")
    p.add_argument("--force", action="store_true",
                   help="replace an existing roster.json")
    p = sub.add_parser(
        "copy-grade",
        help="Category 3 part 4a: recompute every leader's copy grade (did "
             "copying them make US money) from data/ledger.jsonl* and print "
             "it against the roster row's own grade; always read-only")
    p.add_argument("--dry-run", action="store_true", default=True,
                   help="read-only (the only mode: the bot writes its own "
                        "grades)")
    p = sub.add_parser("pulse", help="mission control: ghost A/B, wave radar, "
                                     "governors, experiments (passive)")
    p.add_argument("--once", action="store_true",
                   help="print one frame and exit")
    p = sub.add_parser("top", help="live dashboard attached to the watch daemon "
                                   "(read-only, Ctrl-C to detach)")
    p.add_argument("--page", default="trade",
                   choices=("1", "2", "3", "4", "5", "6", "7", "8",
                            "trade", "radar", "t",
                            "ledger", "trades", "history",
                            "book", "positions", "pos", "open", "p",
                            "bags", "bag", "tails", "remainders",
                            "diag", "diagnostics", "doctor", "health",
                            "pulse", "brain", "mission", "services",
                            "growth", "board", "launches", "pipeline",
                            "intel", "intelligence", "signals", "gmgn", "ops",
                            "wallets", "wallet", "walletintel",
                            "flow", "feed", "overview"),
                   help="dashboard page: 1/radar, 2/history, 3/book "
                        "(positions+bags+command field), 4/health, "
                        "5/services, d=growth board, e=wallet intel "
                        "(legacy positions/ops/bags/trades/flow aliases "
                        "still resolve)")
    _add_wallet_control_parser(sub)
    return ap


async def cmd_wallet_control(args) -> int:
    provider = str(args.provider).replace("_", "-")
    if provider == "cielo":
        return await wallet_control.run_cielo_control(
            args.action,
            wallet=getattr(args, "wallet", None),
            label=getattr(args, "label", None),
            yes=bool(getattr(args, "yes", False)),
            env=args.env,
            session=args.session,
            bot=args.bot,
            wait_seconds=args.wait_seconds,
            limit=args.limit,
        )
    if provider in {"gmgn", "gmgn-android"}:
        result = wallet_control.run_gmgn_android_control(
            args.action,
            wallet=getattr(args, "wallet", None),
            label=getattr(args, "label", None),
            yes=bool(getattr(args, "yes", False)),
            run_root=args.gmgn_run_root,
        )
        return result.emit()
    raise ValueError(f"unsupported wallet-control provider: {args.provider}")


def cmd_pulse(config_path: str, once: bool = False):
    """Mission control for the new brain — passive by construction: no App,
    no engine, no DB; published files only (see memehound/pulse.py)."""
    from rich.console import Console
    from rich.live import Live
    from .config import load as load_cfg
    from .pulse import REFRESH_S, build_pulse
    cfg = load_cfg(config_path)
    data = cfg.data_dir
    if once:
        c = Console()
        c.print(build_pulse(data, cfg, height=c.height))
        return
    console = Console()
    try:
        with Live(build_pulse(data, cfg, height=console.height),
                  console=console, screen=True,
                  refresh_per_second=4) as live:
            while True:
                time.sleep(REFRESH_S)
                live.update(build_pulse(data, cfg, height=console.height))
    except KeyboardInterrupt:
        pass


async def cmd_live_state_init(cfg, wallet: str, *, acknowledge: bool,
                              rpc: Rpc | None = None):
    """Initialize live integrity without constructing the trading engine."""
    if rpc is None:
        alch = getattr(cfg, "alchemy", None)
        rpc = Rpc(
            cfg.rpc_url, fallback_url=(cfg.rpc_url_2 or None),
            day_call_budget=getattr(cfg, "rpc_day_call_budget", 0),
            persist_path=os.path.join(cfg.data_dir, "rpc-calls-today.json"),
            extra_fallbacks=[getattr(alch, "failover_url", ""),
                             getattr(alch, "failover_url_2", "")]
            if alch else None)
    return await initialize_live_state(
        cfg, rpc, wallet, acknowledge=acknowledge)


def _run_daemon_loop(coro, *, executor_join_s: float = 3.0):
    """asyncio.run() with a BOUNDED default-executor join (2026-09-10).

    loop.getaddrinfo() runs every DNS lookup in the default executor.
    When the resolver hangs (a dead upstream), asyncio.run() waits up to
    300 s for those threads on close and the interpreter joins them again
    at exit with no bound — the 2026-09-09 23:52 stop: 'state saved. bye.'
    one second after SIGTERM, SIGKILL at TimeoutStopSec=20 s. Everything
    durable is already on disk by then, so the join gets executor_join_s
    and main() ends the process itself (see _exit_daemon)."""
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro)
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                loop.run_until_complete(
                    loop.shutdown_default_executor(executor_join_s))
        finally:
            asyncio.set_event_loop(None)
            loop.close()


# Set by main() once the `watch` path has completed the bounded shutdown
# (_run_daemon_loop's finally). run.py reads it to decide whether the
# process ends with _exit_daemon; main() itself never calls os._exit, so
# in-process callers (tests) get their control flow back.
_DAEMON_EXIT_PENDING = False


def daemon_exit_pending() -> bool:
    """True when the last main() call ran the watch daemon loop and the
    process should now end via _exit_daemon (run.py's job)."""
    return _DAEMON_EXIT_PENDING


def _exit_daemon(status) -> None:
    """End the watch process without the interpreter's unbounded join of
    executor threads (concurrent.futures registers one at exit). Called
    from run.py ONLY, after main() returned (or raised) with every store
    closed and the lock released; stdio is flushed so the last log lines
    land in watch.log. Never called from main(): an in-process caller
    (pytest) would be killed silently."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    if isinstance(status, int):
        code = status
    elif status is None:
        code = 0
    else:                       # SystemExit("message") semantics
        print(status, file=sys.stderr, flush=True)
        code = 1
    os._exit(code)


def _close_app_stores(app) -> None:
    """Close durable stores even when the shadow checkpoint reports failure."""
    try:
        shadow = getattr(getattr(app, "trader", None), "shadow", None)
        if shadow is not None:
            shadow.close()
    finally:
        app.audit.close()


def main(argv=None):
    global _DAEMON_EXIT_PENDING
    _DAEMON_EXIT_PENDING = False
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.cmd == "pulse":
        raise SystemExit(cmd_pulse(args.config or "config.yaml",
                                   once=bool(getattr(args, "once", False))))
    if args.cmd == "wallet-control":
        raise SystemExit(asyncio.run(cmd_wallet_control(args)))
    if args.cmd == "roster-migrate":
        # Category 3 part 3: the first roster.json from today's files;
        # dry-run by default, --write only with the daemon stopped
        from . import roster_migrate
        raise SystemExit(roster_migrate.main(
            config.load(args.config), dry_run=not bool(args.write),
            force=bool(args.force)))
    if args.cmd == "copy-grade":
        # Category 3 part 4a: the fresh recompute the plan's first check
        # reads; nothing under data/ is written
        from . import copygrade
        raise SystemExit(copygrade.main(config.load(args.config),
                                        dry_run=True))
    if args.cmd == "replay-irrecoverable":
        # one-shot repair (2026-09-21, transaction version 1): reads the
        # events db read-only; writes wallet-cursors.json only with the
        # daemon stopped. No App, no lock, no store of its own.
        from . import replay_irrecoverable
        raise SystemExit(replay_irrecoverable.main(
            config.load(args.config), since=args.since,
            dry_run=bool(args.dry_run)))

    if args.cmd in ("wallet-add", "wallet-remove", "wallet-list"):
        from . import manual_wallets
        data_dir = config.load(args.config).data_dir
        if args.cmd == "wallet-list":
            roster = manual_wallets.load(data_dir)
            if not roster:
                print("no manually pinned wallets")
            for addr, meta in sorted(roster.items()):
                print(f"{addr}  {meta.get('label') or ''}".rstrip())
            raise SystemExit(0)
        if args.cmd == "wallet-add":
            changed, msg = manual_wallets.add(data_dir, args.addr, args.label)
        else:
            changed, msg = manual_wallets.remove(data_dir, args.addr)
        print(f"{args.addr}: {msg}"
              + ("" if changed else " (no change)"))
        raise SystemExit(1 if msg.startswith("invalid") else 0)

    cfg = config.load(args.config)
    lock_fd = None
    if args.cmd in {"watch", "live-state-init", "state-acknowledge"}:
        # The lock precedes App/Trader construction and every maintenance
        # state read. A refused second process therefore cannot quarantine,
        # initialize, recover, or rewrite a single trading-state byte.
        lock_fd = acquire_watch_lock(cfg.data_dir)

    async def run():
        app = None
        try:
            if args.cmd == "live-state-init":
                report = await cmd_live_state_init(
                    cfg, args.wallet, acknowledge=bool(args.yes))
                console.print(report.reason)
                return 0 if report.ok else 1
            if args.cmd == "state-acknowledge":
                report = acknowledge_corrupt_state(
                    cfg, acknowledge=bool(args.yes))
                console.print(report.reason)
                return 0 if report.ok else 1
            app = App(cfg,
                      live_flag=getattr(args, "live", False),
                      extra_wallets=getattr(args, "track", []),
                      headless=getattr(args, "headless", False),
                      page=getattr(args, "page", "trade"),
                      persist=(args.cmd == "watch"),
                      # the daemon keeps retention and the cursor store;
                      # a viewer is passive whatever the process table
                      # says (F4.1, round 5); scan/scout/grade decide
                      passive=passive_for_command(args.cmd))
            if args.cmd == "scan":
                await cmd_scan(app)
            elif args.cmd == "check":
                await cmd_check(app, args.mint)
            elif args.cmd == "wallet":
                await cmd_wallet(app, args.addr)
            elif args.cmd == "scout":
                await cmd_scout(app)
            elif args.cmd == "grade":
                # cold attack F-1: a refused passive grade exits non-zero
                return await cmd_grade(app, args.file,
                                       via=getattr(args, "via", "import"))
            elif args.cmd == "watch":
                await app.watch(args.minutes)
            elif args.cmd == "report":
                await cmd_report(app)
            elif args.cmd == "brief":
                console.print(brief.write_brief(app.cfg))
            elif args.cmd == "hold":
                raise SystemExit(cmd_hold(app.cfg, args.mint_or_symbol))
            elif args.cmd == "status":
                raise SystemExit(await cmd_status(app))
            elif args.cmd == "trade-watchdog":
                raise SystemExit(await cmd_trade_watchdog(
                    app, args.interval_min, args.loop, not args.no_changelog,
                    args.delay_first))
            elif args.cmd == "top":
                await cmd_top(app)
        finally:
            if app is not None:
                _close_app_stores(app)
            set_default_bus(None)
            await HTTP.close()

    try:
        if args.cmd == "watch":
            try:
                status = _run_daemon_loop(run())
            finally:
                # bounded shutdown done (also on an exception out of
                # watch): run.py now ends the process with _exit_daemon.
                _DAEMON_EXIT_PENDING = True
        else:
            status = asyncio.run(run())
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
    if args.cmd in {"live-state-init", "state-acknowledge"}:
        raise SystemExit(status)
    return status
