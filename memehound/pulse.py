"""pulse — mission control for the post-2026-07-07 brain.

`top` shows positions and the radar; pulse shows the NEW organs: the
ghost-vs-real A/B scoreboard, the wave radar and its verdicts, the three
credit governors, and the experiment ledger — everything the strategy
review reads, live.

Truly passive by construction (audit H3/H4): reads published files and opens
the shadow-evidence SQLite authority read-only. It never constructs the engine,
migrates evidence, or writes trading state.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

from rich import box
from rich.console import Group
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .ui import service_health_banner

REFRESH_S = 2.0


# ------------------------------------------------------------------ readers
def _json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _tail_lines(path, n=2048, keep=14, want=None):
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            fh.seek(max(0, size - 64 * 1024))
            lines = fh.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []
    if want:
        lines = [ln for ln in lines if want(ln)]
    return lines[-keep:]


_LIFE_CACHE: dict[str, tuple[float, float]] = {}   # data_dir -> (ts, total)


def _lifetime_realized(data_dir: str, ttl: float = 60.0) -> float:
    """True lifetime realized P&L: every close row across the live ledger
    and its rotated generations. trader_state.json keeps only the last 200
    closes, so anything derived from it is a window, not a lifetime — that
    banner misled the operator once (+77 shown vs +68 true, 2026-07-12).
    Full-file read, so cached; the pulse renders every second."""
    now = time.time()
    ts, total = _LIFE_CACHE.get(data_dir, (0.0, 0.0))
    if now - ts < ttl:
        return total
    total = 0.0
    base = os.path.join(data_dir, "ledger.jsonl")
    paths = [base]
    try:
        for name in sorted(os.listdir(data_dir)):
            if (name.startswith("ledger.jsonl.")
                    and name[len("ledger.jsonl."):].isdigit()):
                paths.append(os.path.join(data_dir, name))
    except OSError:
        pass
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if '"close"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                        if row.get("kind") == "close":
                            total += float(row.get("pnl_usd") or 0.0)
                    except (ValueError, TypeError):
                        continue
        except OSError:
            continue
    _LIFE_CACHE[data_dir] = (now, total)
    return total


# ghost-vs-real readers: per-file (mtime, size) caches, the
# trader._ledger_totals_cache idiom — pulse renders per-frame and these
# files run tens of MB; a full re-parse per frame is the 47% CPU incident
_GHOST_LEDGER_CACHE: dict[str, tuple] = {}   # path -> (key, pnl, mints)
_REAL_CLOSE_CACHE: dict[str, tuple] = {}     # path -> (key, [(mint, pnl)])


def _real_ledger_paths(data_dir: str) -> list[str]:
    """Rotated generations + the live file — mirrors trader._ledger_paths
    (order is irrelevant here: sums only)."""
    rotated: list[tuple[int, str]] = []
    prefix = "ledger.jsonl."
    try:
        for name in os.listdir(data_dir):
            if name.startswith(prefix) and name[len(prefix):].isdigit():
                rotated.append((int(name[len(prefix):]),
                                os.path.join(data_dir, name)))
    except OSError:
        pass
    return ([path for _, path in sorted(rotated)]
            + [os.path.join(data_dir, "ledger.jsonl")])


def _ghost_ledger_totals(path: str) -> tuple[float, frozenset]:
    """Ghost lifetime booked P&L + the mints the ghost ever mirrored.
    Sums pnl over final=True rows ONLY: non-final pnl rows carry the
    RUNNING banked-minus-invested total and appear more than once per
    position (ghost.py module doc) — summing them double-counts. The
    ghost_state.json aggregate is a window, not a lifetime: housekeeping
    drops closed records past 400 (~$693 of old losses silently gone,
    2026-07-27 audit)."""
    try:
        stt = os.stat(path)
    except OSError:
        return 0.0, frozenset()
    key = (stt.st_mtime, stt.st_size)
    hit = _GHOST_LEDGER_CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1], hit[2]
    total = 0.0
    mints = set()
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("ev") == "open" and row.get("mint"):
                    mints.add(row["mint"])
                if row.get("final") is True:
                    try:
                        total += float(row.get("pnl") or 0.0)
                    except (TypeError, ValueError):
                        pass
    except OSError:
        return 0.0, frozenset()
    _GHOST_LEDGER_CACHE[path] = (key, total, frozenset(mints))
    return total, frozenset(mints)


def _real_close_rows(data_dir: str) -> list[tuple[str, float]]:
    """(mint, pnl_usd) for every close row across the real ledgers —
    the matched-mint filter runs on the cached rows, so a growing ghost
    universe never forces a re-parse."""
    out: list[tuple[str, float]] = []
    for path in _real_ledger_paths(data_dir):
        try:
            stt = os.stat(path)
        except OSError:
            continue
        key = (stt.st_mtime, stt.st_size)
        hit = _REAL_CLOSE_CACHE.get(path)
        if hit and hit[0] == key:
            out.extend(hit[1])
            continue
        rows: list[tuple[str, float]] = []
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    if '"close"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except (TypeError, ValueError):
                        continue
                    if (not isinstance(row, dict)
                            or row.get("kind") != "close"):
                        continue
                    try:
                        rows.append((str(row.get("mint") or ""),
                                     float(row.get("pnl_usd"))))
                    except (TypeError, ValueError):
                        continue
        except OSError:
            continue
        _REAL_CLOSE_CACHE[path] = (key, rows)
        out.extend(rows)
    return out


def _gvr_numbers(data_dir: str, st: dict, gp: dict) -> dict:
    """One ruler both sides: booked = cash actually banked on closes
    (ghost final rows vs real closes on the SAME mints the ghost
    mirrored — whole-book real vs ghost lifetime is apples/oranges);
    riding = P&L not yet in the booked line, shown apart. Real open
    positions mark at the ghost mirror's last_px (same price source as
    the ghost side; entry price when the mirror has none = 0 unrealized,
    trader's own equity fallback)."""
    ghost_booked, mints = _ghost_ledger_totals(
        os.path.join(data_dir, "ghost-ledger.jsonl"))
    real_booked = sum(pnl for mint, pnl in _real_close_rows(data_dir)
                      if mint in mints)
    ghost_riding = 0.0
    for p in gp.values():
        if p.get("state") in ("open", "moonbag"):
            # live paper position's running P&L: banked cash + MTM value
            # - invested (its banked never reaches a final row until death)
            ghost_riding += ((p.get("banked") or 0)
                            + (p.get("tokens") or 0) * (p.get("last_px") or 0)
                            - (p.get("invested") or 0))
    real_riding = 0.0
    for m, p in (st.get("positions") or {}).items():
        entry = float(p.get("entry_price") or 0)
        px = float((gp.get(m) or {}).get("last_px") or 0) or entry
        real_riding += (px - entry) * float(p.get("qty") or 0)
    return {"ghost_booked": ghost_booked, "real_booked": real_booked,
            "ghost_riding": ghost_riding, "real_riding": real_riding,
            "shared": len(mints)}


def _money(v: float) -> Text:
    s = f"{v:+,.2f}$" if abs(v) < 10_000 else f"{v:+,.0f}$"
    return Text(s, style="green" if v > 0 else "red" if v < 0 else "dim")


def _bar(frac: float, width: int = 12) -> Text:
    frac = max(0.0, min(1.0, frac))
    full = int(round(frac * width))
    color = "green" if frac < 0.7 else "yellow" if frac < 0.95 else "red"
    return Text("▰" * full + "▱" * (width - full), style=color)


# ------------------------------------------------------------------ panels
def _header(data_dir: str, cfg) -> Panel:
    from .eras import realized_split
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    day = st.get("day_realized_usd") or 0.0
    pos = st.get("positions") or {}
    eq = (st.get("equity") or [[0, 0]])[-1][1]
    t = Table.grid(expand=True, padding=(0, 2))
    t.add_column(justify="left")
    t.add_column(justify="center")
    t.add_column(justify="right")
    # Era 2 used mark-style fills; era 3 books exact route quotes. Keep those
    # rulers visible as separate totals instead of presenting a blended score.
    # The pre-cut book still lives only on page 6's `prior book` line.
    split = realized_split(data_dir)
    left = Text.assemble("day ", _money(day))
    if split is None:
        left.append_text(Text.assemble(
            "   lifetime ", _money(_lifetime_realized(data_dir))))
    else:
        left.append("   era2 ")
        left.append_text(_money(split["era2_usd"]))
        left.append("   exact ")
        left.append_text(_money(split["exact_route_usd"]))
    left.append(f"   equity ${eq:,.0f}")
    mid = Text(f"positions {len(pos)}   spent "
               f"{st.get('day_spent_sol', 0):.2f}/"
               f"{getattr(cfg.copy, 'paper_daily_sol_budget', 25)} SOL",
               style="bold")
    right = Text(time.strftime("%H:%M:%S"), style="dim")
    t.add_row(left, mid, right)
    return Panel(t, box=box.HEAVY, title="[b]memehound pulse[/b]",
                 border_style="bright_blue")


def _governors(data_dir: str, cfg) -> Panel:
    rows = Table.grid(padding=(0, 1))
    rows.add_column(width=7)
    rows.add_column()
    rows.add_column(justify="right", width=12)
    caps = [
        ("tape", "tape-spent.json", "mb",
         float(getattr(cfg.launch, "tape_mb_per_day", 0) or 1)),
    ]
    # the tape fleet: one governor row per extra keyed feed
    for row in getattr(cfg.launch, "tape_feeds", None) or []:
        if not isinstance(row, dict) or not row.get("rpc_url"):
            continue
        label = str(row.get("name") or "tape2")
        caps.append((label[:7],
                     str(row.get("spent_file",
                                 f"tape-spent-{label}.json")),
                     "mb", float(row.get("mb_per_day", 600) or 1)))
    caps += [
        ("wallet", "wallet-wss-spent.json", "mb",
         float(getattr(cfg.tracker, "ws_mb_per_day", 0) or 1)),
        ("pool", "pool-wss-spent.json", "mb",
         float(getattr(cfg.tracker, "pool_ws_mb_per_day", 0) or 1)),
        ("http", "rpc-calls-today.json", "calls",
         float(getattr(cfg, "rpc_day_call_budget", 0) or 1)),
        # (no sensor-fetch row: those calls are a subset of the http meter —
        # listing them here would double-count the credit estimate)
    ]
    # sensor overflow ladder: one governor row per rung. Only the "san"
    # helius rung burns paid-pool-class credits; alchemy CU / QN credits
    # are their own pools, so those rows stay out of the credit estimate.
    helius_ladder = set()
    for row in getattr(cfg.tracker, "sensor_ladder", None) or []:
        if not isinstance(row, dict) or not row.get("rpc_url"):
            continue
        label = str(row.get("name") or "rung")
        fname = f"sensor-ladder-{label}-spent.json"
        caps.append((("l·" + label)[:7], fname, "calls",
                     float(row.get("tx_per_day", 0) or 1)))
        if "helius" in str(row.get("rpc_url")):
            helius_ladder.add(fname)
    worst = 0.0
    for name, fname, key, cap in caps:
        spent = float(_json(os.path.join(data_dir, fname), {}).get(key) or 0)
        frac = spent / cap if cap > 1 else 0.0
        worst = max(worst, frac)
        unit = "MB" if key == "mb" else ""
        rows.add_row(Text(name, style="bold"), _bar(frac, 10),
                     Text(f"{spent:.0f}/{cap:.0f}{unit}", style="dim"))
    est = 0.0
    for name, fname, key, cap in caps:
        if fname.startswith("sensor-ladder-") and fname not in helius_ladder:
            continue                    # non-helius rung: separate pool
        spent = float(_json(os.path.join(data_dir, fname), {}).get(key) or 0)
        est += spent * (20 if key == "mb" else 1)
    rows.add_row(Text("credits", style="bold"), Text(""),
                 Text(f"≈{est:,.0f}", style="cyan"))
    # Jupiter: record-only meter, no cap — outside `worst` and the credit
    # estimate (its pool is separate). The middle cell shows the split so a
    # route-stop quote creep is visible at a glance.
    # v2 is isolated from any pre-lock process still writing the legacy file.
    # Keep the fallback only so an older data directory remains readable.
    jup_v2_path = os.path.join(data_dir, "jupiter-spent-v2.json")
    jup = _json(jup_v2_path, {})
    if not os.path.exists(jup_v2_path):
        jup = _json(os.path.join(data_dir, "jupiter-spent.json"), {})
    if jup.get("calls"):
        jp = jup.get("purposes") or {}

        def _jn(key: str) -> int:
            return int((jp.get(key) or {}).get("calls") or 0)

        rows.add_row(Text("jup", style="bold"),
                     Text(f"price {_jn('price'):,} · quote {_jn('quote'):,}"
                          f" · swap {_jn('swap'):,}", style="dim"),
                     Text(f"{int(jup.get('calls') or 0):,}", style="dim"))
    style = "red" if worst >= 1 else "yellow" if worst > 0.7 else "green"
    return Panel(rows, box=box.ROUNDED, title="[bold]GOVERNORS[/] [bright_black]UTC day[/]",
                 title_align="left", border_style=style)


def _ghost(data_dir: str) -> Panel:
    """The old panel compared a 400-record ghost window (+ unrealized MTM)
    against trader_state's last-200 closes (realized only) — it showed
    ghost +$60 ahead while the matched measurement read ghost -$613 over
    7d. Now both sides sum booked cash over the same mints, lifetime, and
    riding paper marks sit on their own labeled lines."""
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    gp = (_json(os.path.join(data_dir, "ghost_state.json"), {})
          .get("pos") or {})
    states: dict[str, int] = {}
    for p in gp.values():
        states[p.get("state", "?")] = states.get(p.get("state", "?"), 0) + 1
    n = _gvr_numbers(data_dir, st, gp)
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False)
    t.add_column("", width=7)
    t.add_column("P&L", justify="right")
    t.add_column("detail", justify="right", style="dim")
    t.add_row("real", _money(n["real_booked"]),
              f"closes on {n['shared']} shared coins")
    t.add_row("ghost", _money(n["ghost_booked"]), "final ledger rows")
    delta = n["ghost_booked"] - n["real_booked"]
    t.add_row(Text("edge", style="bold"), _money(delta),
              f"open {states.get('open', 0)} bag "
              f"{states.get('moonbag', 0)} closed {states.get('closed', 0)}")
    t.add_row(Text("riding", style="dim"), _money(n["ghost_riding"]),
              "ghost marks (paper)")
    t.add_row(Text("riding", style="dim"), _money(n["real_riding"]),
              "real open, unbooked")
    style = ("green" if delta > 0 else "red" if delta < 0
             else "bright_black")
    return Panel(t, box=box.ROUNDED,
                 title="[bold]GHOST VS REAL[/] [bright_black]same coins · "
                 "booked cash only[/]",
                 title_align="left", border_style=style)


def _waves(data_dir: str, max_rows: int = 6) -> Panel:
    d = _json(os.path.join(data_dir, "waves.json"), {})
    book = _json(os.path.join(data_dir, "wave-book.json"), {})
    queued = len(_tail_lines(os.path.join(data_dir, "agents",
                                          "wave-queue.jsonl"), keep=99))
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False)
    t.add_column("wave", ratio=2, no_wrap=True)
    t.add_column("score", justify="right")
    t.add_column("n", justify="right")
    t.add_column("sig", justify="center")
    t.add_column("verdict", ratio=1)
    now = time.time()
    for w in (d.get("waves") or [])[:max(1, max_rows)]:
        sig = ("T" if w.get("traction") else "·") + \
              ("G" if w.get("tg") else "·")
        v = book.get(w["word"]) or {}
        verdict = (v.get("verdict") or "") \
            if float(v.get("until") or 0) > now else ""
        vstyle = {"real_theme": "green", "spam": "red",
                  "avoid": "red"}.get(verdict, "dim")
        t.add_row(w["word"], f"{w.get('score', 0):.2f}",
                  str(w.get("n", 0)), sig, Text(verdict or "—", style=vstyle))
    sub = Text(f"queued wave-calls: {queued} (runner "
               + ("armed" if book else "dark") + ")", style="dim")
    return Panel(Group(t, sub), box=box.ROUNDED,
                 title="[bold]WAVE RADAR[/] [bright_black]ignitions[/]",
                 title_align="left", border_style="magenta")


def _experiments(data_dir: str, top_n: int = 12) -> Panel:
    # hit60 alone flatters spike-then-dump signals (inflow showed "70%"
    # while losing 88% of its trades, 2026-07-12): hit4h is the path truth
    from .shadow_store import ACTIVE_EVIDENCE_ERA, ShadowEvidenceStore

    db_path = os.path.join(data_dir, "shadow-evidence.sqlite")
    export_path = os.path.join(data_dir, "shadow-scored.jsonl")
    store = None
    marks = []
    try:
        store = ShadowEvidenceStore(db_path, export_path, writable=False)
        marks = store.recent_marks(1000, evidence_era=ACTIVE_EVIDENCE_ERA)
    except (OSError, ValueError, sqlite3.Error):
        marks = []
    finally:
        if store is not None:
            store.close()
    kinds: dict[str, list] = {}
    for m in marks:
        if m.get("p60") is not None and m.get("p0"):
            kinds.setdefault(m["kind"], []).append(
                (m["p60"] / m["p0"],
                 m["p240"] / m["p0"] if m.get("p240") is not None else None))
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False)
    t.add_column("signal", ratio=1)
    t.add_column("hit60", justify="right")
    t.add_column("hit4h", justify="right")
    t.add_column("n", justify="right", style="dim")

    def hit_text(frac):
        if frac is None:
            return Text("—", style="dim")
        style = ("green" if frac >= 0.5 else "yellow" if frac >= 0.3
                 else "red")
        return Text(f"{frac:.0%}", style=style)

    for k in sorted(kinds, key=lambda k: -len(kinds[k]))[:max(1, top_n)]:
        xs = kinds[k]
        hit = sum(1 for x, _ in xs if x > 1) / len(xs)
        scored4 = [x4 for _, x4 in xs if x4 is not None]
        hit4 = (sum(1 for x4 in scored4 if x4 > 1) / len(scored4)
                if scored4 else None)
        t.add_row(k, hit_text(hit), hit_text(hit4), str(len(xs)))
    return Panel(t, box=box.ROUNDED,
                 title="[bold]EXPERIMENTS[/] [bright_black]hit rates · 9h[/]",
                 title_align="left", border_style="cyan")


# v2 blocked-gate reader for the pulse: same BlockedGate class as the
# daemon, own instance (pulse is out-of-process), silent (log=None). One
# 12MB parse per bridge snapshot (60s), mtime-cached inside the gate.
_V2GATE_CACHE: dict[str, object] = {}


def v2gate_line(data_dir: str, cfg) -> tuple[str, str]:
    """One (text, style) row for the veto that used to disappear in
    silence (v2-decision-path-trace 08-03): stale/missing/corrupt
    blocked.json now shows on the pulse instead of failing open unseen."""
    from .feedhealth import age_fmt
    from .v2gate import BlockedGate
    gate = _V2GATE_CACHE.get(data_dir)
    if gate is None:
        gate = _V2GATE_CACHE[data_dir] = BlockedGate(cfg)
    s = gate.status()
    if s["state"] == "OFF":
        return "v2 gate: OFF", "dim"
    if s["state"] == "OK":
        return (f"v2 gate: OK n={s['n']:,} mints, age {age_fmt(s['age_s'])}",
                "green")
    return f"v2 gate: {s['state']} — {s['detail']}", "red"


def _gap_line(data_dir: str) -> tuple[str, str]:
    """One honest line from the durable gap ledger (category 1D): open and
    pending obligations in yellow — reconnect never reads as coverage —
    and the resolved history with its explicit irrecoverable count. No
    ledger file, no claims ("" hides the line)."""
    payload = _json(os.path.join(data_dir, "feed-gaps.json"), None)
    if not isinstance(payload, dict):
        return "", "dim"
    counts = {"open": 0, "recovery-pending": 0, "recovered": 0,
              "partial": 0, "irrecoverable": 0}
    for row in payload.get("gaps") or []:
        state = (str(row.get("state") or "")
                 if isinstance(row, dict) else "")
        if state in counts:
            counts[state] += 1
    try:
        total_irrecoverable = int(payload.get("irrecoverable_total") or 0)
    except (TypeError, ValueError):
        total_irrecoverable = 0
    pending = counts["recovery-pending"]
    if counts["open"] or pending:
        return (f"gaps: {counts['open']} open · {pending} pending · "
                f"irrecoverable {total_irrecoverable}", "yellow")
    return (f"gaps: recovered {counts['recovered']} · partial "
            f"{counts['partial']} · irrecoverable {counts['irrecoverable']}"
            f" (total {total_irrecoverable})", "dim")


def _fairness_line(data_dir: str) -> tuple[str, str]:
    """One line of discovery-fairness truth (category 1E) from the
    scanner's snapshot file. Yellow names every nonempty lane whose
    oldest wait exceeds its calculated service bound — a starving lane
    is never a quiet lane. Shadow mode is labelled: projections are not
    enforcement. No file, no claims ("" hides the line)."""
    payload = _json(os.path.join(data_dir, "discovery-fairness.json"), None)
    if not isinstance(payload, dict):
        return "", "dim"
    lanes = payload.get("lanes")
    if not isinstance(lanes, dict):
        return "", "dim"
    mode = "enforced" if payload.get("enforced") else "shadow"
    starving = []
    queued = selected = deferred = shed = 0
    for name, row in lanes.items():
        if not isinstance(row, dict):
            continue
        try:
            queued += int(row.get("queued") or 0)
            selected += int(row.get("selected") or 0)
            deferred += int(row.get("deferred") or 0)
            shed += int(row.get("shed") or 0)
            wait = row.get("oldest_wait_s")
            bound = row.get("service_bound_s")
            if (row.get("queued") and wait is not None and bound
                    and float(wait) > float(bound)):
                starving.append(str(name))
        except (TypeError, ValueError):
            continue
    if starving:
        return (f"fairness({mode}): {', '.join(sorted(starving))} past "
                f"service bound", "yellow")
    return (f"fairness({mode}): {queued} queued · {selected} served · "
            f"{deferred} deferred · {shed} shed", "dim")


def _sources(data_dir: str, cfg, max_rows: int = 12,
             discovery_rows=None) -> Panel:
    from .feedhealth import age_fmt, source_rows, worst_state
    gcfg = getattr(cfg, "gmgn", None)
    rows = source_rows(data_dir, gmgn_enabled=bool(
        getattr(gcfg, "enabled", False)))
    t = Table(box=None, expand=True, pad_edge=False, show_header=False,
              padding=(0, 1))
    t.add_column(width=2)
    t.add_column(ratio=1)
    t.add_column(justify="right", width=5)
    dot = {"ok": Text("●", style="green"),
           "stale": Text("●", style="yellow"),
           "down": Text("●", style="red"),
           "off": Text("·", style="dim")}
    for r in rows[:max(3, max_rows)]:
        # "12m!" = last SUCCESS is 12m old while fresh attempts keep landing
        # and failing — never to be read as a merely quiet feed (1C).
        marker = "!" if r.get("attempting") else ""
        t.add_row(dot[r["state"]], Text(r["name"], style="bold"),
                  Text(age_fmt(r["age_s"]) + marker,
                       style="yellow" if marker else "dim"))
    worst = worst_state(rows)
    style = {"ok": "green", "stale": "yellow", "down": "red"}[worst]
    gate_text, gate_style = v2gate_line(data_dir, cfg)
    body = [t]
    gap_text, gap_style = _gap_line(data_dir)
    if gap_text:
        body.append(Text(gap_text, style=gap_style))
    fair_text, fair_style = _fairness_line(data_dir)
    if fair_text:
        body.append(Text(fair_text, style=fair_style))
    body.append(Text(gate_text, style=gate_style))
    # category 1B port: the daemon-authored discovery health rows (inbox
    # + source clocks), rendered only while the inbox is armed
    discovery_cfg = getattr(cfg, "discovery", None)
    if getattr(discovery_cfg, "inbox_enabled", False) is not True:
        discovery_rows = ()
    row_style = {"OK": "green", "WARN": "yellow", "FAIL": "red",
                 "UNKNOWN": "dim"}
    for row in list(discovery_rows or [])[:max(0, int(max_rows))]:
        body.append(Text(
            f"{row.name}: {row.detail}",
            style=row_style.get(row.status, "white"),
            overflow="fold"))
    return Panel(Group(*body),
                 box=box.ROUNDED,
                 title="[bold]SOURCES[/] [bright_black]heartbeats"
                       " · discovery[/]",
                 title_align="left", border_style=style)


def _activity(data_dir: str, keep: int = 12) -> Panel:
    marks = ("🟩", "🟥", "🌱", "🌊", "🧲", "💀", "⛔", "🌧", "☀", "🎞", "🚀 ☀")
    lines = _tail_lines(os.path.join(data_dir, "watch.log"),
                        keep=max(4, keep),
                        want=lambda ln: any(m in ln for m in marks))
    body = Text("\n".join(lines) or "quiet…", no_wrap=True,
                overflow="ellipsis", style="default")
    return Panel(body, box=box.ROUNDED,
                 title="[bold]ACTIVITY[/] [bright_black]trades · vetoes · "
                 "signals[/]",
                 title_align="left", border_style="bright_black")


def _service_output_age(checked_at: float,
                        last_output_at: float | None) -> str:
    if last_output_at is None:
        return "never"
    age_s = max(0.0, checked_at - last_output_at)
    if age_s < 60:
        return f"{age_s:.0f}s"
    if age_s < 3600:
        return f"{age_s / 60:.0f}m"
    if age_s < 86400:
        return f"{age_s / 3600:.1f}h"
    return f"{age_s / 86400:.1f}d"


def service_viewport_rows(height: int) -> int:
    return max(2, min(12, int(height or 42) - 22))


def service_health_panel(snapshot, scroll: int = 0,
                         max_rows: int | None = None) -> Panel:
    """Complete service inventory; the live Layout supplies the viewport."""
    table = Table(box=None, expand=True, pad_edge=False, padding=(0, 1))
    table.add_column("unit", style="bold", no_wrap=True, ratio=3)
    table.add_column("expected", no_wrap=True, ratio=1)
    table.add_column("actual", no_wrap=True, ratio=2)
    table.add_column("restarts", justify="right", no_wrap=True, width=8)
    table.add_column("last useful output", justify="right", no_wrap=True,
                     width=18)
    table.add_column("status / reason", overflow="fold", ratio=4)
    severity_order = {"fail": 0, "warn": 1, "ok": 2}
    status_style = {"fail": "bold red", "warn": "yellow", "ok": "green"}
    rows = sorted(snapshot.rows,
                  key=lambda row: (severity_order.get(row.severity, 3),
                                   row.name))
    total = len(rows)
    limit = total if max_rows is None else max(1, int(max_rows))
    scroll = max(0, min(int(scroll or 0), max(0, total - limit)))
    shown = rows[scroll:scroll + limit]
    for row in shown:
        status = str(row.severity).upper()
        table.add_row(
            str(row.name), str(row.expected), str(row.actual),
            str(row.restarts),
            _service_output_age(snapshot.checked_at, row.last_output_at),
            Text(f"{status}  {row.reason}",
                 style=status_style.get(row.severity, "white")),
        )
    return Panel(
        table, box=box.ROUNDED,
        title=f"[bold]SERVICES[/] [bright_black]{scroll + 1 if shown else 0}-"
              f"{scroll + len(shown)}/{total} · failures first · j/k scroll[/]",
        title_align="left", border_style="bright_black")


# ------------------------------------------------------------------ frame
def build_pulse(data_dir: str, cfg, height: int | None = None,
                health=None, service_scroll: int = 0,
                discovery_rows=None) -> Layout:
    """height = console rows; the low panels stretch to fill them so the
    page doesn't render as two islands in a sea of blank space."""
    height = int(height or 42)
    mid = 12                     # governors 4 rows + borders; waves 6 rows
    low = max(10, height - 3 - mid)
    root = Layout()
    rows = [Layout(_header(data_dir, cfg), name="header", size=3)]
    if health is not None:
        rows.append(Layout(service_health_banner(health), name="health",
                           size=1))
        visible = service_viewport_rows(height)
        rows.append(Layout(service_health_panel(
            health, scroll=service_scroll, max_rows=visible),
            name="services", size=visible + 4))
    rows.extend((Layout(name="mid", size=mid), Layout(name="low")))
    root.split_column(*rows)
    root["mid"].split_row(
        Layout(_governors(data_dir, cfg), name="gov", ratio=2),
        Layout(_ghost(data_dir), name="ghost", ratio=3),
        Layout(_waves(data_dir, max_rows=mid - 6), name="waves", ratio=3),
    )
    root["low"].split_row(
        Layout(_experiments(data_dir, top_n=low - 6), name="exp", ratio=2),
        Layout(_sources(
            data_dir, cfg, max_rows=low - 5,
            discovery_rows=discovery_rows), name="src", ratio=2),
        Layout(_activity(data_dir, keep=low - 4), name="act", ratio=3),
    )
    return root
