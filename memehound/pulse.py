"""pulse — mission control for the post-2026-07-07 brain.

`top` shows positions and the radar; pulse shows the NEW organs: the
ghost-vs-real A/B scoreboard, the wave radar and its verdicts, the three
credit governors, and the experiment ledger — everything the strategy
review reads, live.

Truly passive by construction (audit H3/H4): reads only published files —
trader_state, ghost_state, waves.json, wave-book, carry files, watch.log
tail. Never constructs the engine, never opens the ledger history, never
touches SQLite. One frame costs a handful of small file reads.
"""
from __future__ import annotations

import json
import os
import time

from rich import box
from rich.console import Group
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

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
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    closed = st.get("closed") or []
    day = st.get("day_realized_usd") or 0.0
    life = sum(float(c.get("realized_usd") or 0) for c in closed)
    pos = st.get("positions") or {}
    eq = (st.get("equity") or [[0, 0]])[-1][1]
    t = Table.grid(expand=True, padding=(0, 2))
    t.add_column(justify="left")
    t.add_column(justify="center")
    t.add_column(justify="right")
    left = Text.assemble("day ", _money(day), "   recent ", _money(life),
                         "   lifetime ", _money(_lifetime_realized(data_dir)),
                         f"   equity ${eq:,.0f}")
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
        ("http", "rpc-calls-today.json", "calls",
         float(getattr(cfg, "rpc_day_call_budget", 0) or 1)),
    ]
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
        spent = float(_json(os.path.join(data_dir, fname), {}).get(key) or 0)
        est += spent * (20 if key == "mb" else 1)
    rows.add_row(Text("credits", style="bold"), Text(""),
                 Text(f"≈{est:,.0f}", style="cyan"))
    style = "red" if worst >= 1 else "yellow" if worst > 0.7 else "green"
    return Panel(rows, box=box.ROUNDED, title="[bold]GOVERNORS[/] [bright_black]UTC day[/]",
                 title_align="left", border_style=style)


def _ghost(data_dir: str) -> Panel:
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    gp = (_json(os.path.join(data_dir, "ghost_state.json"), {})
          .get("pos") or {})
    # ghost aggregates (mirror of Ghost.stats, from the published state)
    invested = banked = riding = 0.0
    states: dict[str, int] = {}
    for p in gp.values():
        states[p.get("state", "?")] = states.get(p.get("state", "?"), 0) + 1
        invested += p.get("invested") or 0
        banked += p.get("banked") or 0
        if p.get("state") in ("open", "moonbag"):
            riding += (p.get("tokens") or 0) * (p.get("last_px") or 0)
    marked = banked + riding - invested
    # real side over the same span: closes since the ghost's first open
    t0 = min((p.get("opened") or time.time() for p in gp.values()),
             default=time.time())
    real = sum(float(c.get("realized_usd") or 0)
               for c in st.get("closed") or []
               if float(c.get("closed") or 0) >= t0)
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False)
    t.add_column("", width=7)
    t.add_column("P&L", justify="right")
    t.add_column("detail", justify="right", style="dim")
    t.add_row("real", _money(real), f"{len(gp)} mirrored entries")
    t.add_row("ghost", _money(marked),
              f"banked {banked:+.2f} riding {riding:.2f}")
    delta = marked - real
    t.add_row(Text("edge", style="bold"), _money(delta),
              f"open {states.get('open', 0)} bag "
              f"{states.get('moonbag', 0)} closed {states.get('closed', 0)}")
    style = ("green" if delta > 0 else "red" if delta < 0
             else "bright_black")
    return Panel(t, box=box.ROUNDED,
                 title="[bold]GHOST VS REAL[/] [bright_black]A/B[/]",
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
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    kinds: dict[str, list] = {}
    for m in st.get("shadow") or []:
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


def _sources(data_dir: str, max_rows: int = 12) -> Panel:
    from .feedhealth import age_fmt, source_rows, worst_state
    rows = source_rows(data_dir)
    t = Table(box=None, expand=True, pad_edge=False, show_header=False,
              padding=(0, 1))
    t.add_column(width=2)
    t.add_column(ratio=1)
    t.add_column(justify="right", width=5)
    dot = {"ok": Text("●", style="green"),
           "stale": Text("●", style="yellow"),
           "down": Text("●", style="red")}
    for r in rows[:max(3, max_rows)]:
        t.add_row(dot[r["state"]], Text(r["name"], style="bold"),
                  Text(age_fmt(r["age_s"]), style="dim"))
    worst = worst_state(rows)
    style = {"ok": "green", "stale": "yellow", "down": "red"}[worst]
    return Panel(t, box=box.ROUNDED,
                 title="[bold]SOURCES[/] [bright_black]file heartbeats[/]",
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


# ------------------------------------------------------------------ frame
def build_pulse(data_dir: str, cfg, height: int | None = None) -> Layout:
    """height = console rows; the low panels stretch to fill them so the
    page doesn't render as two islands in a sea of blank space."""
    height = int(height or 42)
    mid = 12                     # governors 4 rows + borders; waves 6 rows
    low = max(10, height - 3 - mid)
    root = Layout()
    root.split_column(
        Layout(_header(data_dir, cfg), name="header", size=3),
        Layout(name="mid", size=mid),
        Layout(name="low"),
    )
    root["mid"].split_row(
        Layout(_governors(data_dir, cfg), name="gov", ratio=2),
        Layout(_ghost(data_dir), name="ghost", ratio=3),
        Layout(_waves(data_dir, max_rows=mid - 6), name="waves", ratio=3),
    )
    root["low"].split_row(
        Layout(_experiments(data_dir, top_n=low - 6), name="exp", ratio=2),
        Layout(_sources(data_dir, max_rows=low - 4), name="src", ratio=2),
        Layout(_activity(data_dir, keep=low - 4), name="act", ratio=3),
    )
    return root
