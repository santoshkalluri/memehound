"""The dashboard renderer shared by `watch` and `top`.

Design rules:
  - fixed full-screen layout (htop-style), no scroll garbage
  - columns adapt to terminal width instead of truncating into confetti
  - crypto-native formatting: $1.2M, 0.0₄3427, 3h12m
"""
from __future__ import annotations

import math
import re
import time

from rich import box
from rich.align import Align
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

SUB = "₀₁₂₃₄₅₆₇₈₉"
WIDE_AT = 118          # columns needed for the two-pane layout + full table
LINE_RE = re.compile(r"^(\d\d:\d\d:\d\d)\s+(.*)$")
FEED_STYLES = (("🟩", "bold green"), ("🟥", "bold red"), ("🟢", "green"),
               ("👁", "cyan"), ("⛔", "yellow"), ("🕸", "yellow"),
               ("💀", "red"), ("🧠", "magenta"), ("🛡", "blue"),
               ("🔭", "magenta"), ("📡", "bright_black"),
               ("⚡", "bright_black"))


# ------------------------------------------------------------- formatters

def fmt_price(p: float) -> str:
    """0.0₄3427 notation below a milli-dollar; sane decimals above."""
    if not p or p <= 0:
        return "—"
    if p >= 1000:
        return f"{p:,.0f}"
    if p >= 1:
        return f"{p:.2f}"
    if p >= 0.001:
        return f"{p:.4f}"
    zeros = -math.floor(math.log10(p)) - 1
    digits = str(int(round(p * 10 ** (zeros + 4)))).rstrip("0") or "0"
    z = SUB[zeros] if zeros < 10 else f"({zeros})"
    return f"0.0{z}{digits}"


def fmt_usd(v: float) -> str:
    if v >= 1_000_000:
        return f"{v / 1e6:.1f}M"
    if v >= 1_000:
        return f"{v / 1e3:.1f}k"
    return f"{v:.0f}"


def fmt_age(minutes: float | None) -> str:
    if minutes is None:
        return "?"
    if minutes < 60:
        return f"{minutes:.0f}m"
    if minutes < 1440:
        return f"{minutes / 60:.0f}h{minutes % 60:.0f}m"
    return f"{minutes / 1440:.1f}d"


def score_cell(v: float) -> Text:
    style = "bold green" if v >= 70 else "yellow" if v >= 50 else "red"
    return Text(f"{v:.0f}", style=style)


def trend_cell(tok) -> Text:
    t = getattr(tok, "trend", 0.0)
    arrow = "↑" if t > 5 else "↗" if t > 1 else "→" if t > -1 else \
            "↘" if t > -5 else "↓"
    style = "green" if t > 1 else "red" if t < -1 else "dim"
    return Text(f"{tok.spark}{arrow}" if tok.spark else arrow, style=style)


def pnl_cell(pct: float) -> Text:
    return Text(f"{'▲' if pct >= 0 else '▼'}{abs(pct):.0f}%",
                style="bold green" if pct >= 0 else "bold red")


# ----------------------------------------------------------------- panels

def radar_table(tokens, wide: bool, max_rows: int = 12) -> Table:
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 1), header_style="bold bright_black")
    cols = [("", 2), ("token", None), ("score", 5), ("trend", 12),
            ("liq", 7), ("vol5m", 7), ("age", 6), ("exit%", 5),
            ("auth", 4), ("rug", 4)]
    if wide:
        cols[3:3] = [("safe", 4), ("mom", 4)]
        cols.append(("sources", None))
    for name, w in cols:
        t.add_column(name, width=w, no_wrap=True,
                     justify="right" if name in ("score", "safe", "mom", "liq",
                                                 "vol5m", "age", "exit%", "rug")
                     else "left")
    for tok in tokens[:max_rows]:
        trip = (f"{tok.roundtrip_pct:.0f}" if tok.roundtrip_pct is not None
                else "·")
        auth = "".join({True: "✓", False: "✗", None: "·"}[x]
                       for x in (tok.mint_renounced, tok.freeze_renounced))
        rug = f"{tok.rug_score:.0f}" if tok.rug_score is not None else "·"
        sym = Text(tok.symbol[:12] or "?", style="bold")
        if tok.smart_buyers:
            sym.append(f" 🧠{len(tok.smart_buyers)}", style="magenta")
        row = [tok.verdict, sym, score_cell(tok.score), trend_cell(tok),
               fmt_usd(tok.liquidity_usd), fmt_usd(tok.vol_m5),
               fmt_age(tok.age_min), trip,
               Text(auth, style="green" if auth == "✓✓" else "yellow"),
               Text(rug, style="red" if (tok.rug_score or 0) >= 50 else "dim")]
        if wide:
            row[3:3] = [Text(f"{tok.safety:.0f}", style="dim"),
                        Text(f"{tok.momentum:.0f}", style="dim")]
            row.append(Text(",".join(sorted(tok.sources))[:24], style="dim"))
        t.add_row(*row)
    if not tokens:
        t.add_row(*[""] * (len(cols) - 1), Text("scanning…", style="dim"))
    return t


def positions_panel(trader, prices: dict) -> Table:
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 1), header_style="bold bright_black")
    for name, j in (("token", "left"), ("via", "left"), ("SOL", "right"),
                    ("entry", "right"), ("now", "right"), ("pnl", "right"),
                    ("usd", "right"), ("held", "right")):
        t.add_column(name, justify=j, no_wrap=True)
    for pos in trader.positions.values():
        now = prices.get(pos.mint, pos.entry_price)
        pct = pos.pnl_pct(now)
        upnl = pos.unrealized_usd(now)
        t.add_row(Text(pos.symbol[:10], style="bold"),
                  Text(pos.reason[:12], style="cyan"),
                  f"{pos.sol_in:.2f}", fmt_price(pos.entry_price),
                  fmt_price(now), pnl_cell(pct),
                  Text(f"{upnl:+.2f}",
                       style="green" if upnl >= 0 else "red"),
                  fmt_age((time.time() - pos.opened) / 60))
    for pos in trader.closed[-3:]:
        style = "green" if pos.realized_usd > 0 else "red"
        t.add_row(Text(pos.symbol[:10], style="dim"),
                  Text(pos.exit_reason[:12], style="dim"),
                  Text(f"{pos.sol_in:.2f}", style="dim"),
                  Text(fmt_price(pos.entry_price), style="dim"),
                  Text(fmt_price(pos.exit_price), style="dim"),
                  Text("closed", style="dim"),
                  Text(f"{pos.realized_usd:+.2f}", style=style),
                  Text("—", style="dim"))
    if not trader.positions and not trader.closed:
        t.add_row("", Text("no positions — hunting", style="dim"),
                  "", "", "", "", "", "")
    return t


def feed_panel(lines: list[str], max_rows: int) -> Text:
    txt = Text()
    for ln in lines[-max_rows:]:
        m = LINE_RE.match(ln.rstrip())
        stamp, msg = (m.group(1), m.group(2)) if m else ("", ln.rstrip())
        style = next((s for emoji, s in FEED_STYLES if emoji in msg[:8]),
                     "white")
        if stamp:
            txt.append(stamp + " ", style="bright_black")
        txt.append(msg + "\n", style=style)
    if not lines:
        txt.append("… waiting for the market to do something stupid …",
                   style="dim")
    return txt


def header_bar(*, mode, daemon, ws_live, pushes, sol, scan_n, scan_age,
               n_radar, n_wallets, breaker, day_pnl_usd) -> Panel:
    h = Text()
    h.append(" 🐕 memehound ", style="bold white on dark_green")
    if mode:
        h.append(f" {mode} ",
                 style="bold white on red" if mode == "LIVE"
                 else "black on cyan")
    if daemon is not None:
        h.append(" ● ", style="bold green" if daemon else "bold red")
        h.append("daemon " if daemon else "daemon down ",
                 style="green" if daemon else "red")
    if ws_live is not None:
        h.append(" ⚡" if ws_live else " ○", style="yellow")
        h.append(f"{pushes} ", style="bright_black")
    h.append(f"  SOL ${sol:,.0f}", style="bold")
    h.append(f"  ·  scan #{scan_n}", style="white")
    if scan_age is not None:
        h.append(f" ({scan_age:.0f}s ago)", style="bright_black")
    h.append(f"  ·  radar {n_radar}  ·  wallets {n_wallets}", style="white")
    h.append("  ·  day ", style="white")
    h.append(f"${day_pnl_usd:+.2f}",
             style="bold green" if day_pnl_usd >= 0 else "bold red")
    h.append("  ·  ", style="white")
    h.append("breaker ok" if not breaker else f"⛔ {breaker}",
             style="green" if not breaker else "bold yellow")
    h.append(f"  ·  {time.strftime('%H:%M:%S')}", style="bright_black")
    return Panel(Align.center(h), box=box.HEAVY, border_style="dark_green",
                 padding=0)


def footer_bar(shadow: dict, attach_mode: bool) -> Text:
    f = Text(" signals: ", style="bright_black")
    for kind, v in shadow.items():
        n = v.get("n", 0)
        f.append(f"{kind} ", style="bold bright_black")
        if n:
            hit = v["hit_rate_60m"]
            f.append(f"n={n} hit {hit:.0%} med {v['median_60m_pct']:+.1f}%  ",
                     style="green" if hit >= 0.5 else "red")
        else:
            f.append(f"n={n}  ", style="bright_black")
    f.append(" │ ", style="bright_black")
    f.append("Ctrl-C detaches — daemon keeps hunting" if attach_mode
             else "Ctrl-C quits and saves state", style="bright_black")
    return f


def build(console, *, mode, daemon, ws_live, pushes, sol, scan_n, scan_s,
          scan_age, tokens, trader, prices, feed, n_wallets, breaker,
          attach_mode) -> Layout:
    wide = console.width >= WIDE_AT
    height = console.height
    s = trader.pnl_summary(prices)
    day_pnl = s["realized_usd"] + s["unrealized_usd"]

    root = Layout()
    root.split_column(Layout(name="hdr", size=3),
                      Layout(name="body"),
                      Layout(name="ftr", size=1))
    body = root["body"]
    radar_rows = max(4, min(12, height - 18))
    if wide:
        body.split_column(Layout(name="radar", size=radar_rows + 4),
                          Layout(name="lower"))
        body["lower"].split_row(Layout(name="feed", ratio=2),
                                Layout(name="pos", ratio=3))
        feed_rows = max(4, height - radar_rows - 10)
    else:
        body.split_column(Layout(name="radar", ratio=3),
                          Layout(name="pos", ratio=2),
                          Layout(name="feed", ratio=2))
        radar_rows = max(4, height // 3)
        feed_rows = max(3, height // 4)

    root["hdr"].update(header_bar(
        mode=mode, daemon=daemon, ws_live=ws_live, pushes=pushes, sol=sol,
        scan_n=scan_n, scan_age=scan_age, n_radar=len(tokens),
        n_wallets=n_wallets, breaker=breaker, day_pnl_usd=day_pnl))
    body["radar"].update(Panel(
        radar_table(tokens, wide, radar_rows),
        title=f"[bold]RADAR[/] [bright_black]{scan_s:.0f}s scan[/]",
        title_align="left", box=box.ROUNDED, border_style="bright_black"))
    body["pos"].update(Panel(
        positions_panel(trader, prices),
        title=f"[bold]POSITIONS[/] [bright_black]open {s['open']} · "
              f"closed {s['closed']} · real ${s['realized_usd']:+.2f} · "
              f"unreal ${s['unrealized_usd']:+.2f}[/]",
        title_align="left", box=box.ROUNDED, border_style="bright_black"))
    body["feed"].update(Panel(
        feed_panel(feed, feed_rows),
        title="[bold]FEED[/]", title_align="left",
        box=box.ROUNDED, border_style="bright_black"))
    root["ftr"].update(footer_bar(s["shadow"], attach_mode))
    return root
