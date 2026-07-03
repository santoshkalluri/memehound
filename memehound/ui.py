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


# braille dots: row-in-cell (0..3) -> (left-column bit, right-column bit)
BRAILLE_DOTS = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))


def braille_chart(values, width: int = 40, height: int = 5) -> list[str]:
    """btop-style filled area chart: 2x4 braille dots per cell."""
    if not values or len(values) < 2:
        return [" " * width] * height
    n = width * 2
    vs = [float(values[int(i * (len(values) - 1) / (n - 1))]) for i in range(n)]
    lo, hi = min(vs), max(vs)
    span = (hi - lo) or 1.0
    rows = height * 4
    grid = [[0] * width for _ in range(height)]
    for x, v in enumerate(vs):
        lvl = int((v - lo) / span * (rows - 1))
        for y in range(lvl + 1):                     # fill down = area chart
            ry = rows - 1 - y
            grid[ry // 4][x // 2] |= BRAILLE_DOTS[ry % 4][x % 2]
    return ["".join(chr(0x2800 + c) if c else " " for c in row)
            for row in grid]


def chart_text(values, width: int, height: int, label: str = "",
               style: str | None = None, value: str = "") -> Text:
    txt = Text()
    if style is None:
        up = len(values) >= 2 and values[-1] >= values[0]
        style = "green" if up else "red"
    for line in braille_chart(values, width, height):
        txt.append(line + "\n", style=style)
    if label:
        txt.append(label + "  ", style="bright_black")
    if value:
        txt.append(value, style=f"bold {style}")
    return txt


def meter(v: float, width: int = 5) -> Text:
    """Conviction gauge: ▰▰▰▱▱ 62"""
    filled = max(0, min(width, round(v / 100 * width)))
    style = "green" if v >= 55 else "yellow" if v >= 40 else "red"
    return Text("▰" * filled + "▱" * (width - filled) + f" {v:.0f}",
                style=style)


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
    cols = [("", 2), ("token", 16 if wide else 13), ("score", 5),
            ("trend", 12), ("liq", 7), ("vol5m", 7), ("age", 6), ("exit%", 5),
            ("tape", 4), ("auth", 4), ("rug", 4)]
    if wide:
        cols[3:3] = [("safe", 4), ("mom", 4)]
        cols.append(("sources", None))
    for name, w in cols:
        t.add_column(name, width=w, no_wrap=True,
                     justify="right" if name in ("score", "safe", "mom", "liq",
                                                 "vol5m", "age", "exit%",
                                                 "tape", "rug")
                     else "left")
    for tok in tokens[:max_rows]:
        trip = (f"{tok.roundtrip_pct:.0f}" if tok.roundtrip_pct is not None
                else "·")
        auth = "".join({True: "✓", False: "✗", None: "·"}[x]
                       for x in (tok.mint_renounced, tok.freeze_renounced))
        rug = f"{tok.rug_score:.0f}" if tok.rug_score is not None else "·"
        name = tok.symbol if any(ch.isalnum() for ch in tok.symbol) \
            else tok.mint[:6] + "…"
        sym = Text(name[:12], style="bold")
        if tok.smart_buyers:
            sym.append(f" 🧠{len(tok.smart_buyers)}", style="magenta")
        org = (Text(f"{tok.tape_organic:.0f}",
                    style="red" if tok.tape_organic < 40 else
                          "green" if tok.tape_organic >= 70 else "dim")
               if tok.tape_organic is not None else Text("·", style="dim"))
        row = [tok.verdict, sym, score_cell(tok.score), trend_cell(tok),
               fmt_usd(tok.liquidity_usd), fmt_usd(tok.vol_m5),
               fmt_age(tok.age_min), trip, org,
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
    for name, j in (("token", "left"), ("via", "left"), ("conviction", "left"),
                    ("SOL", "right"), ("entry", "right"), ("now", "right"),
                    ("pnl", "right"), ("usd", "right"), ("held", "right")):
        t.add_column(name, justify=j, no_wrap=True)
    conv = getattr(trader, "conv_scores", {}) or {}
    for pos in trader.positions.values():
        now = prices.get(pos.mint, pos.entry_price)
        pct = pos.pnl_pct(now)
        upnl = pos.unrealized_usd(now)
        c = conv.get(pos.mint)
        t.add_row(Text(pos.symbol[:10], style="bold"),
                  Text(pos.reason[:12], style="cyan"),
                  meter(c) if c is not None else Text("▱▱▱▱▱ ·", style="dim"),
                  f"{pos.sol_in:.2f}", fmt_price(pos.entry_price),
                  fmt_price(now), pnl_cell(pct),
                  Text(f"{upnl:+.2f}",
                       style="green" if upnl >= 0 else "red"),
                  fmt_age((time.time() - pos.opened) / 60))
    for pos in trader.closed[-3:]:
        style = "green" if pos.realized_usd > 0 else "red"
        t.add_row(Text(pos.symbol[:10], style="dim"),
                  Text(pos.exit_reason[:12], style="dim"),
                  Text("", style="dim"),
                  Text(f"{pos.sol_in:.2f}", style="dim"),
                  Text(fmt_price(pos.entry_price), style="dim"),
                  Text(fmt_price(pos.exit_price), style="dim"),
                  Text("closed", style="dim"),
                  Text(f"{pos.realized_usd:+.2f}", style=style),
                  Text("—", style="dim"))
    if not trader.positions and not trader.closed:
        t.add_row("", Text("no positions — hunting", style="dim"),
                  "", "", "", "", "", "", "")
    return t


def wallets_panel(wallets: dict, max_rows: int = 8) -> Table:
    """The earned roster — the product's core state, on the board."""
    t = Table(box=None, expand=True, pad_edge=False, padding=(0, 1),
              show_header=False)
    t.add_column("w", no_wrap=True)
    for addr, meta in list(wallets.items())[:max_rows]:
        strikes = int(meta.get("strikes") or 0)
        row = Text()
        row.append(f"{addr[:4]}…{addr[-4:]} ", style="bold")
        row.append(meta.get("label", "")[:34], style="magenta")
        if strikes:
            row.append(f"  ⚠{strikes}", style="yellow")
        t.add_row(row)
    if not wallets:
        t.add_row(Text("none earned yet — the bar stays up", style="dim"))
    return t


def feed_panel(lines: list[str], max_rows: int, width: int = 100) -> Text:
    # collapse runs of the same message: bot storms read as one line ×N
    rows: list[tuple[str, str, int]] = []
    for ln in lines:
        m = LINE_RE.match(ln.rstrip())
        stamp, msg = (m.group(1), m.group(2)) if m else ("", ln.rstrip())
        if rows and rows[-1][1] == msg:
            rows[-1] = (stamp, msg, rows[-1][2] + 1)
        else:
            rows.append((stamp, msg, 1))
    txt = Text(no_wrap=True, overflow="ellipsis")
    room = max(20, width - 12)              # stamp + padding + emoji slack
    for stamp, msg, n in rows[-max_rows:]:
        if stamp:
            txt.append(stamp + " ", style="bright_black")
        style = next((s for emoji, s in FEED_STYLES if emoji in msg[:8]),
                     "white")
        if len(msg) > room:
            msg = msg[: room - 1] + "…"
        txt.append(msg, style=style)
        if n > 1:
            txt.append(f"  ×{n}", style="bold bright_black")
        txt.append("\n")
    if not lines:
        txt.append("… waiting for the market to do something stupid …",
                   style="dim")
    return txt


def header_bar(*, mode, daemon, ws_live, pushes, sol, scan_n, scan_age,
               n_radar, n_wallets, breaker, day_pnl_usd, regime,
               db=None) -> Panel:
    h = Text()
    h.append(" 🐕 memehound ", style="bold white on dark_green")
    if mode:
        h.append(f" {mode} ",
                 style="bold white on red" if mode == "LIVE"
                 else "black on cyan")
    if daemon is not None:
        h.append(" ● UP " if daemon else " ○ DOWN ",
                 style="black on green" if daemon else "white on red")
    if regime is not None:
        rate, n = regime
        if n >= 6:
            good = rate >= 0.35
            h.append(f" {'☀' if good else '🌧'} {rate:.0%}/{n} ",
                     style="black on green" if good else "black on yellow")
    if breaker:
        h.append(f" ⛔ {breaker} ", style="black on yellow")
    if ws_live is not None:
        h.append(" ⚡" if ws_live else " ○", style="yellow")
        h.append(f"{pushes} ", style="bright_black")
    h.append(f"  SOL ${sol:,.0f}", style="bold")
    h.append(f"  ·  scan #{scan_n}", style="white")
    if scan_age is not None:
        h.append(f" ({scan_age:.0f}s)", style="bright_black")
    h.append(f"  ·  radar {n_radar}  ·  copy roster {n_wallets}", style="white")
    if db:
        h.append(f"  ·  sensors {db.get('proven', 0)}✓ {db.get('promising', 0)}≈ "
                 f"of {db.get('graded', 0)}", style="magenta")
    h.append("  ·  day ", style="white")
    h.append(f"${day_pnl_usd:+.2f}",
             style="bold green" if day_pnl_usd >= 0 else "bold red")
    h.append(f"  ·  {time.strftime('%H:%M:%S')}", style="bright_black")
    return Panel(Align.center(h), box=box.HEAVY, border_style="dark_green",
                 padding=0)


def campaign_bar(trader) -> Text:
    """Where we are: the P&L arc and each experiment's distance to a
    verdict (n=30 scored per bucket is the bar the analyst holds)."""
    f = Text(" where we are: ", style="bold bright_black")
    try:
        closed = list(getattr(trader, "closed", []) or [])
        pnl = sum(getattr(c, "realized_usd", 0) or 0 for c in closed)
        last20 = [getattr(c, "realized_usd", 0) or 0 for c in closed[-20:]]
        f.append(f"paper ${pnl:+.0f} lifetime", style="red" if pnl < 0 else "green")
        if last20:
            s20 = sum(last20)
            f.append(f" · last {len(last20)} ", style="bright_black")
            f.append(f"${s20:+.0f}", style="green" if s20 >= 0 else "red")
    except Exception:
        pass
    try:
        marks = getattr(trader.shadow, "marks", [])
        scored = [m for m in marks if m.get("p60") and m.get("p0")]
        n_may = sum(1 for m in scored if m.get("f", {}).get("mayhem"))
        n_wav = sum(1 for m in scored if m.get("f", {}).get("wave", 0) > 0)
        n_smart = sum(1 for m in scored if m.get("kind") == "launch-smart")
        f.append("  ·  evidence → ", style="bright_black")
        for name, n in (("mayhem", n_may), ("wave", n_wav), ("smart", n_smart)):
            style = "green" if n >= 30 else "yellow" if n >= 10 else "bright_black"
            f.append(f"{name} {min(n, 99)}/30  ", style=style)
        f.append("velocity ✔capped", style="green")
    except Exception:
        pass
    return f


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
          attach_mode, charts=None, db=None, roster=None) -> Layout:
    wide = console.width >= WIDE_AT
    height = console.height
    s = trader.pnl_summary(prices)
    day_pnl = s["realized_usd"] + s["unrealized_usd"]
    equity = list(getattr(trader, "equity", []) or [])
    token_series = (charts or {}).get("token")          # (symbol, [prices])
    show_charts = wide and height >= 38 and (len(equity) >= 2 or token_series)
    regime = None
    try:
        regime = trader.shadow.recent_hit_rate()
    except Exception:
        pass

    root = Layout()
    root.split_column(Layout(name="hdr", size=3),
                      Layout(name="body"),
                      Layout(name="ftr", size=2))
    body = root["body"]
    radar_rows = max(4, min(12, height - (26 if show_charts else 18)))
    if wide:
        rows = [Layout(name="radar", size=radar_rows + 4)]
        if show_charts:
            rows.append(Layout(name="charts", size=8))
        rows.append(Layout(name="lower"))
        body.split_column(*rows)
        body["lower"].split_row(Layout(name="feed", ratio=2),
                                Layout(name="pos", ratio=3))
        feed_rows = max(4, height - radar_rows - (18 if show_charts else 10))
        if show_charts:
            body["charts"].split_row(Layout(name="equity"),
                                     Layout(name="tokchart"))
            w = console.width // 2 - 6
            eq_vals = ([v for _, v in equity] if equity and isinstance(
                equity[0], (list, tuple)) else equity)[-240:]
            last_eq = (eq_vals or [0.0])[-1]
            body["charts"]["equity"].update(Panel(
                chart_text(eq_vals or [0, 0], w, 5, "paper equity",
                           style="green" if last_eq >= 0 else "red",
                           value=f"${last_eq:+.2f}"),
                title="[b]EQUITY[/]", title_align="left",
                box=box.ROUNDED, border_style="bright_black"))
            if roster is not None:
                body["charts"]["tokchart"].update(Panel(
                    wallets_panel(roster, 6),
                    title=f"[b]SMART WALLETS[/] [bright_black]{len(roster)} "
                          f"earned[/]", title_align="left",
                    box=box.ROUNDED, border_style="bright_black"))
            else:
                sym, series = token_series or ("—", [])
                body["charts"]["tokchart"].update(Panel(
                    chart_text(series or [0, 0], w, 5,
                               sym if series else "waiting for scans…",
                               value=fmt_price(series[-1]) if series else ""),
                    title="[b]TOP TOKEN[/]", title_align="left",
                    box=box.ROUNDED, border_style="bright_black"))
    else:
        rows = [Layout(name="radar", ratio=3), Layout(name="pos", ratio=2)]
        if roster:
            rows.append(Layout(name="wallets",
                               size=min(len(roster), 6) + 2))
        rows.append(Layout(name="feed", ratio=2))
        body.split_column(*rows)
        if roster:
            body["wallets"].update(Panel(
                wallets_panel(roster, 6),
                title=f"[b]SMART WALLETS[/] [bright_black]{len(roster)} "
                      f"earned[/]", title_align="left",
                box=box.ROUNDED, border_style="bright_black"))
        radar_rows = max(4, height // 3)
        feed_rows = max(3, height // 4)

    root["hdr"].update(header_bar(
        mode=mode, daemon=daemon, ws_live=ws_live, pushes=pushes, sol=sol,
        scan_n=scan_n, scan_age=scan_age, n_radar=len(tokens),
        n_wallets=n_wallets, breaker=breaker, day_pnl_usd=day_pnl,
        regime=regime, db=db))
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
    feed_w = (console.width * 2 // 5 if wide else console.width) - 6
    body["feed"].update(Panel(
        feed_panel(feed, feed_rows, feed_w),
        title="[bold]FEED[/]", title_align="left",
        box=box.ROUNDED, border_style="bright_black"))
    ftr = campaign_bar(trader)
    ftr.append("\n")
    ftr.append_text(footer_bar(s["shadow"], attach_mode))
    root["ftr"].update(ftr)
    return root
