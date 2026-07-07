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
    rows.add_column(justify="right", width=10)
    caps = [
        ("tape", "tape-spent.json", "mb",
         float(getattr(cfg.launch, "tape_mb_per_day", 0) or 1)),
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
        rows.add_row(Text(name, style="bold"), _bar(frac),
                     Text(f"{spent:,.0f}/{cap:,.0f}{unit}", style="dim"))
    est = 0.0
    for name, fname, key, cap in caps:
        spent = float(_json(os.path.join(data_dir, fname), {}).get(key) or 0)
        est += spent * (20 if key == "mb" else 1)
    rows.add_row(Text("credits", style="bold"),
                 Text(f"≈{est:,.0f} today", style="cyan"), Text(""))
    style = "red" if worst >= 1 else "yellow" if worst > 0.7 else "green"
    return Panel(rows, box=box.SIMPLE_HEAD, title="governors (UTC day)",
                 border_style=style)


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
    style = "green" if delta > 0 else "red" if delta < 0 else "dim"
    return Panel(t, box=box.SIMPLE_HEAD,
                 title="ghost vs real — concentration A/B",
                 border_style=style)


def _waves(data_dir: str) -> Panel:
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
    for w in (d.get("waves") or [])[:7]:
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
    return Panel(Group(t, sub), box=box.SIMPLE_HEAD,
                 title="wave radar — narrative ignitions",
                 border_style="magenta")


def _experiments(data_dir: str) -> Panel:
    st = _json(os.path.join(data_dir, "trader_state.json"), {})
    kinds: dict[str, list] = {}
    for m in st.get("shadow") or []:
        if m.get("p60") is not None and m.get("p0"):
            kinds.setdefault(m["kind"], []).append(m["p60"] / m["p0"])
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False)
    t.add_column("signal", ratio=1)
    t.add_column("hit60", justify="right")
    t.add_column("n", justify="right", style="dim")
    for k in sorted(kinds, key=lambda k: -len(kinds[k]))[:8]:
        xs = kinds[k]
        hit = sum(1 for x in xs if x > 1) / len(xs)
        style = "green" if hit >= 0.5 else "yellow" if hit >= 0.3 else "red"
        t.add_row(k, Text(f"{hit:.0%}", style=style), str(len(xs)))
    return Panel(t, box=box.SIMPLE_HEAD,
                 title="experiments — shadow ledger (9h window)",
                 border_style="cyan")


def _activity(data_dir: str) -> Panel:
    marks = ("🟩", "🟥", "🌱", "🌊", "🧲", "💀", "⛔", "🌧", "☀", "🎞", "🚀 ☀")
    lines = _tail_lines(os.path.join(data_dir, "watch.log"), keep=12,
                        want=lambda ln: any(m in ln for m in marks))
    body = Text("\n".join(lines) or "quiet…", no_wrap=True, style="default")
    return Panel(body, box=box.SIMPLE_HEAD, title="activity",
                 border_style="bright_black")


# ------------------------------------------------------------------ frame
def build_pulse(data_dir: str, cfg) -> Layout:
    root = Layout()
    root.split_column(
        Layout(_header(data_dir, cfg), name="header", size=3),
        Layout(name="mid", size=9),
        Layout(name="low"),
    )
    root["mid"].split_row(
        Layout(_governors(data_dir, cfg), name="gov", ratio=2),
        Layout(_ghost(data_dir), name="ghost", ratio=3),
        Layout(_waves(data_dir), name="waves", ratio=3),
    )
    root["low"].split_row(
        Layout(_experiments(data_dir), name="exp", ratio=2),
        Layout(_activity(data_dir), name="act", ratio=3),
    )
    return root
