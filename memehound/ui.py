"""The dashboard renderer shared by `watch` and `top`.

Design rules:
  - fixed full-screen layout (htop-style), no scroll garbage
  - columns adapt to terminal width instead of truncating into confetti
  - crypto-native formatting: $1.2M, 0.0₄3427, 3h12m
"""
from __future__ import annotations

import hashlib
import math
import re
import time

from rich import box
from rich.align import Align
from rich.cells import cell_len, set_cell_size
from rich.console import Group
from rich.layout import Layout
from rich.panel import Panel
from rich.style import Style
from rich.table import Table
from rich.text import Text

from . import eras
from .diagnostics import STATUS_ORDER
from .models import evidence_card, leader_badge

SUB = "₀₁₂₃₄₅₆₇₈₉"
WIDE_AT = 118          # columns needed for the two-pane layout + full table
INTEL_CONTEXT_AT = 140  # columns needed for dense intel + source context
INTEL_VERBOSE_AT = 202  # columns needed for page-3 source-context columns
LANES_AT = 140         # columns needed for the page-1 LANES side panel
LANES_W = 52           # side panel width; positions keep >= the tested 88 cols
SERVICE_HEALTH_BANNER_ROWS = 2
LINE_RE = re.compile(r"^(\d\d:\d\d:\d\d)\s+(.*)$")
TRADE_FEED_RE = re.compile(
    r"(?:\b(?:PAPER|LIVE)\s+(?:BUY|SELL|SOLD)\b|👁.*\b(?:BUY|SELL|SOLD)\b)"
)
MEMEHOUND_TRADE_RE = re.compile(r"\b(?:PAPER|LIVE)\s+(?:BUY|SELL|SOLD)\b")
MEMEHOUND_MODE_RE = re.compile(
    r"^(\d\d:\d\d:\d\d\s+\S+\s+)(?:PAPER|LIVE)\s+"
)
MEMEHOUND_BUY_ROW_RE = re.compile(
    r"^(\d\d:\d\d:\d\d)\s+(\S+)\s+(?:(?:PAPER|LIVE)\s+)?"
    r"BUY\s+(\S+)\s+([0-9.]+)\s+SOL\b"
    r"(?:\s+@\s+(\S+))?(?:\s+\(([^)]*)\))?"
)
MEMEHOUND_SELL_ROW_RE = re.compile(
    r"^(\d\d:\d\d:\d\d)\s+(\S+)\s+(?:(?:PAPER|LIVE)\s+)?"
    r"(SELL|SOLD)\s+(\S+)\s+(\d+%)\s+@\s+(\S+)"
    r"(?:\s+\(([^)]*)\))?(?:\s+pnl(?:\s+(\S+))?)?"
)
SMART_WALLET_TRADE_RE = re.compile(r"👁.*\b(?:BUY|SELL|SOLD)\b")
MEMEHOUND_REASON_CODES = {
    "take-profit-half": "profit",
    "trailing-stop": "trail",
    "conviction-trim": "trim",
    "conviction-fade": "fade",
    "momentum-fade": "fade",
    "break-even-stop": "BE",
    "stop-loss": "stop",
    "rug-risk": "rug",
    "hard-rug": "rug",
    "no-sell-route": "route",
}
SPARK_LEVELS = {ch: i for i, ch in enumerate("▁▂▃▄▅▆▇█")}
FEED_STYLES = (("🟩", "bold green"), ("🟥", "bold red"), ("🟢", "green"),
               ("👁", "cyan"), ("⛔", "yellow"), ("🕸", "yellow"),
               ("💀", "red"), ("🧠", "magenta"), ("🛡", "blue"),
               ("🔭", "magenta"), ("📡", "bright_black"),
               ("⚡", "bright_black"))
SIG_MAP = {6: "UP", 7: "ATH", 11: "CTO", 12: "SM", 13: "CALL"}
NICK_LEFT = (
    "Apex", "Nova", "Pulse", "Neon", "Orbit", "Vector", "Cipher", "Atlas",
    "Signal", "Prism", "Cobalt", "Zenith", "Vertex", "Echo", "Flux", "Ion",
)
NICK_RIGHT = (
    "Blade", "Grid", "Lens", "Stack", "Vault", "Spark", "Drift", "Rail",
    "Forge", "Quanta", "Index", "Beacon", "Trace", "Loop", "Arc", "Node",
)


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
    if v >= 1_000_000_000:
        return f"{v / 1e9:.1f}B"
    if v >= 1_000_000:
        return f"{v / 1e6:.1f}M"
    if v >= 1_000:
        return f"{v / 1e3:.1f}k"
    return f"{v:.0f}"


def fmt_fdv(v: float) -> str:
    if v >= 10_000_000_000:
        return f"{v / 1e9:.0f}B"
    if v >= 1_000_000_000:
        return f"{v / 1e9:.1f}B"
    if v >= 100_000_000:
        return f"{v / 1e6:.0f}M"
    if v >= 10_000_000:
        return f"{v / 1e6:.1f}M"
    return fmt_usd(v)


def fmt_mcap(tok: Token) -> str:
    cap = getattr(tok, "market_cap_usd", 0.0) or 0.0
    if cap > 0:
        return fmt_usd(cap)
    fdv = getattr(tok, "fdv", 0.0) or 0.0
    return f"fdv {fmt_fdv(fdv)}" if fdv > 0 else "n/a"


def fmt_age(minutes: float | None) -> str:
    if minutes is None:
        return "?"
    if minutes < 60:
        return f"{minutes:.0f}m"
    if minutes < 1440:
        hours = int(minutes // 60)
        mins = int(round(minutes % 60))
        if mins == 60:
            hours += 1
            mins = 0
        if hours >= 10:
            return f"{hours}h"
        return f"{hours}h{mins}m"
    return f"{minutes / 1440:.1f}d"


def score_cell(v: float) -> Text:
    style = "bold green" if v >= 70 else "yellow" if v >= 50 else "red"
    return Text(f"{v:.0f}", style=style)


def trend_cell(tok) -> Text:
    t = getattr(tok, "trend", 0.0)
    arrow = "↑" if t > 5 else "↗" if t > 1 else "→" if t > -1 else \
            "↘" if t > -5 else "↓"
    style = "green" if t > 1 else "red" if t < -1 else "dim"
    spark = spark_trace(str(getattr(tok, "spark", "") or ""), 6)
    return Text(f"{spark}{arrow}" if spark else arrow, style=style)


def spark_trace(spark: str, width: int = 6) -> str:
    chars = [ch for ch in str(spark or "") if ch in SPARK_LEVELS]
    return "".join(chars[-width:])


def verdict_cell(tok) -> Text:
    verdict = str(getattr(tok, "verdict", "") or "")
    if "🟢" in verdict:
        return Text("●", style="green")
    if "🟡" in verdict:
        return Text("●", style="yellow")
    return Text("●", style="red")


def score_delta_cell(tok) -> Text:
    t = float(getattr(tok, "trend", 0.0) or 0.0)
    style = "green" if t > 1 else "red" if t < -1 else "dim"
    return Text(f"{t:+.0f}", style=style)


def move_cell(value) -> Text:
    if value is None:
        return Text("·", style="dim")
    try:
        v = float(value)
    except (TypeError, ValueError):
        return Text("·", style="dim")
    arrow = "↑" if v >= 5 else "↗" if v > 0.5 else "→" if v > -0.5 else \
            "↘" if v > -5 else "↓"
    style = "green" if v > 0.5 else "red" if v < -0.5 else "dim"
    mag = abs(v)
    if mag >= 1000:
        body = f"{mag / 1000:.1f}".rstrip("0").rstrip(".") + "k"
    else:
        body = f"{mag:.0f}%"
    return Text(f"{arrow}{body}", style=style)


def page_key(page: str | int | None) -> str:
    # THE MAP (owner ruling 2026-08-09, revised). FIVE NUMBERED pages —
    # 1 radar, 2 history (closed-trade ledger), 3 BOOK (open positions +
    # bags + an explicitly opened command line), 4 health (diagnostics),
    # 5 services
    # (pulse) — plus TWO LETTER-ONLY pages the owner asked back after the
    # merge dropped them: `d` GROWTH (launch_pipeline_panel) and `e` WALLETS
    # (wallets_intel_panel). All arrows navigate; lists use j/k, PgUp/PgDn
    # and the wheel. `s` is Home from anywhere. See _top_page_after_key.
    #
    # Legacy aliases still resolve so `--page positions|bags|ops|trades|flow`
    # keeps working: positions/bags → book; ops/intel/launches → growth;
    # flow/feed/wallets → wallets; trades/ledger → history.
    p = str(page or "trade").lower()
    if p in {"3", "book", "positions", "pos", "open", "p",
             "bags", "bag", "tails", "remainders", "7"}:
        return "book"
    if p in {"2", "ledger", "trades", "history", "6"}:
        return "ledger"
    if p in {"5", "pulse", "brain", "mission", "services"}:
        return "pulse"
    if p in {"4", "diag", "diagnostics", "doctor", "health"}:
        return "diag"
    if p in {"d", "growth", "board", "launches", "pipeline",
             "intel", "intelligence", "signals", "gmgn", "ops"}:
        return "growth"
    if p in {"e", "wallets", "wallet", "walletintel",
             "flow", "feed", "overview", "8"}:
        return "wallets"
    # 1 / radar / s (Home)
    if p in {"1", "trade", "radar", "t", "s"}:
        return "trade"
    return "trade"


# The five NUMBERED pages, in the order the number keys address them. This
# is the ONE place the order lives: page_number and page_label read it. The
# two letter-only pages (growth, wallets) live OUTSIDE this tuple — they
# have no number — and are handled explicitly by page_number/page_label.
PAGE_ORDER = ("trade", "ledger", "book", "diag", "pulse")

# The letter-only pages and the key that opens each. No number, no arrow.
LETTER_PAGES = {"growth": "d", "wallets": "e"}


def page_number(page: str | int | None) -> int:
    """1-5 for a numbered page; 0 for the letter-only pages (growth/wallets),
    which are reached by their letter, never by number."""
    key = page_key(page)
    return PAGE_ORDER.index(key) + 1 if key in PAGE_ORDER else 0


# The word the header prints for each page — the owner's names.
PAGE_TITLES = {"trade": "radar", "ledger": "history", "book": "book",
               "diag": "health", "pulse": "services",
               "growth": "growth", "wallets": "wallets"}


def page_label(page: str | int | None) -> str:
    page = page_key(page)
    if page in PAGE_ORDER:
        return f"page {page_number(page)}/{len(PAGE_ORDER)} {PAGE_TITLES[page]}"
    # a letter page: name it by its key, e.g. "growth · d"
    return f"{PAGE_TITLES[page]} · {LETTER_PAGES[page]}"


# THE KEY MAP, in words. Page 1 is the hub for the four numbered spokes.
# Lists use j/k instead of arrows.
NAV_HINT = ("← history · → book · ↑ health · ↓ services · s home · "
            "d growth · e wallets · 1-5 pages")
# A compact form for tight bars.
NAV_HINT_SHORT = "← history · → book · ↑ health · ↓ services"


def nav_hint(page: str | int | None) -> str:
    """The key legend for this page."""
    page = page_key(page)
    tail = "s home · d growth · e wallets · 1-5 pages"
    if page == "trade":
        return NAV_HINT
    if page == "ledger":                    # history: → returns home
        return f"→ radar · j/k scroll · {tail}"
    if page == "book":                      # book: ← returns home
        return f"← radar · j/k move · {tail}"
    if page == "diag":
        return f"↓ radar · j/k scroll · {tail}"
    if page == "pulse":
        return f"↑ radar · {tail}"
    # Preserve the letter-page hints; their bindings and content are separate.
    return f"↑ radar · ↓ history · ← history · → book · j/k scroll · {tail}"


def service_health_banner(snapshot, width: int | None = None) -> Text:
    """One bounded status line shared by every numbered dashboard page."""
    width = max(1, int(width or 10_000))

    def compact(prefix: str, rows) -> Text:
        total = len(rows)
        shown = 0
        parts = []
        for row in rows[:SERVICE_HEALTH_BANNER_ROWS]:
            candidate = f"{row.name}: {row.reason}"
            remaining = total - shown - 1
            suffix = f", +{remaining} more" if remaining else ""
            if len(f"{prefix}: {', '.join(parts + [candidate])}{suffix}") > width:
                break
            parts.append(candidate)
            shown += 1
        more = total - shown
        suffix = f", +{more} more" if more else ""
        body = f"{prefix}: {', '.join(parts)}{suffix}" if parts else f"{prefix}: +{total} more"
        return Text(body[:width], no_wrap=True, overflow="crop")

    failures = tuple(snapshot.failures)
    if failures:
        result = compact("SYSTEM FAIL", failures)
        result.stylize("bold white on red")
        return result

    warnings = tuple(row for row in snapshot.rows
                     if row.severity == "warn")
    if warnings:
        result = compact("SYSTEM WARN", warnings)
        result.stylize("bold black on yellow")
        return result

    return Text("SYSTEM OK", style="bold white on green")


def gmgn_cell(tok, compact: bool = False) -> Text:
    sig_map = {6: "UP", 7: "ATH", 11: "CTO", 12: "SM", 13: "CALL"}
    sigs = [sig_map.get(int(s), str(s)) for s in
            sorted(set(getattr(tok, "gmgn_signal_types", []) or []))]
    risk = []
    if getattr(tok, "gmgn_is_honeypot", None) is True:
        risk.append("HP")
    if getattr(tok, "gmgn_is_wash_trading", None) is True:
        risk.append("WASH")
    rug = getattr(tok, "gmgn_rug_ratio", None)
    if rug is not None and rug > 0.3:
        risk.append(f"R{rug:.1f}")
    bundler = getattr(tok, "gmgn_bundler_rate", None)
    insider = getattr(tok, "gmgn_insider_rate", None)
    if bundler is not None and bundler > 0.3:
        risk.append(f"B{bundler:.1f}")
    if insider is not None and insider > 0.3:
        risk.append(f"I{insider:.1f}")

    sm = int(getattr(tok, "gmgn_smart_degen_count", 0) or 0)
    kol = int(getattr(tok, "gmgn_renowned_count", 0) or 0)
    sm_buyers = int(getattr(tok, "gmgn_smart_buyers", 0) or 0)
    kol_buyers = int(getattr(tok, "gmgn_kol_buyers", 0) or 0)
    sm_buys = int(getattr(tok, "gmgn_smart_buy_count", 0) or 0)
    kol_buys = int(getattr(tok, "gmgn_kol_buy_count", 0) or 0)
    sm_usd = float(getattr(tok, "gmgn_smart_buy_usd", 0.0) or 0.0)
    kol_usd = float(getattr(tok, "gmgn_kol_buy_usd", 0.0) or 0.0)
    hot = int(getattr(tok, "gmgn_hot_level", 0) or 0)
    visits = int(getattr(tok, "gmgn_visiting_count", 0) or 0)
    kline = getattr(tok, "gmgn_kline_trend_pct", None)
    has_buys = sm_buyers or kol_buyers or sm_buys or kol_buys or sm_usd or kol_usd
    has_gmgn = (has_buys or sm or kol or hot or visits or sigs or risk or
                kline is not None or any(str(s).startswith("gmgn")
                                         for s in getattr(tok, "sources", set())))
    if not has_gmgn:
        return Text("·", style="dim")

    out = Text()
    if compact:
        out.append(" G", style="magenta")
        if has_buys:
            out.append(f"${sm_buyers or sm_buys}/{kol_buyers or kol_buys}",
                       style="magenta")
        elif sm or kol:
            out.append(f"{sm}/{kol}", style="magenta")
        elif sigs:
            out.append(sigs[0][:3], style="cyan")
        elif hot:
            out.append(f"H{hot}", style="yellow")
        if risk:
            out.append("!", style="bold red")
        return out

    parts: list[tuple[str, str]] = []
    if sm_buyers or sm_buys or sm_usd:
        n = sm_buyers or sm_buys
        parts.append((f"SM{n} ${fmt_usd(sm_usd)}", "bold magenta"))
    if kol_buyers or kol_buys or kol_usd:
        n = kol_buyers or kol_buys
        parts.append((f"K{n} ${fmt_usd(kol_usd)}", "cyan"))
    if parts:
        if risk:
            parts.append(("/".join(risk[:2]), "bold red"))
        for i, (text, style) in enumerate(parts[:3]):
            if i:
                out.append(" ", style="dim")
            out.append(text, style=style)
        return out
    if not has_buys and (sm or kol):
        parts.append((f"hold SM{sm}/K{kol}", "magenta"))
        if risk:
            parts.append(("/".join(risk[:2]), "bold red"))
        for i, (text, style) in enumerate(parts[:2]):
            if i:
                out.append(" ", style="dim")
            out.append(text, style=style)
        return out
    if hot:
        parts.append((f"heat H{hot}", "yellow"))
    elif visits:
        parts.append((f"heat V{fmt_usd(visits)}", "yellow"))
    if sigs:
        parts.append(("sig:" + "/".join(sigs[:2]), "cyan"))
    if kline is not None:
        parts.append((f"K{float(kline):+.0f}%", "green" if kline >= 0 else "red"))
    if risk:
        parts.append(("/".join(risk[:2]), "bold red"))
    for i, (text, style) in enumerate(parts[:5]):
        if i:
            out.append(" ", style="dim")
        out.append(text, style=style)
    return out or Text("gmgn", style="magenta")


def risk_cell(tok) -> Text:
    bits: list[tuple[str, str]] = []
    auth = "".join({True: "✓", False: "✗", None: "·"}[x]
                   for x in (tok.mint_renounced, tok.freeze_renounced))
    if auth != "✓✓":
        bits.append((f"auth{auth}", "yellow" if "✗" not in auth else "red"))
    if tok.rug_score is not None and tok.rug_score >= 35:
        bits.append((f"rug{tok.rug_score:.0f}", "red" if tok.rug_score >= 60
                     else "yellow"))
    if tok.tape_organic is not None and tok.tape_organic < 55:
        bits.append((f"tape{tok.tape_organic:.0f}",
                     "red" if tok.tape_organic < 40 else "yellow"))
    if getattr(tok, "gmgn_is_honeypot", None) is True:
        bits.append(("HP", "bold red"))
    if getattr(tok, "gmgn_is_wash_trading", None) is True:
        bits.append(("wash", "yellow"))
    rug = getattr(tok, "gmgn_rug_ratio", None)
    if rug is not None and rug > 0.3:
        bits.append((f"gR{rug:.1f}", "red"))
    if not bits:
        return Text("clean", style="green")
    out = Text()
    for i, (text, style) in enumerate(bits[:3]):
        if i:
            out.append(" ", style="dim")
        out.append(text, style=style)
    return out


def source_cell(tok) -> Text:
    labels = []
    for src in sorted(getattr(tok, "sources", set()) or []):
        s = str(src)
        if s.startswith("gmgn-smartmoney"):
            label = "SM buy"
        elif s.startswith("gmgn-kol"):
            label = "KOL buy"
        elif s.startswith("gmgn-trending"):
            label = "trend"
        elif s.startswith("gmgn-hot"):
            label = "hot"
        elif s.startswith("gmgn-signal"):
            label = "signal"
        elif s.startswith("gmgn-trenches"):
            label = "trench"
        elif s.startswith("gecko-new"):
            label = "new"
        elif s.startswith("gecko-trend"):
            label = "gecko"
        elif "dex" in s:
            label = "dex"
        elif "pump" in s:
            label = "launch"
        else:
            label = s[:8]
        if label not in labels:
            labels.append(label)
    return Text(", ".join(labels[:4]) or "·", style="dim")


def gmgn_holders_cell(tok) -> Text:
    sm = int(getattr(tok, "gmgn_smart_degen_count", 0) or 0)
    kol = int(getattr(tok, "gmgn_renowned_count", 0) or 0)
    holders = int(getattr(tok, "gmgn_holder_count", 0) or 0)
    out = Text()
    if sm or kol:
        out.append(f"SM{sm}/K{kol}", style="magenta")
    if holders:
        if out:
            out.append(" ", style="dim")
        out.append(f"H{fmt_usd(holders)}", style="cyan")
    return out or Text("·", style="dim")


def gmgn_heat_cell(tok) -> Text:
    sig_map = {6: "UP", 7: "ATH", 11: "CTO", 12: "SM", 13: "CALL"}
    hot = int(getattr(tok, "gmgn_hot_level", 0) or 0)
    visits = int(getattr(tok, "gmgn_visiting_count", 0) or 0)
    sigs = [sig_map.get(int(s), str(s)) for s in
            sorted(set(getattr(tok, "gmgn_signal_types", []) or []))]
    kline = getattr(tok, "gmgn_kline_trend_pct", None)
    out = Text()
    if hot:
        out.append(f"H{hot}", style="yellow")
    elif visits:
        out.append(f"V{fmt_usd(visits)}", style="yellow")
    if sigs:
        if out:
            out.append(" ", style="dim")
        out.append("/".join(sigs[:2]), style="cyan")
    if kline is not None:
        if out:
            out.append(" ", style="dim")
        out.append(f"K{float(kline):+.0f}%",
                   style="green" if float(kline) >= 0 else "red")
    return out or Text("·", style="dim")


def compact_usd(v: float) -> str:
    return fmt_usd(v).replace(".0B", "B").replace(".0M", "M").replace(".0k", "k")


def compact_flow_usd(v: float, coarse: bool = False) -> str:
    if not coarse:
        return compact_usd(v)
    if v >= 1_000_000_000:
        return f"{v / 1e9:.0f}B"
    if v >= 1_000_000:
        return f"{v / 1e6:.0f}M"
    if v >= 1_000:
        return f"{v / 1e3:.0f}k"
    return f"{v:.0f}"


def compact_moves_cell(tok) -> Text:
    vals = []
    for value in (tok.chg_m5, tok.chg_m30, tok.chg_h1):
        if value is None:
            vals.append("·")
            continue
        try:
            vals.append(f"{float(value):+.0f}")
        except (TypeError, ValueError):
            vals.append("·")
    nums = [float(v) for v in (tok.chg_m5, tok.chg_m30, tok.chg_h1)
            if v is not None]
    style = "green" if nums and sum(nums) > 0 else "red" if nums else "dim"
    return Text("/".join(vals), style=style)


def compact_gmgn_flow_cell(tok) -> Text:
    sm_buyers = int(getattr(tok, "gmgn_smart_buyers", 0) or 0)
    kol_buyers = int(getattr(tok, "gmgn_kol_buyers", 0) or 0)
    sm_buys = int(getattr(tok, "gmgn_smart_buy_count", 0) or 0)
    kol_buys = int(getattr(tok, "gmgn_kol_buy_count", 0) or 0)
    sm_usd = float(getattr(tok, "gmgn_smart_buy_usd", 0.0) or 0.0)
    kol_usd = float(getattr(tok, "gmgn_kol_buy_usd", 0.0) or 0.0)
    sm = int(getattr(tok, "gmgn_smart_degen_count", 0) or 0)
    kol = int(getattr(tok, "gmgn_renowned_count", 0) or 0)
    parts = []
    if sm_buyers or sm_buys or sm_usd:
        parts.append(f"S{sm_buyers or sm_buys}:{compact_flow_usd(sm_usd)}")
    if kol_buyers or kol_buys or kol_usd:
        parts.append(f"K{kol_buyers or kol_buys}:{compact_flow_usd(kol_usd)}")
    if parts:
        text = " ".join(parts)
        if len(text) > 13:
            coarse = []
            if sm_buyers or sm_buys or sm_usd:
                coarse.append(
                    f"S{sm_buyers or sm_buys}:{compact_flow_usd(sm_usd, True)}")
            if kol_buyers or kol_buys or kol_usd:
                coarse.append(
                    f"K{kol_buyers or kol_buys}:{compact_flow_usd(kol_usd, True)}")
            text = " ".join(coarse)
        if len(text) > 13:
            text = f"S{fmt_usd(sm_buyers or sm_buys)}/K{fmt_usd(kol_buyers or kol_buys)}"
        return Text(text, style="magenta")
    if sm or kol:
        return Text(f"hold S{sm}/K{kol}", style="magenta")
    sigs = [SIG_MAP.get(int(s), str(s)) for s in
            sorted(set(getattr(tok, "gmgn_signal_types", []) or []))]
    if sigs:
        return Text("sig " + "/".join(sigs[:2]), style="cyan")
    hot = int(getattr(tok, "gmgn_hot_level", 0) or 0)
    return Text(f"H{hot}" if hot else "·", style="yellow" if hot else "dim")


def compact_holders_cell(tok) -> Text:
    sm = int(getattr(tok, "gmgn_smart_degen_count", 0) or 0)
    kol = int(getattr(tok, "gmgn_renowned_count", 0) or 0)
    holders = int(getattr(tok, "gmgn_holder_count", 0) or 0)
    parts = []
    if sm or kol:
        parts.append(f"S{sm}/K{kol}")
    if holders:
        parts.append(f"H{compact_usd(holders)}")
    return Text(" ".join(parts) if parts else "·",
                style="magenta" if sm or kol else "cyan" if holders else "dim")


def compact_heat_cell(tok) -> Text:
    hot = int(getattr(tok, "gmgn_hot_level", 0) or 0)
    visits = int(getattr(tok, "gmgn_visiting_count", 0) or 0)
    sigs = [SIG_MAP.get(int(s), str(s)) for s in
            sorted(set(getattr(tok, "gmgn_signal_types", []) or []))]
    head = f"H{hot}" if hot else f"V{compact_usd(visits)}" if visits else ""
    tail = "/".join(sigs[:2])
    text = f"{head} {tail}".strip() if head or tail else "·"
    return Text(text, style="yellow" if head else "cyan" if tail else "dim")


def compact_risk_cell(tok) -> Text:
    if getattr(tok, "gmgn_is_honeypot", None) is True:
        return Text("HP", style="bold red")
    if getattr(tok, "gmgn_is_wash_trading", None) is True:
        return Text("wash", style="yellow")
    if tok.rug_score is not None and tok.rug_score >= 35:
        return Text(f"rug{tok.rug_score:.0f}",
                    style="red" if tok.rug_score >= 60 else "yellow")
    rug = getattr(tok, "gmgn_rug_ratio", None)
    if rug is not None and rug > 0.3:
        return Text(f"gR{rug:.1f}", style="red")
    if tok.mint_renounced is False or tok.freeze_renounced is False:
        return Text("auth!", style="red")
    return Text("ok", style="green")


def ellipsize_cells(text: str, max_cells: int) -> str:
    text = str(text or "")
    if cell_len(text) <= max_cells:
        return text
    if max_cells <= 1:
        return set_cell_size(text, max(0, max_cells))
    return set_cell_size(text, max_cells - 1) + "…"


def pnl_cell(pct: float) -> Text:
    return Text(f"{'▲' if pct >= 0 else '▼'} {abs(pct):.0f}%",
                style="bold green" if pct >= 0 else "bold red")


def position_source_wallet(reason: str) -> str:
    reason = str(reason or "")
    if reason.startswith("copy:"):
        return reason[5:].split("+", 1)[0]
    if reason.startswith("slow-copy:"):
        return reason[10:].split("+", 1)[0]
    if reason.startswith("inflow:"):
        return reason[7:].split("+", 1)[0]
    return ""


def roster_wallet_for_source(source: str, roster: dict | None = None) -> str:
    if not source or not roster:
        return ""
    if source in roster:
        return source
    matches = [addr for addr in roster if str(addr).startswith(source)]
    return matches[0] if len(matches) == 1 else ""


def position_via(reason: str, roster: dict | None = None) -> str:
    reason = str(reason or "")
    source = position_source_wallet(reason)
    if source:
        wallet = roster_wallet_for_source(source, roster)
        return wallet_nickname(wallet) if wallet else source[:6]
    if reason == "fresh-green":
        return "fresh"
    return reason[:10]


# lane renames only — everything else shows under its own name; the page-6
# money strip additionally folds unfamiliar lanes into "other"
LANE_WORDS = {"conviction": "pile-in", "launch-smart": "launch",
              "manual-ui": "manual"}


def position_lane(reason: str) -> str:
    """The entry lane in the operator's words — 'copy', 'pile-in', …"""
    lane = str(reason or "").split(":", 1)[0] or "?"
    return LANE_WORDS.get(lane, lane)


def shorten_wallet(addr: str) -> str:
    addr = str(addr or "")
    return addr if len(addr) <= 9 else addr[:4] + "…" + addr[-4:]


def position_leader_text(pos, roster: dict | None = None,
                         slow_roster: dict | None = None,
                         tight: bool = False) -> Text:
    """Lane word + shortened leader wallet: 'copy 7cVy…ZQBh'.

    The lane always renders in FULL (the old 10-cell crop printed
    'fresh-gree' / 'explor' garbage); the wallet is the position's own
    recorded leader when present, else the roster match for the reason's
    short code, else the short code itself. Non-leader lanes show just
    the lane word."""
    reason = str(getattr(pos, "reason", "") or "")
    lane = position_lane(reason)
    out = Text(lane, style="cyan")
    wallet = str(getattr(pos, "leader", "") or "")
    if not wallet:
        source = position_source_wallet(reason)
        if source == "explore":     # ':explore' is the probe tag, no wallet
            source = ""
        wallet = (roster_wallet_for_source(source, roster)
                  or roster_wallet_for_source(source, slow_roster)
                  or source)
    if not wallet:
        if reason.endswith(":explore"):
            out.append(" probe", style="bright_black")
        return out
    out.append(" ")
    if len(wallet) > 12:            # a full address — short form, linked
        short = (wallet[:4] + "…" + wallet[-3:] if tight
                 else shorten_wallet(wallet))
        out.append(short,
                   style=Style(color="cyan", bold=True,
                               link=f"https://gmgn.ai/sol/address/{wallet}"))
    else:
        out.append(wallet[:6], style="bold cyan")
    return out


def position_via_text(reason: str, roster: dict | None = None) -> Text:
    source = position_source_wallet(reason)
    wallet = roster_wallet_for_source(source, roster)
    label = position_via(reason, roster)
    if wallet:
        return Text(label, style=Style(color="cyan",
                                       link=f"https://gmgn.ai/sol/address/{wallet}"))
    return Text(label, style="cyan")


def position_badge(pos, roster: dict | None = None,
                   slow_roster: dict | None = None) -> str:
    """Leader tier+hands ('S💎') for positions whose via names a leader.

    The position's own `leader` (full address) wins; inflow's short codes
    fall back to the roster prefix match. Hands frozen at entry beat the
    live row (that's the grade the entry actually trusted). Non-leader
    lanes return '' — no badge noise on fresh-green/launch rows."""
    reason = str(getattr(pos, "reason", "") or "")
    lane = reason.split(":", 1)[0]
    if lane not in ("copy", "slow-copy", "inflow") and reason != "convergence":
        return ""
    leader = str(getattr(pos, "leader", "") or "")
    if not leader:
        leader = roster_wallet_for_source(
            position_source_wallet(reason), roster)
        if not leader:
            leader = roster_wallet_for_source(
                position_source_wallet(reason), slow_roster)
    row = (roster or {}).get(leader) or (slow_roster or {}).get(leader)
    if row is None:                # leader not on any roster we were handed
        return ""                  # (rotated off, or no roster context)
    return leader_badge(row, hands=str(getattr(pos, "leader_hands", "") or ""))


def position_meter(score) -> Text:
    if score is None:
        return Text("▱▱▱▱ ·", style="dim")
    try:
        value = float(score)
    except (TypeError, ValueError):
        return Text("▱▱▱▱ ·", style="dim")
    filled = max(0, min(4, int(round(value / 25.0))))
    style = "green" if value >= 65 else "yellow" if value >= 40 else "red"
    return Text("▰" * filled + "▱" * (4 - filled) + f" {value:.0f}",
                style=style)


def position_risk_cell(pos, score) -> Text:
    if getattr(pos, "risk_flags", None):
        return Text("RUG", style="bold red")
    return position_meter(score)


_PUMP_SUPPLY = 1_000_000_000   # pump.fun family fixed supply → price × supply

def position_mcap_cell(pos, registry: dict | None,
                       price: float | None = None) -> Text:
    """Market cap for the bag — LIVE.

    Primary source is the position's live tracked price × the pump-family
    fixed supply, so a held coin's mcap keeps updating even after it drops off
    the radar (the registry-only read went stale the moment a coin stopped
    being scanned). Falls back to the registry token / FDV, then a dim
    placeholder. No network on the render path.
    """
    cap = 0.0
    if price and price > 0:
        cap = float(price) * _PUMP_SUPPLY
    if cap <= 0:
        tok = (registry or {}).get(getattr(pos, "mint", None))
        if tok is not None:
            cap = (float(getattr(tok, "market_cap_usd", 0.0) or 0.0)
                   or float(getattr(tok, "fdv", 0.0) or 0.0))
    if cap > 0:
        return Text(fmt_usd(cap), style="cyan")
    return Text("·", style="bright_black")


def position_sell_buttons() -> Text:
    actions = Text()
    actions.append("[25]", style="yellow")
    actions.append("  ")
    actions.append("[50]", style="yellow")
    actions.append("  ")
    actions.append("[100]", style="bold red")
    actions.append("  ")
    actions.append("[ALL]", style="bold red")
    return actions


def position_action_buttons() -> Text:
    actions = Text("BUY ", style="bold green")
    actions.append("[BUY]", style="bold green")
    actions.append("  ")
    actions.append("SELL ", style="bold red")
    actions.append_text(position_sell_buttons())
    return actions


def book_action_buttons(kind: str = "position", held: bool = False) -> Text:
    """Visible page-3 controls for the selected holding.

    Bags can be sold manually but cannot be put on HOLD: HOLD disables the
    automated position exit ladder, while a bag already is the remainder left
    to ride its own bag trail.
    """
    actions = position_action_buttons()
    actions.append("  HOLD ", style="bold cyan")
    if kind == "position":
        actions.append("[RELEASE]" if held else "[HOLD]",
                       style="bold cyan")
    else:
        actions.append("[n/a for bag]", style="bright_black")
    return actions


def book_action_bar(selected: dict | None) -> Table:
    """One stable command row: selected target on the left, actions right."""
    selected = selected or {}
    symbol = str(selected.get("symbol") or "no holding")
    kind = str(selected.get("kind") or "position")
    left = Text(f" selected {symbol} · {kind}", style="bright_black")
    grid = Table.grid(expand=True, padding=(0, 0), pad_edge=False)
    grid.add_column(ratio=1, overflow="crop", no_wrap=True)
    grid.add_column(justify="right", no_wrap=True)
    grid.add_row(left, book_action_buttons(kind, bool(selected.get("held"))))
    return grid


def position_pnl_values(pos, prices: dict) -> tuple[float, float]:
    current = prices.get(pos.mint, pos.entry_price)
    pct = pos.pnl_pct(current)
    upnl = pos.unrealized_usd(current)
    row_pnl = float(getattr(pos, "realized_usd", 0.0) or 0.0) + upnl
    return float(pct), float(row_pnl)


def position_remaining_fraction(pos) -> float:
    try:
        realized = abs(float(getattr(pos, "realized_usd", 0.0) or 0.0))
    except (TypeError, ValueError):
        realized = 0.0
    if realized < 1e-9:
        return 1.0
    try:
        entry_price = float(getattr(pos, "entry_price", 0.0) or 0.0)
        qty = float(getattr(pos, "qty", 0.0) or 0.0)
        usd_in = float(getattr(pos, "usd_in", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 1.0
    if entry_price <= 0 or usd_in <= 0:
        return 1.0
    return max(0.0, min(1.0, qty * entry_price / usd_in))


def position_remaining_sol(pos) -> float:
    try:
        return float(getattr(pos, "sol_in", 0.0) or 0.0) * (
            position_remaining_fraction(pos))
    except (TypeError, ValueError):
        return 0.0


def ordered_positions_by_pnl(positions, prices: dict) -> list:
    rows = list(positions.values())
    return sorted(
        rows,
        key=lambda pos: (*position_pnl_values(pos, prices), str(pos.symbol)),
        reverse=True,
    )


def selected_position_for_panel(positions, selected_mint: str | None,
                                prices: dict | None = None):
    rows = (ordered_positions_by_pnl(positions, prices or {})
            if prices is not None else list(positions.values()))
    if selected_mint:
        for pos in rows:
            if pos.mint == selected_mint:
                return pos
    return rows[0] if rows else None


def _row_mint(row) -> str:
    """Mint of a book row — positions are objects, bag rows are dicts, and
    both books share one viewport-follow rule."""
    if isinstance(row, dict):
        return str(row.get("mint") or "")
    return str(getattr(row, "mint", "") or "")


def position_window(rows: list, selected_mint: str | None,
                    max_rows: int | None = None,
                    scroll: int = 0) -> tuple[list, int, int]:
    total = len(rows)
    if not max_rows or max_rows <= 0 or total <= max_rows:
        return rows, 0, total
    max_rows = max(1, int(max_rows))
    scroll = max(0, min(int(scroll or 0), total - max_rows))
    if selected_mint:
        for i, pos in enumerate(rows):
            if _row_mint(pos) == selected_mint:
                if i < scroll:
                    scroll = i
                elif i >= scroll + max_rows:
                    scroll = i - max_rows + 1
                break
    return rows[scroll:scroll + max_rows], scroll, total


def selected_position_summary(selected_pos, prices: dict,
                              scroll: int = 0, visible: int = 0,
                              total: int = 0, badge: str = "") -> Text:
    # ✋HOLD replaces (not extends) the prefix: this cell ellipsizes at
    # narrow widths and the buttons cell is hitbox-mapped — no growth here
    held = selected_pos is not None and getattr(selected_pos, "hold", False)
    out = (Text("✋HOLD ", style="bold yellow") if held
           else Text("selected ", style="bright_black"))
    if selected_pos is None:
        out.append("none", style="dim")
        return out
    current = prices.get(selected_pos.mint, selected_pos.entry_price)
    pct = selected_pos.pnl_pct(current)
    upnl = selected_pos.unrealized_usd(current)
    row_pnl = float(getattr(selected_pos, "realized_usd", 0.0) or 0.0) + upnl
    out.append(str(selected_pos.symbol)[:18], style="bold")
    if badge:
        out.append(f" {badge}", style="bold bright_black")
    out.append("  profit ", style="bright_black")
    out.append_text(pnl_cell(pct))
    out.append(" net ", style="bright_black")
    out.append(f"{row_pnl:+.2f}", style="green" if row_pnl >= 0 else "red")
    remaining = position_remaining_fraction(selected_pos)
    if remaining < 0.999:
        out.append(f"  left {remaining:.0%}", style="yellow")
    if total and visible and total > visible:
        end = min(total, scroll + visible)
        out.append(f"  rows {scroll + 1}-{end}/{total}",
                   style="bright_black")
    return out


def position_trade_controls(selected_pos, prices: dict, *, scroll: int = 0,
                            visible: int = 0, total: int = 0,
                            badge: str = "") -> Table:
    t = Table.grid(expand=True, padding=(0, 1))
    # no_wrap: a wrapped control row would shift every position row down one
    # line and break the mouse row-mapping (LANES panel narrows this panel)
    t.add_column(ratio=1, overflow="ellipsis", no_wrap=True)
    t.add_column(justify="right", no_wrap=True)
    t.add_row(selected_position_summary(selected_pos, prices, scroll,
                                        visible, total, badge),
              position_action_buttons())
    return t


def trade_lanes_width(width: int) -> int:
    """Columns the page-1 LANES side panel takes (0 = panel hidden).

    Mouse hitboxes for the positions controls are computed against the
    POSITIONS panel width — callers subtract this before mapping clicks."""
    return LANES_W if width >= LANES_AT else 0


LANE_STATE_STYLES = {
    "hunting": ("✓ hunting", "green"),
    "armed": ("✓ armed", "green"),
    "parked": ("🌧 parked", "yellow"),
    "warmup": ("… warmup", "bright_black"),
    "full": ("■ full", "yellow"),
    "budget": ("■ budget", "yellow"),
    "off": ("· off", "bright_black"),
}


def lane_state_text(state: str) -> Text:
    label, style = LANE_STATE_STYLES.get(str(state or ""), (str(state), "dim"))
    return Text(label, style=style)


def lane_hit_text(hit, bar) -> Text:
    if not hit or not hit[1]:
        return Text("—", style="dim")
    rate, n = float(hit[0]), int(hit[1])
    if bar is None:
        style = "cyan"
    else:
        style = "green" if rate >= float(bar) else "red"
    return Text(f"{rate:.0%}/{n}", style=style)


def lanes_panel(lanes: dict) -> Group:
    """Page-1 side panel: one row per entry lane — live state, the lane's
    own recent hit rate, and its loudest block reason from the audit tail.
    Answers "why is it (not) buying right now?" without opening decisions.jsonl."""
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 1), header_style="bold bright_black")
    # measured content budget inside the 52-col panel: 38 cells
    cols = (("lane", "left", 11), ("state", "left", 9),
            ("hit60", "right", 7), ("block 15m", "left", 11))
    labels = {"launch-smart": "launch-sm"}
    for name, justify, width in cols:
        t.add_column(name, width=width, no_wrap=True, justify=justify,
                     overflow="ellipsis" if name.startswith("block") else "crop")
    for row in lanes.get("rows") or []:
        lane = str(row.get("lane", "?"))
        t.add_row(Text(labels.get(lane, lane)[:11], style="bold"),
                  lane_state_text(row.get("state")),
                  lane_hit_text(row.get("hit"), row.get("bar")),
                  Text(str(row.get("block") or "·"),
                       style="yellow" if row.get("block") else "dim"))
    if not lanes.get("rows"):
        t.add_row(Text("no lanes", style="dim"), "", "", "")
    book = lanes.get("book") or {}
    line = Text()
    line.append(" book ", style="bright_black")
    open_n = int(book.get("open", 0))
    max_n = int(book.get("max", 0))
    line.append(f"{open_n}/{max_n} open",
                style="yellow" if max_n and open_n >= max_n else "bold")
    line.append("  ·  day ", style="bright_black")
    spent = float(book.get("spent", 0.0))
    budget = float(book.get("budget", 0.0))
    line.append(f"{spent:.1f}/{budget:.0f} SOL",
                style="yellow" if budget and spent >= budget else "bold")
    # SIGNALS strip: the loud stuff at a glance — flags, pile-ins, golds
    sig_lines = []
    now = time.time()
    for s in lanes.get("signals") or []:
        age_min = max(0.0, (now - float(s.get("t") or now)) / 60)
        age = (f"{age_min:.0f}m" if age_min < 90
               else f"{age_min / 60:.1f}h")
        ln = Text(f" {s.get('icon', '·')} ")
        ln.append(f"{str(s.get('sym', '?'))[:10]:<10} ", style="bold")
        ln.append(f"{str(s.get('what', ''))[:16]:<16}", style="magenta")
        ln.append(f" {age}", style="bright_black")
        sig_lines.append(ln)
    if sig_lines:
        sig_head = Text(" SIGNALS ", style="bold bright_black")
        sig_head.append("🌕 flag · ⚡ pile-in · 💎 gold", style="bright_black")
        sig_block = [sig_head, *sig_lines]
    else:
        sig_block = []
    # side panel is hitbox-free: the safe home for the keymap hint
    hint = Text(" h ", style="bold yellow")
    hint.append("✋hold selected — bot exits stand down", style="bright_black")
    return Group(t, line, *sig_block, hint)


def trade_position_max_rows(width: int, height: int) -> int:
    if width >= WIDE_AT:
        radar_rows = max(5, min(12, height - 18))
        lower_rows = max(5, height - radar_rows - 8)
    else:
        lower_rows = max(3, height // 4)
    return max(1, lower_rows - 5)


# ----------------------------------------------------------------- panels

def _smart_split(tok, roster=None) -> tuple[int, int] | None:
    """(roster_n, watch_n) of OUR wallets in the coin, or None = unknown.

    Daemon-stamped counts win (tok.in_roster/in_watch — streamed buys
    included, published in radar.json since 2026-08-04). Older snapshots
    fall back to splitting the smart_buyers wallet set against the roster;
    a count-only placeholder set (ints) or a missing roster stays UNKNOWN —
    claiming 'watch' for a roster wallet would lie."""
    r_n = getattr(tok, "in_roster", None)
    w_n = getattr(tok, "in_watch", None)
    if r_n is not None and w_n is not None:
        return int(r_n), int(w_n)
    rset = set(roster or ())
    known = all(isinstance(w, str) for w in tok.smart_buyers)
    if not rset or not known:
        return None
    copy_n = sum(1 for w in tok.smart_buyers if w in rset)
    return copy_n, len(tok.smart_buyers) - copy_n


def smart_total(tok) -> int:
    """How many of our wallets are in the coin (0 when nothing is known)."""
    r_n = getattr(tok, "in_roster", None)
    w_n = getattr(tok, "in_watch", None)
    if r_n is not None and w_n is not None:
        return int(r_n) + int(w_n)
    return len(tok.smart_buyers)


def radar_smart_cell(tok, roster=None) -> Text:
    """The roster+watch column cell — '2+5' under a `roster+watch` header.

    First number = copy-roster wallets in the coin (we follow them),
    second = watch-only tracked wallets (watch tier / sensors / slow /
    graded proven off the tape). The column HEADER is the legend — no
    cryptic single letters (owner ruling 2026-08-04). Unknown split
    (pre-fix snapshot) says 'smart N' and claims no split."""
    total = smart_total(tok)
    if not total:
        return Text("", style="dim")
    split = _smart_split(tok, roster)
    if split is None:
        return Text(f"smart {total}", style="magenta")
    copy_n, watch_n = split
    out = Text()
    out.append(str(copy_n), style="bold magenta")
    out.append("+", style="bright_black")
    out.append(str(watch_n), style="cyan")
    return out


def radar_smart_badge(tok, roster=None) -> str:
    """Compact tracked-wallet badge for tight tables — '🧠2 👀1'.

    🧠 = copyable roster wallets, 👀 = watch-only. 👀 (U+1F440) replaces
    the old 👁 (U+1F441): 👁 is East-Asian-Width Neutral so terminals
    disagree on its cell width and the row misaligns/crops; 👀 is
    unambiguously wide."""
    total = smart_total(tok)
    if not total:
        return ""
    split = _smart_split(tok, roster)
    if split is None:
        return f" 🧠{total}"        # no roster / count-only: no split claim
    copy_n, watch_n = split
    parts = []
    if copy_n:
        parts.append(f"🧠{copy_n}")
    if watch_n:
        parts.append(f"👀{watch_n}")
    return " " + " ".join(parts)


# a dedicated roster+watch column needs ~16 extra cells; below this width
# the wide table is already squeezed (fixed cols sum past the terminal)
# and the compact 🧠/👀 badge rides the token cell instead
SMART_COL_AT = 150


def radar_table(tokens, wide: bool, max_rows: int = 12,
                roster=None, width: int = 0) -> Table:
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 1), header_style="bold bright_black")
    token_width = 15 if wide else 13
    smart_col = wide and width >= SMART_COL_AT
    cols = [("", 2), ("token", token_width)]
    if smart_col:
        # the header IS the legend: first number = copy-roster wallets in
        # the coin, second = watch-only tracked wallets
        cols.append(("roster+watch", 14))
    if wide:
        cols.append(("spark", 8))
    cols.extend([("scr", 5),
                 ("5m", 7), ("30m", 7), ("1h", 7)])
    if wide:
        cols.append(("Δscr", 5))
        cols.append(("S/M", 7))
    cols.extend([("liq", 7 if wide else 8), ("mcap", 8),
                 ("vol5", 7 if wide else 8), ("age", 6),
                 ("exit", 4 if wide else 5), ("risk", 10 if wide else 9)])
    for name, w in cols:
        t.add_column(name, width=w, no_wrap=True,
                     justify="right" if name in ("scr", "5m", "30m", "1h",
                                                 "Δscr", "S/M", "liq", "mcap",
                                                 "vol5", "age", "exit")
                     else "left",
                     overflow="crop" if name in ("", "spark") else "ellipsis")
    for tok in tokens[:max_rows]:
        trip = (f"{tok.roundtrip_pct:.0f}" if tok.roundtrip_pct is not None
                else "·")
        name = tok.symbol if any(ch.isalnum() for ch in tok.symbol) \
            else tok.mint[:6] + "…"
        smart_count = smart_total(tok)
        compact_gmgn = gmgn_cell(tok, compact=True) if not wide else Text()
        include_compact = not smart_count or compact_gmgn.plain != "·"
        # with a dedicated words column the token cell carries no badge;
        # squeezed-wide and narrow keep the compact 🧠/👀 suffix
        smart_badge = "" if smart_col else radar_smart_badge(tok, roster)
        suffix_width = cell_len(smart_badge)
        if include_compact:
            suffix_width += cell_len(compact_gmgn.plain)
        if smart_count and include_compact and suffix_width >= token_width:
            include_compact = False
            suffix_width = cell_len(smart_badge)
        name_width = max(1, token_width - suffix_width)
        sym = Text(ellipsize_cells(name, name_width), style="bold")
        if smart_badge:
            sym.append(smart_badge, style="magenta")
        if not wide and include_compact:
            sym.append_text(compact_gmgn)
        row = [verdict_cell(tok), sym]
        if smart_col:
            row.append(radar_smart_cell(tok, roster))
        if wide:
            row.append(trend_cell(tok))
        row.extend([score_cell(tok.score),
               move_cell(tok.chg_m5), move_cell(tok.chg_m30),
               move_cell(tok.chg_h1)])
        if wide:
            row.append(score_delta_cell(tok))
            row.append(Text(f"{tok.safety:.0f}/{tok.momentum:.0f}",
                            style="dim"))
        row.extend([fmt_usd(tok.liquidity_usd), fmt_mcap(tok),
                    fmt_usd(tok.vol_m5), fmt_age(tok.age_min), trip,
                    risk_cell(tok)])
        t.add_row(*row)
    if not tokens:
        t.add_row(*[""] * (len(cols) - 1), Text("scanning…", style="dim"))
    return t


def intel_table(tokens, wide: bool, max_rows: int = 12,
                source_context: bool = False) -> Table:
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 1 if wide else 0),
              header_style="bold bright_black")
    if not wide:
        if source_context:
            cols = [("token", "left", 10), ("scr", "right", 3),
                    ("mcap", "right", 8), ("5m", "right", 7),
                    ("30m", "right", 7), ("1h", "right", 7),
                    ("gmgn flow", "left", 20), ("holders", "left", 13),
                    ("heat", "left", 18), ("risk", "left", 7)]
            for name, justify, width in cols:
                t.add_column(name, width=width, no_wrap=True, justify=justify,
                             overflow="crop")
            t.add_column("why", no_wrap=True, overflow="ellipsis", ratio=1)
            for tok in tokens[:max_rows]:
                name = tok.symbol if any(ch.isalnum() for ch in tok.symbol) \
                    else tok.mint[:6]
                row = [Text(name[:10], style="bold"), score_cell(tok.score),
                       fmt_mcap(tok), move_cell(tok.chg_m5),
                       move_cell(tok.chg_m30), move_cell(tok.chg_h1),
                       gmgn_cell(tok), gmgn_holders_cell(tok),
                       gmgn_heat_cell(tok), compact_risk_cell(tok)]
                row.append(source_cell(tok))
                t.add_row(*row)
            if not tokens:
                t.add_row(*[""] * len(cols), Text("scanning", style="dim"))
            return t

        cols = [("token", "left", 10), ("scr", "right", 3),
                ("cap", "right", 8), ("5/30/1h", "right", 13),
                ("flow", "left", 13), ("hold", "left", 11),
                ("heat", "left", 12), ("risk", "left", 5)]
        for name, justify, width in cols:
            t.add_column(name, width=width, no_wrap=True, justify=justify,
                         overflow="crop")
        for tok in tokens[:max_rows]:
            name = tok.symbol if any(ch.isalnum() for ch in tok.symbol) \
                else tok.mint[:6]
            t.add_row(Text(name[:10], style="bold"), score_cell(tok.score),
                      fmt_mcap(tok), compact_moves_cell(tok),
                      compact_gmgn_flow_cell(tok), compact_holders_cell(tok),
                      compact_heat_cell(tok), compact_risk_cell(tok))
        if not tokens:
            t.add_row(*[""] * (len(cols) - 1), Text("scanning", style="dim"))
        return t

    cols = [("", 2), ("token", 17 if wide else 13), ("scr", 5),
            ("mcap", 8), ("5m", 7), ("30m", 7), ("1h", 7),
            ("gmgn flow", 24 if wide else 16), ("holders", 13),
            ("heat", 16 if wide else 10), ("risk", 13 if wide else 9)]
    if wide:
        cols.append(("why", None))
    for name, w in cols:
        t.add_column(name, width=w, no_wrap=True,
                     justify="right" if name in ("scr", "mcap", "5m", "30m",
                                                 "1h")
                     else "left")
    for tok in tokens[:max_rows]:
        name = tok.symbol if any(ch.isalnum() for ch in tok.symbol) \
            else tok.mint[:6] + "…"
        sym = Text(name[:12], style="bold")
        row = [tok.verdict, sym, score_cell(tok.score), fmt_mcap(tok),
               move_cell(tok.chg_m5), move_cell(tok.chg_m30),
               move_cell(tok.chg_h1), gmgn_cell(tok),
               gmgn_holders_cell(tok), gmgn_heat_cell(tok), risk_cell(tok)]
        if wide:
            row.append(source_cell(tok))
        t.add_row(*row)
    if not tokens:
        t.add_row(*[""] * (len(cols) - 1), Text("scanning…", style="dim"))
    return t


def positions_panel(trader, prices: dict, now: float | None = None,
                    roster: dict | None = None,
                    selected_mint: str | None = None,
                    max_rows: int | None = None,
                    scroll: int = 0,
                    token_registry: dict | None = None,
                    slow_roster: dict | None = None,
                    width: int | None = None) -> Group:
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 0), header_style="bold bright_black")
    # via wants lane word + shortened wallet + tier badge
    # ('convergence 7cVy…ZQBh S💎' = 25); when the caller tells us the
    # panel width, via takes only what's left AFTER the money columns
    # (73 cells) — the leader display flexes, the numbers never crop.
    # roster+watch (12 cells, same split as the radar column) rides along
    # only when the via still gets its 11-cell minimum after paying for it.
    # the column asks for 13 cells for its 12-char header: rich's expand
    # distribution shaves a cell off a tight table, and a shaved header
    # read 'roster+watc' (render-verified at 101-115 cols)
    smart_col = width is not None and int(width) - 4 - 73 - 13 >= 11
    if width is not None:
        via_width = max(11, min(25, int(width) - 4 - 73
                                - (13 if smart_col else 0)))
    else:
        via_width = 25 if (roster or slow_roster) else 6
    tight_via = via_width < 25
    cols = (("token", "left", 10), ("via", "left", via_width),
            *((("roster+watch", "left", 13),) if smart_col else ()),
            ("conv", "left", 8), ("mcap", "right", 7),
            ("SOL", "right", 5),
            ("left", "right", 5),
            ("entry", "right", 9), ("now", "right", 9),
            ("pnl", "right", 6), ("net$", "right", 8),
            ("held", "right", 6))
    for name, j, width in cols:
        t.add_column(name, justify=j, no_wrap=True, width=width,
                     overflow="crop")
    conv = getattr(trader, "conv_scores", {}) or {}
    ts = time.time() if now is None else now
    selected_pos = selected_position_for_panel(
        trader.positions, selected_mint, prices)
    selected_mint = selected_pos.mint if selected_pos is not None else None
    # evidence card for the selected position — rendered BELOW the table so
    # the click row-mapping (rows counted from the panel top) is untouched;
    # the row budget shrinks instead so the card is never layout-cropped.
    # Only shown when the position carries known evidence (pre-evidence
    # positions render nothing and keep the full row budget).
    card_lines = []
    if selected_pos is not None:
        ev = getattr(selected_pos, "evidence", None)
        if isinstance(ev, dict) and any(v is not None for v in ev.values()):
            card_lines = evidence_card(selected_pos,
                                       prices.get(selected_pos.mint))
    if card_lines and max_rows:
        max_rows = max(1, int(max_rows) - len(card_lines))
    all_positions = ordered_positions_by_pnl(trader.positions, prices)
    visible_positions, scroll, total_positions = position_window(
        all_positions, selected_mint, max_rows, scroll)
    for pos in visible_positions:
        current = prices.get(pos.mint, pos.entry_price)
        pct = pos.pnl_pct(current)
        upnl = pos.unrealized_usd(current)
        row_pnl = float(getattr(pos, "realized_usd", 0.0) or 0.0) + upnl
        c = conv.get(pos.mint)
        risk_flags = getattr(pos, "risk_flags", []) or []
        pnl_style = "red" if risk_flags else (
            "green" if row_pnl >= 0 else "red")
        symbol = f">{pos.symbol}" if pos.mint == selected_mint else pos.symbol
        if getattr(pos, "hold", False):
            symbol = f"✋{symbol}"        # operator HOLD: bot exits stand down
        remaining = position_remaining_fraction(pos)
        left_label = f"{remaining:.0%}" if remaining < 0.999 else ""
        via = position_leader_text(pos, roster, slow_roster, tight=tight_via)
        badge = position_badge(pos, roster, slow_roster)
        if badge:
            via.append(f" {badge}", style="bold bright_black")
        smart_cells = ()
        if smart_col:
            tok = (token_registry or {}).get(pos.mint)
            smart_cells = (radar_smart_cell(tok, roster)
                           if tok is not None else Text("", style="dim"),)
        t.add_row(Text(symbol[:10],
                       style="bold yellow" if getattr(pos, "hold", False)
                       else "bold"),
                  via,
                  *smart_cells,
                  position_risk_cell(pos, c),
                  position_mcap_cell(pos, token_registry, current),
                  f"{position_remaining_sol(pos):.2f}",
                  Text(left_label, style="yellow"),
                  fmt_price(pos.entry_price),
                  fmt_price(current), pnl_cell(pct),
                  Text(f"{row_pnl:+.2f}", style=pnl_style),
                  fmt_age((ts - pos.opened) / 60))
    if not trader.positions:
        t.add_row(Text("no open", style="dim"),
                  Text("positions", style="dim"),
                  Text("hunting", style="dim"),
                  "", "", "", "", "", "", "", "")
    sel_badge = (position_badge(selected_pos, roster, slow_roster)
                 if selected_pos is not None else "")
    card = [Text(ln,
                 style=("yellow" if i == 0 and ln.startswith("⚠") else
                        "green" if i == 0 and ln.startswith("✓") else
                        "bright_black"),
                 no_wrap=True, overflow="crop")
            for i, ln in enumerate(card_lines)]
    return Group(position_trade_controls(
        selected_pos, prices, scroll=scroll, visible=len(visible_positions),
        total=total_positions, badge=sel_badge), t, *card)


# ---------------------------------------------- page 2: the open book
# The full-length POSITIONS page: every open position, one row each, no
# corner-panel truncation. Money columns are fixed and never crop; the
# via column flexes; optional columns join in priority order only while
# the terminal width pays for them (same drop-ladder discipline as the
# page-1 panel and the radar table).

def ordered_positions_by_open_pnl(positions, prices: dict) -> list:
    """Page-3 order: biggest open (unrealized) dollars first — the money
    on the table ranks the table. Ties fall to net, then name."""
    def key(pos):
        current = (prices or {}).get(pos.mint, pos.entry_price)
        upnl = pos.unrealized_usd(current)
        net = float(getattr(pos, "realized_usd", 0.0) or 0.0) + upnl
        return (upnl, net, str(pos.symbol))
    return sorted(positions.values(), key=key, reverse=True)


def position_contract_text(pos) -> Text:
    """Two-contract exit system column: the contract in force plus the
    paper A/B arm once dealt. Never qualified renders a dim dot — the
    column claims nothing it does not know."""
    arm = str(getattr(pos, "whale_arm", "") or "").upper()
    if (getattr(pos, "contract", "") or "") == "whale":
        out = Text("whale", style="bold cyan")
    elif arm:
        out = Text("normal", style="bright_black")
    else:
        return Text("·", style="bright_black")
    if arm:
        out.append(f" {arm}", style="magenta")
    return out


def position_guard_text(pos, exits=None) -> Text:
    """The next protective line under the position, in plain words.

    Mirrors the exit ladder's guard order (trader._exit_ladder): a
    rug-marked row rides the rug reflexes; HOLD leaves only the rug
    reflexes armed; the whale ratchet and the break-even lock floor at
    entry; a banked position trails its peak (whale wide 55, blow-off
    tight 25, slow 45); everything else sits on the stop."""
    def knob(name, default):
        try:
            return float(getattr(exits, name, default))
        except (TypeError, ValueError):
            return float(default)
    if getattr(pos, "risk_flags", None):
        return Text("rug watch", style="bold red")
    if getattr(pos, "hold", False):
        return Text("rug only", style="yellow")
    reason = str(getattr(pos, "reason", "") or "")
    trail = (knob("slow_trail_pct", 45) if reason.startswith("slow-copy")
             else knob("trail_pct", 30))
    if (getattr(pos, "contract", "") == "whale"
            and getattr(pos, "took_profit", False)
            and getattr(pos, "took_early", False)):
        trail = knob("whale_trail_pct", 55)
    if getattr(pos, "blowoff_fired", False):
        trail = min(trail, knob("blowoff_trail_pct", 25))
    entry = float(getattr(pos, "entry_price", 0.0) or 0.0)
    peak = float(getattr(pos, "peak_price", 0.0) or 0.0)
    ratchet = (getattr(pos, "contract", "") == "whale"
               and entry > 0 and peak >= 2.0 * entry)
    if getattr(pos, "took_profit", False) \
            or getattr(pos, "blowoff_fired", False):
        # the trail is live; show the ratchet floor only when it sits
        # ABOVE the trail line (then it is the one that fires first)
        if ratchet and entry >= peak * (1 - trail / 100.0):
            return Text("floor entry", style="bold green")
        return Text(f"trail {trail:.0f}%", style="cyan")
    if ratchet or getattr(pos, "be_armed", False):
        return Text("floor entry", style="bold green")
    stop = (-abs(knob("relook_stop_pct", 40))
            if reason.startswith(("re-look", "second-look"))
            else knob("stop_loss_pct", -35))
    return Text(f"stop {stop:.0f}%", style="bright_black")


def position_flags_text(pos) -> Text:
    """One word of standing: operator-bought / golden signal / held.
    HOLD also rides the ✋ token prefix, so `manual` and `golden` win
    the single cell when both apply."""
    reason = str(getattr(pos, "reason", "") or "")
    lane = reason.split(":", 1)[0]
    if lane in ("manual", "manual-ui"):
        return Text("manual", style="bold yellow")
    if reason == "convergence" or lane == "conviction":
        return Text("golden", style="bold yellow")
    if getattr(pos, "hold", False):
        return Text("held", style="yellow")
    return Text("", style="dim")


_BOOK_VIA_MIN, _BOOK_VIA_MAX = 11, 25
# two cells left unspent so rich's expand pads instead of shaving the last
# column (see positions_book_cols) — mirrors _BAGS_SLACK
_BOOK_SLACK = 2
# always-on columns (money never crops; the visible SELL affordance never
# crops either — owner ruling 2026-08-09 "sell options must be visible");
# via width 0 = flex placeholder
# NOTE: `sell` is 10 wide for 9-char content ("25/50/100") on purpose —
# rich's expand rounding can shave one cell off a column whose content
# exactly fills it (render-verified: a 9-wide sell read "25/50/10"), so the
# spare cell keeps the control whole at every width.
_BOOK_CORE = (("token", "left", 10), ("via", "left", 0),
              ("SOL", "right", 5),
              ("in$", "right", 6), ("entry", "right", 9),
              ("now", "right", 9), ("pnl", "right", 7),
              ("open$", "right", 8), ("held", "right", 5),
              ("guard", "left", 12), ("sell", "left", 10))
# priority order: each joins only while the width still pays for it. conv
# (the risk score) yields first on a tight bar so the sell control stays.
_BOOK_OPTIONAL = (("conv", "left", 8), ("contract", "left", 9),
                  ("flags", "left", 7), ("left", "right", 5),
                  ("mcap", "right", 7), ("roster+watch", "left", 13),
                  ("net$", "right", 8))
_BOOK_ORDER = ("token", "via", "contract", "conv", "roster+watch", "mcap",
               "SOL", "in$", "left", "entry", "now", "pnl", "open$",
               "net$", "held", "guard", "sell", "flags")


def positions_book_cols(width: int) -> list[tuple[str, str, int]]:
    """(name, justify, width) columns for the page-2 book at this width.

    Two slack cells stay unspent on purpose (the same guard bags_book_cols
    carries): when the fixed widths sum to exactly the panel interior,
    rich's expand distribution shaves a cell off the LAST column and
    mid-chops a word — render-verified at 100 wide, where the new `sell`
    control read `25/50/10`. Budgeting against `usable - slack` and letting
    `via` flex only up to that leaves rich padding, never shaving."""
    usable = max(60, int(width or 0) - 6)
    budget = usable - _BOOK_SLACK
    picked = {name: (just, w) for name, just, w in _BOOK_CORE}
    spent = sum(w for _, _, w in _BOOK_CORE) + _BOOK_VIA_MIN
    for name, just, w in _BOOK_OPTIONAL:
        if spent + w <= budget:
            picked[name] = (just, w)
            spent += w
    via_w = min(_BOOK_VIA_MAX, budget - (spent - _BOOK_VIA_MIN))
    picked["via"] = ("left", max(_BOOK_VIA_MIN, via_w))
    return [(name, *picked[name]) for name in _BOOK_ORDER if name in picked]


def positions_book_table(trader, prices: dict, *, roster=None,
                         slow_roster=None, token_registry=None,
                         width: int = 0, max_rows: int | None = None,
                         scroll: int = 0, now: float | None = None,
                         selected_mint: str | None = None,
                         visible_rows: list | None = None,
                         total_rows: int | None = None):
    """Every open position, one row each — the page-2 table.

    `selected_mint` marks the arrow-key selection: the row gets a `>`
    on the token cell and a background tint, and the window follows it
    (position_window keeps the selected row inside the visible slice).
    Returns (table, shown, total, clamped_scroll)."""
    cols = positions_book_cols(width)
    names = [c[0] for c in cols]
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 0), header_style="bold bright_black")
    for name, just, w in cols:
        t.add_column(name, justify=just, no_wrap=True, width=w,
                     overflow="crop")
    conv = getattr(trader, "conv_scores", {}) or {}
    exits = getattr(getattr(trader, "cfg", None), "exits", None)
    ts = time.time() if now is None else now
    via_w = next(w for n, _, w in cols if n == "via")
    # biggest GAIN first — winners at the top, losers at the bottom (owner
    # ruling 2026-08-09), so nothing important hides below the fold
    rows = ordered_positions_by_pnl(
        getattr(trader, "positions", {}) or {}, prices)
    if visible_rows is None:
        visible, scroll, total = position_window(
            rows, selected_mint, max_rows, scroll)
    else:
        visible = list(visible_rows)
        total = len(rows) if total_rows is None else int(total_rows)
    for pos in visible:
        selected = selected_mint is not None and pos.mint == selected_mint
        current = (prices or {}).get(pos.mint, pos.entry_price)
        pct = pos.pnl_pct(current)
        upnl = pos.unrealized_usd(current)
        net = float(getattr(pos, "realized_usd", 0.0) or 0.0) + upnl
        remaining = position_remaining_fraction(pos)
        in_usd = float(getattr(pos, "usd_in", 0.0) or 0.0) * remaining
        held = getattr(pos, "hold", False)
        symbol = (("✋" if held else "") + (">" if selected else "")
                  + str(pos.symbol))
        via = position_leader_text(pos, roster, slow_roster,
                                   tight=via_w < _BOOK_VIA_MAX)
        badge = position_badge(pos, roster, slow_roster)
        if badge:
            via.append(f" {badge}", style="bold bright_black")
        tok = (token_registry or {}).get(pos.mint)
        cells = {
            "token": Text(symbol[:10],
                          style="bold yellow" if held else "bold"),
            "via": via,
            "contract": position_contract_text(pos),
            "conv": position_risk_cell(pos, conv.get(pos.mint)),
            "roster+watch": (radar_smart_cell(tok, roster)
                             if tok is not None else Text("", style="dim")),
            "mcap": position_mcap_cell(pos, token_registry, current),
            "SOL": f"{position_remaining_sol(pos):.2f}",
            "in$": f"${in_usd:,.0f}",
            "left": Text(f"{remaining:.0%}" if remaining < 0.999 else "",
                         style="yellow"),
            "entry": fmt_price(pos.entry_price),
            "now": fmt_price(current),
            "pnl": pnl_cell(pct),
            "open$": Text(f"{upnl:+.2f}",
                          style="green" if upnl >= 0 else "red"),
            "net$": Text(f"{net:+.2f}",
                         style="green" if net >= 0 else "red"),
            "held": fmt_age((ts - pos.opened) / 60),
            "guard": position_guard_text(pos, exits),
            # the VISIBLE sell affordance: every row shows it can be sold and
            # the fractions the typed `sell <ticker> [25|50|100%]` takes. The
            # hold state already shows as ✋ on the token; a held row still
            # sells by hand, so the control stays live.
            "sell": Text("25/50/100", style="cyan"),
            "flags": position_flags_text(pos),
        }
        t.add_row(*[cells[n] for n in names],
                  style="on grey19" if selected else None)
    if not rows:
        empty = {n: Text("", style="dim") for n in names}
        empty["token"] = Text("no open", style="dim")
        empty["via"] = Text("positions", style="dim")
        empty["conv"] = Text("hunting", style="dim")
        t.add_row(*[empty[n] for n in names])
    return t, len(visible), total, scroll


def micro_bag_rows(trader, prices: dict) -> list[dict]:
    """Kept remainders ranked by what they are worth at mark right now.

    WHERE THE MARK COMES FROM (checked 2026-08-05, not assumed): the
    attach viewer's `prices` dict is primed for OPEN POSITIONS ONLY —
    `refresh_prices()` fetches `trader.positions` and nothing else — so it
    does not price bag mints and cannot be the source here. The DAEMON
    does price them: `_price_fill_mints()` puts every micro_bag mint on
    the scan's batch-price list, `Trader._fill_bag_prices()` then asks the
    ROUTER for every bag the batch missed, and `_sweep_micro_bags()`
    writes the result back to each bag as `last_px` + `last_px_t` before
    `trader.save()` publishes it. That state file is exactly what this
    page already polls, so the marks here are the daemon's live ones.

    The router step is why the marks are live at all. Measured 2026-08-05
    on the book: Jupiter's batch `/price/v3` returned NOTHING for the 26
    bags whose marks had gone dark ($242 of $433 at mark, the top bag 21h
    stale) while `jup_quote` routed a sell for every one of them — the
    price API simply does not index most micro-caps. Those bags were on
    the 24h clock to a false $0.

    `prices` still wins when it happens to hold the mint (a bag whose coin
    is also open), and every row carries `px_age_s` plus the router's
    verdict (`route`, `no_route_s`) so the page can show which marks are
    old, and which bags are actually near a write-off, instead of
    implying they are all live."""
    out = []
    now = time.time()
    for mint, b in (getattr(trader, "micro_bags", None) or {}).items():
        try:
            qty = float(b.get("qty") or 0.0)
            keep = float(b.get("keep_px") or 0.0)
            live = float((prices or {}).get(mint) or 0.0)
            last = float(b.get("last_px") or 0.0)
            px = live or last
            peak = float(b.get("peak") or 0.0)
            kept_at = float(b.get("t") or 0.0)
            px_t = float(b.get("last_px_t") or 0.0)
            no_route_since = float(b.get("no_route_since") or 0.0)
        except (TypeError, ValueError, AttributeError):
            continue
        route = str(b.get("route") or "")
        out.append({"mint": mint,
                    "symbol": str(b.get("symbol") or mint[:6]),
                    "kind": str(b.get("kind") or "micro"),
                    "qty": qty,
                    "px": px,
                    "keep_px": keep,
                    "peak": peak,
                    "mark": qty * px,
                    "mult": (px / keep) if keep > 0 else None,
                    "peak_mult": (peak / keep) if keep > 0 else None,
                    # live feed or the daemon's stamp — the page says which
                    "px_live": bool(live),
                    "px_age_s": (0.0 if live
                                 else (now - px_t) if px_t else None),
                    # the router's last word, and how long it has been "no
                    # route" — the ONLY clock that can zero a bag
                    "route": route,
                    "no_route_s": ((now - no_route_since)
                                   if no_route_since else None),
                    "arm": str(b.get("whale_arm") or ""),
                    "whale_key": str(b.get("whale_key") or ""),
                    "from": str(b.get("from") or ""),
                    "paper_exit_pending": b.get("paper_exit_pending"),
                    "kept_at": kept_at})
    out.sort(key=lambda r: r["mark"], reverse=True)
    return out


def bag_trail_pct(trader) -> float:
    """The trail every bag rides, off its post-keep peak (trader
    `_sweep_micro_bags`). One knob, read from the live config."""
    exits = getattr(getattr(trader, "cfg", None), "exits", None)
    try:
        return float(getattr(exits, "micro_bag_trail_pct", 40) or 40)
    except (TypeError, ValueError):
        return 40.0


BAG_DEAD_AFTER_H = 24      # trader books a bag with no print for 24h at ZERO


def bag_next_action_text(row: dict, trail_pct: float) -> Text:
    """What happens to this bag next, in words — the trail line it rides
    and how far the price may fall before the sweep sells it.

    Two clocks run on a bag and the nearer one is the truth: the trail
    (sell at `peak × (1 - trail)`) and the dead-route rule (24h of
    VERIFIED no route books it at ZERO). When the write-off clock is the
    binding one, it is the one that shows — a bag about to be written off
    must not render a comfortable-looking cushion.

    The write-off clock reads `no_route_s`, NOT price age (fixed
    2026-08-05). Those are different facts: the daemon's batch price API
    drops most micro-caps, so a stale mark is usually our own blind spot
    and no longer zeroes anything. Warning on price age would have cried
    wolf on 26 live bags. A stale mark still says so, quietly, through the
    px_age column beside this one."""
    no_route_s = row.get("no_route_s")
    if (row.get("route") == "dead" and no_route_s is not None
            and no_route_s >= (BAG_DEAD_AFTER_H - 4) * 3600):
        left_h = BAG_DEAD_AFTER_H - no_route_s / 3600.0
        if left_h <= 0:
            return Text("no route · books zero", style="bold red")
        return Text(f"no route · zero in {left_h:.0f}h", style="bold red")
    peak, px = row.get("peak") or 0.0, row.get("px") or 0.0
    if peak <= 0 or px <= 0:
        return Text("·", style="bright_black")
    line = peak * (1 - trail_pct / 100.0)
    if px <= line:
        return Text(f"trail {trail_pct:.0f}% · selling", style="bold yellow")
    room = (px / line - 1.0) * 100.0
    return Text(f"trail {trail_pct:.0f}% · {room:.0f}% left",
                style="cyan" if room >= 10 else "yellow")


def bag_lane_text(row: dict) -> Text:
    """Source lane, only where one was actually recorded. Bags carry the
    two-contract arm and the key that opened the door; most of the book
    predates those fields and renders an honest dot rather than a guess."""
    arm = str(row.get("arm") or "").upper()
    key = str(row.get("whale_key") or "")
    if not arm and not key:
        return Text("·", style="bright_black")
    out = Text()
    if key:
        out.append(f"whale {key}", style="bright_black")
    if arm:
        if out.plain:
            out.append(" ")
        out.append(arm, style="magenta")
    return out


def bag_mark_age_text(row: dict) -> Text:
    """How old this bag's price print is — the honesty column. A live
    feed hit reads `live`; everything else shows the daemon stamp's age."""
    if row.get("px_live"):
        return Text("live", style="green")
    age_s = row.get("px_age_s")
    if age_s is None:
        return Text("?", style="bright_black")
    hours = age_s / 3600.0
    return Text(fmt_age(age_s / 60.0),
                style="bright_black" if hours < 6
                else "yellow" if hours < BAG_DEAD_AFTER_H - 4 else "red")


def fmt_bag_worth(mark: float) -> str:
    """A bag's value at mark. Compacts past $10k instead of letting the
    column crop the cents off a big number — today's biggest tail is $77,
    but a cropped `$771,400.19` reads as `$771,400.` and a money figure
    must never be shortened silently."""
    try:
        m = float(mark)
    except (TypeError, ValueError):
        return "·"
    if abs(m) >= 10_000:
        return f"${m / 1000:,.1f}k"
    return f"${m:,.2f}"


def fmt_qty(qty: float) -> str:
    """Token counts run from 55 to 80,000 on the same page — compact them
    so the column never crops a magnitude off the front."""
    try:
        q = float(qty)
    except (TypeError, ValueError):
        return "·"
    if q >= 1_000_000:
        return f"{q / 1_000_000:.1f}M"
    if q >= 1_000:
        return f"{q / 1_000:.1f}k"
    if q >= 1:
        return f"{q:.0f}"
    return f"{q:.2f}"


# The floor is MEASURED against the live book, not guessed: the longest
# kept-on reason in it is `conviction-collapse` (19) and the longest
# symbol is `Repair kitten` (13, 14 with the selection caret), so those
# two columns are sized to hold them whole. A reason cropped to
# `momentum-fad` was the first render of this page and is exactly the
# half-word the house rule forbids.
_BAGS_KEPT_MIN, _BAGS_KEPT_MAX = 20, 26
_BAGS_TOKEN_W = 15
# Widths carry their own gap (padding is zero, exactly as the positions
# book does it) — with per-column padding the width arithmetic below
# would understate the real cost by 2 cells a column and rich would shave
# the difference back out of the text. Render-verified: padding plus a
# full budget mid-chopped `vs kept` to `vs ke` and `7h28m` to `7h2` at
# 120 cols. "kept on" width 0 = flex placeholder.
# `next` is 22 for a 21-cell longest string (`no print · zero in 3h`):
# a left-justified column renders one cell short of its declared width,
# render-verified at 100 cols where 21 dropped the trailing `h`.
_BAGS_CORE = (("token", "left", _BAGS_TOKEN_W), ("kept on", "left", 0),
              ("age", "right", 6), ("worth", "right", 10),
              ("vs kept", "right", 8), ("next", "left", 22))
# priority order: each joins only while the width still pays for it.
# At the 100-col floor whole COLUMNS drop (peak survives, qty does not) —
# the alternative was cropping the reason, and a dropped column is honest
# where half a word is not.
_BAGS_OPTIONAL = (("peak", "right", 8), ("qty", "right", 8),
                  ("mark", "right", 7), ("lane", "left", 12),
                  ("kept at", "right", 11), ("now", "right", 11))
_BAGS_ORDER = ("token", "kept on", "lane", "age", "qty", "kept at", "now",
               "vs kept", "peak", "worth", "mark", "next")
# never spend the last two cells of the panel interior — see below
_BAGS_SLACK = 2


def bags_book_cols(width: int) -> list[tuple[str, str, int]]:
    """(name, justify, width) columns for the page-7 bags book.

    Same drop-ladder discipline as the positions book: the money and the
    multiples never crop, the reason column flexes, and the extras join
    only while the terminal pays for them.

    Two slack cells stay unspent on purpose, the same guard the positions
    book carries: when the widths sum to exactly the panel interior,
    rich's expand distribution takes the shortfall back out of a column
    and mid-chops a word. Under budget it only pads, which is safe — so
    the budget is the interior MINUS the slack, and every rung of the
    ladder is checked against it."""
    usable = max(60, int(width or 0) - 6)
    budget = usable - _BAGS_SLACK
    picked = {name: (just, w) for name, just, w in _BAGS_CORE}
    spent = sum(w for _, _, w in _BAGS_CORE) + _BAGS_KEPT_MIN
    for name, just, w in _BAGS_OPTIONAL:
        if spent + w <= budget:
            picked[name] = (just, w)
            spent += w
    kept_w = min(_BAGS_KEPT_MAX, budget - (spent - _BAGS_KEPT_MIN))
    picked["kept on"] = ("left", max(_BAGS_KEPT_MIN, kept_w))
    return [(name, *picked[name]) for name in _BAGS_ORDER if name in picked]


def bags_book_max_rows(height: int) -> int:
    """Bag rows a standalone bags book can show at this height. Kept for
    direct callers: header 3 + panel borders 2 + table header 3 + the
    total line 1 + command bar 1."""
    return max(3, int(height or 0) - 10)


def bags_total_line(rows: list[dict], trail_pct: float) -> Text:
    """The bottom line of the bags book: how many tails are riding, what
    they are worth at mark, and how much of that mark is old news."""
    out = Text()
    if not rows:
        out.append(" no bags riding", style="dim")
        return out
    total = sum(r["mark"] for r in rows)
    out.append(f" {len(rows)} riding", style="bold")
    out.append(" · ", style="bright_black")
    out.append(f"${total:,.2f} at mark",
               style="bold green" if total > 0 else "bright_black")
    stale = sum(1 for r in rows
                if not r.get("px_live")
                and (r.get("px_age_s") or 0) >= 6 * 3600)
    if stale:
        out.append(" · ", style="bright_black")
        out.append(f"{stale} priced over 6h ago", style="yellow")
    out.append(" · ", style="bright_black")
    out.append(f"all trail {trail_pct:.0f}% off peak", style="bright_black")
    return out


def bags_book_table(trader, prices: dict, *, width: int = 0,
                    max_rows: int | None = None, scroll: int = 0,
                    now: float | None = None,
                    selected_mint: str | None = None,
                    visible_rows: list | None = None,
                    total_rows: int | None = None):
    """Every kept remainder, one row each — the page-7 book.

    Biggest value at mark first: the tail worth the most is the one worth
    a decision. `selected_mint` marks the arrow/j-k selection exactly as
    the positions book does, and the window follows the cursor through
    the shared position_window.

    Full-width (expand=True) with zero padding, exactly as the positions
    book renders: the two books sit under the same header and must not
    look like two different programs. bags_book_cols keeps the widths
    under budget so expand only ever pads, never shaves.

    Returns (table, shown, total, clamped_scroll)."""
    cols = bags_book_cols(width)
    names = [c[0] for c in cols]
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 0), header_style="bold bright_black")
    for name, just, w in cols:
        t.add_column(name, justify=just, no_wrap=True, width=w,
                     overflow="crop")
    ts = time.time() if now is None else now
    trail_pct = bag_trail_pct(trader)
    rows = micro_bag_rows(trader, prices)
    if visible_rows is None:
        visible, scroll, total = position_window(
            rows, selected_mint, max_rows, scroll)
    else:
        visible = list(visible_rows)
        total = len(rows) if total_rows is None else int(total_rows)
    for r in visible:
        selected = selected_mint is not None and r["mint"] == selected_mint
        mult, peak_mult = r["mult"], r["peak_mult"]
        symbol = (">" if selected else "") + r["symbol"]
        cells = {
            "token": Text(symbol[:_BAGS_TOKEN_W - 1], style="bold"),
            "kept on": Text(r["from"] or "·", style="bright_black"),
            "lane": bag_lane_text(r),
            "age": Text(fmt_age((ts - r["kept_at"]) / 60
                                if r["kept_at"] else None)),
            "qty": Text(fmt_qty(r["qty"])),
            "kept at": fmt_price(r["keep_px"]),
            "now": fmt_price(r["px"]),
            "vs kept": Text(f"{mult:.2f}x" if mult is not None else "·",
                            style="green" if (mult or 0) >= 1 else "red"),
            "peak": Text(f"{peak_mult:.2f}x" if peak_mult is not None
                         else "·", style="bright_black"),
            "worth": Text(fmt_bag_worth(r["mark"]),
                          style="green" if r["mark"] > 0
                          else "bright_black"),
            "mark": bag_mark_age_text(r),
            "next": bag_next_action_text(r, trail_pct),
        }
        t.add_row(*[cells[n] for n in names],
                  style="on grey19" if selected else None)
    if not rows:
        empty = {n: Text("", style="dim") for n in names}
        empty["token"] = Text("no bags", style="dim")
        empty["kept on"] = Text("nothing riding", style="dim")
        t.add_row(*[empty[n] for n in names])
    return t, len(visible), total, scroll


def search_input_text(text: str, active: bool, status: str = "") -> Text:
    """The permanent page-3 command field: prompt, input, or last reply."""
    out = Text()
    out.append(" ❯ ", style="bold black on cyan")
    if active:
        out.append(text or "", style="bold cyan")
        out.append("▌", style="bold cyan")
        out.append("  enter runs · esc clears", style="bright_black")
    elif status:
        out.append(status, style="bold yellow")
        out.append("  · / to type", style="bright_black")
    else:
        out.append("type coin, mint, buy, sell or hold",
                   style="bright_black")
        out.append("  · / to type", style="bright_black")
    return out


def positions_summary_line(trader, prices: dict) -> Text:
    """ONE line at the top of the book so nothing important hides below the
    fold (owner ruling 2026-08-09). Reads real fields; any field it cannot
    compute renders `·unknown` rather than blank or a crash.

    e.g. `36 open · 14 up, 22 down · best PEPE +47% · worst WIF -16% ·
    $312 on the table` — "on the table" is the open (unrealized) P&L total.
    """
    positions = getattr(trader, "positions", {}) or {}
    out = Text()
    if not positions:
        out.append(" no open positions", style="dim")
        return out
    rows = []
    for pos in positions.values():
        try:
            current = (prices or {}).get(pos.mint, pos.entry_price)
            pct = float(pos.pnl_pct(current))
            upnl = float(pos.unrealized_usd(current))
            rows.append((str(pos.symbol), pct, upnl))
        except (TypeError, ValueError, AttributeError):
            continue
    n = len(positions)
    out.append(f" {n} open", style="bold")
    if rows:
        up = sum(1 for _, pct, _ in rows if pct > 0)
        down = sum(1 for _, pct, _ in rows if pct < 0)
        out.append(" · ", style="bright_black")
        out.append(f"{up} up", style="green")
        out.append(", ", style="bright_black")
        out.append(f"{down} down", style="red")
        best = max(rows, key=lambda r: r[1])
        worst = min(rows, key=lambda r: r[1])
        out.append(" · best ", style="bright_black")
        out.append(f"{best[0]} {best[1]:+.0f}%", style="green")
        out.append(" · worst ", style="bright_black")
        out.append(f"{worst[0]} {worst[1]:+.0f}%", style="red")
        table = sum(u for _, _, u in rows)
        out.append(" · ", style="bright_black")
        out.append(f"${table:+,.0f} on the table",
                   style="green" if table >= 0 else "red")
    else:
        out.append(" · ·unknown", style="bright_black")
    return out


def _pending_exit_text(pending) -> str:
    if not isinstance(pending, dict):
        return ""
    reason = str(pending.get("reason") or "unknown")
    try:
        attempts = max(1, int(pending.get("attempts") or 1))
    except (TypeError, ValueError, OverflowError):
        attempts = 1
    return f"EXIT PENDING {reason} · attempt {attempts}"


def book_holding_rows(trader, prices: dict) -> list:
    """Normalize every current holding and rank it by dollar profit.

    A position and a kept remainder live in different state structures, but
    the operator owns one economic book.  Normalizing them here gives the
    renderer, cursor and sort exactly one authoritative sequence.
    """
    rows = []
    exits = getattr(getattr(trader, "cfg", None), "exits", None)
    for pos in (getattr(trader, "positions", {}) or {}).values():
        try:
            current = float((prices or {}).get(pos.mint, pos.entry_price))
            pct, profit_usd = position_pnl_values(pos, prices or {})
            qty = float(getattr(pos, "qty", 0.0) or 0.0)
            value_usd = qty * current
        except (TypeError, ValueError, AttributeError):
            continue
        guard = position_guard_text(pos, exits).plain
        evidence = getattr(pos, "evidence", {})
        pending = (_pending_exit_text(evidence.get("paper_exit_pending"))
                   if isinstance(evidence, dict) else "")
        rows.append({
            "mint": str(pos.mint),
            "symbol": str(pos.symbol or pos.mint[:6]),
            "kind": "position",
            "source": str(getattr(pos, "reason", "") or "·"),
            "opened": float(getattr(pos, "opened", 0.0) or 0.0),
            "basis": float(getattr(pos, "entry_price", 0.0) or 0.0),
            "now": current,
            "profit_pct": float(pct),
            "profit_usd": float(profit_usd),
            "value_usd": value_usd,
            "next": pending or f"{guard} · sell 25/50/100",
            "held": bool(getattr(pos, "hold", False)),
        })
    trail_pct = bag_trail_pct(trader)
    for bag in micro_bag_rows(trader, prices):
        keep_value = float(bag["qty"]) * float(bag["keep_px"])
        mult = bag.get("mult")
        pending = _pending_exit_text(bag.get("paper_exit_pending"))
        rows.append({
            "mint": str(bag["mint"]),
            "symbol": str(bag["symbol"] or bag["mint"][:6]),
            "kind": "bag",
            "source": str(bag.get("from") or "·"),
            "opened": float(bag.get("kept_at") or 0.0),
            "basis": float(bag.get("keep_px") or 0.0),
            "now": float(bag.get("px") or 0.0),
            "profit_pct": ((float(mult) - 1.0) * 100.0
                           if mult is not None else 0.0),
            "profit_usd": float(bag["mark"]) - keep_value,
            "value_usd": float(bag["mark"]),
            "next": pending or bag_next_action_text(bag, trail_pct).plain,
            "held": False,
        })
    rows.sort(key=lambda row: (row["profit_usd"], row["profit_pct"],
                               row["symbol"]), reverse=True)
    return rows


_HOLDING_SOURCE_MIN = 12
_HOLDING_SOURCE_MAX = 24
_HOLDING_SLACK = 2
_HOLDING_CORE = (("token", "left", 13), ("kind", "left", 9),
                 ("source", "left", 0), ("profit", "right", 8),
                 ("profit$", "right", 9), ("value$", "right", 9),
                 ("next", "left", 30))
_HOLDING_OPTIONAL = (("age", "right", 7), ("basis", "right", 11),
                     ("now", "right", 11))
_HOLDING_ORDER = ("token", "kind", "source", "age", "basis", "now",
                  "profit", "profit$", "value$", "next")


def book_holding_cols(width: int) -> list[tuple[str, str, int]]:
    """Responsive columns for the one mixed holdings table."""
    budget = max(60, int(width or 0) - 6) - _HOLDING_SLACK
    picked = {name: (just, size) for name, just, size in _HOLDING_CORE}
    spent = (sum(size for _, _, size in _HOLDING_CORE)
             + _HOLDING_SOURCE_MIN)
    for name, just, size in _HOLDING_OPTIONAL:
        if spent + size <= budget:
            picked[name] = (just, size)
            spent += size
    source_w = min(_HOLDING_SOURCE_MAX,
                   budget - (spent - _HOLDING_SOURCE_MIN))
    picked["source"] = ("left", max(_HOLDING_SOURCE_MIN, source_w))
    return [(name, *picked[name]) for name in _HOLDING_ORDER
            if name in picked]


def book_holdings_table(rows: list[dict], *, width: int,
                        selected_mint: str | None = None) -> Table:
    """Render normalized positions and bags in one common table."""
    cols = book_holding_cols(width)
    names = [name for name, _, _ in cols]
    table = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
                  padding=(0, 0), header_style="bold bright_black")
    for name, justify, size in cols:
        table.add_column(name, justify=justify, no_wrap=True, width=size,
                         overflow="crop")
    now = time.time()
    for row in rows:
        selected = bool(selected_mint and row["mint"] == selected_mint)
        held = bool(row.get("held"))
        token = (("✋" if held else "") + (">" if selected else "")
                 + str(row["symbol"]))
        profit_pct = float(row["profit_pct"])
        profit_usd = float(row["profit_usd"])
        cells = {
            "token": Text(token[:13], style="bold yellow" if held else "bold"),
            "kind": Text(str(row["kind"]),
                         style="cyan" if row["kind"] == "bag" else "white"),
            "source": Text(str(row["source"]), style="bright_black"),
            "age": Text(fmt_age((now - float(row["opened"])) / 60)
                        if row.get("opened") else "·"),
            "basis": Text(fmt_price(float(row["basis"]))),
            "now": Text(fmt_price(float(row["now"]))),
            "profit": pnl_cell(profit_pct),
            "profit$": Text(f"{profit_usd:+.2f}",
                            style="green" if profit_usd >= 0 else "red"),
            "value$": Text(fmt_bag_worth(float(row["value_usd"]))),
            "next": Text(str(row["next"]),
                         style=("bold red" if str(row["next"]).startswith(
                             "EXIT PENDING") else "bright_black")),
        }
        table.add_row(*[cells[name] for name in names],
                      style="on grey19" if selected else None)
    if not rows:
        empty = {name: Text("") for name in names}
        empty["token"] = Text("no holdings", style="dim")
        empty["source"] = Text("nothing open or riding", style="dim")
        table.add_row(*[empty[name] for name in names])
    return table


def book_holdings_max_rows(height: int, *, has_positions: bool,
                           has_bags: bool, search_line: bool = True,
                           card: bool = False,
                           card_status: bool = False) -> int:
    """Data-row capacity of the single page-3 holdings viewport."""
    del has_positions, has_bags
    # App header 3, summary 1, panel frame 2, SIMPLE_HEAD 3, actions 1,
    # command field 1.
    overhead = 3 + 1 + 2 + 3 + 1 + int(search_line) \
        + ((8 if card_status else 7) if card else 0)
    return max(3, int(height or 0) - overhead)


def _card_usd(v) -> Text:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return Text("·", style="bright_black")
    return Text(fmt_usd(v), style="cyan") if v else Text("·",
                                                         style="bright_black")


def coin_card_panel(card: dict, status: str = "") -> Group:
    """The searched coin on one small card: live numbers, our history
    with it, the daemon's stamps. Unknown renders a dot — never a guess."""
    card = card or {}
    head = Text()
    head.append(str(card.get("symbol") or "?")[:18], style="bold")
    mint = str(card.get("mint") or "")
    if mint:
        head.append(f"  {shorten_wallet(mint)}",
                    style=Style(color="bright_black",
                                link=f"https://gmgn.ai/sol/token/{mint}"))
    if card.get("held"):
        head.append("  holding now", style="bold green")
    elif card.get("bag"):
        head.append("  bag riding", style="green")
    else:
        head.append("  not held", style="bright_black")
    live = Text()
    live.append("price ", style="bright_black")
    px = card.get("price")
    if px:
        live.append(fmt_price(float(px)), style="bold")
    else:
        live.append("·", style="bright_black")
    live.append("   mcap ", style="bright_black")
    live.append_text(_card_usd(card.get("mcap")))
    live.append("   liq ", style="bright_black")
    live.append_text(_card_usd(card.get("liq")))
    ours = Text()
    ours.append("ours  ", style="bright_black")
    ours.append(f"buys {int(card.get('opens') or 0)}", style="white")
    ours.append(f" · closes {int(card.get('closes') or 0)}", style="white")
    net = card.get("pnl")
    if net is not None:
        try:
            net = float(net)
            ours.append(" · net ", style="bright_black")
            ours.append(f"${net:+.2f}",
                        style="green" if net >= 0 else "red")
        except (TypeError, ValueError):
            pass
    pos = card.get("pos") or {}
    if pos:
        ours.append(f" · open {float(pos.get('sol') or 0):.2f} SOL at ",
                    style="bright_black")
        ours.append(fmt_price(float(pos.get("entry") or 0)), style="bold")
        ours.append(f" via {str(pos.get('reason') or '')[:20]}",
                    style="cyan")
    st = card.get("stamps") or {}
    stamps = Text()
    stamps.append("stamps  ", style="bright_black")
    score = st.get("score")
    stamps.append(f"score {score}" if score is not None else "score ·",
                  style="magenta" if score is not None else "bright_black")
    taint = st.get("taint")
    stamps.append("  birth ", style="bright_black")
    if not isinstance(taint, dict):
        stamps.append("·", style="bright_black")
    elif taint.get("bundled") or taint.get("snipers"):
        stamps.append(f"bundled {int(taint.get('bundled') or 0)} "
                      f"sniped {int(taint.get('snipers') or 0)}",
                      style="bold red")
    else:
        stamps.append("clean", style="green")
    pros = st.get("pros")
    n_pros = (sum(int(v or 0) for v in pros.values())
              if isinstance(pros, dict) else None)
    stamps.append("  pros ", style="bright_black")
    stamps.append(str(n_pros) if n_pros is not None else "·",
                  style="bold red" if n_pros else "bright_black")
    wf = st.get("whale_flow")
    stamps.append("  whales ", style="bright_black")
    if isinstance(wf, dict):
        stamps.append(f"{int(wf.get('whales_in') or 0)} "
                      f"{str(wf.get('net') or '')}", style="cyan")
    else:
        stamps.append("·", style="bright_black")
    dev = st.get("dev")
    stamps.append("  dev ", style="bright_black")
    if not isinstance(dev, dict) or not dev:
        stamps.append("·", style="bright_black")
    elif dev.get("exited_early") is True:
        stamps.append("sold early", style="bold red")
    elif dev.get("exited_early") is False:
        stamps.append("stayed", style="green")
    else:
        stamps.append("·", style="bright_black")
    # the card's own contextual verbs: a held coin offers its exits, an
    # unheld one offers the buy — the owner never has to remember syntax
    sym = str(card.get("symbol") or "?")[:12]
    hint = Text()
    if card.get("held"):
        hint.append(f"sell {sym} [25|50|100%] · hold {sym}",
                    style="bright_black")
    else:
        hint.append(f"buy {sym} [sol] · buy! forces the soft gates",
                    style="bright_black")
    lines = [head, live, ours, stamps, hint]
    if status:
        lines.append(Text(status, style="bold yellow", no_wrap=True,
                          overflow="ellipsis"))
    return Group(*lines)


def wallets_panel(wallets: dict, max_rows: int = 8) -> Table:
    """The earned roster — the product's core state, on the board."""
    t = Table(box=None, expand=True, pad_edge=False, padding=(0, 1),
              show_header=False)
    t.add_column("w", no_wrap=True, overflow="ellipsis", ratio=1)
    for addr, meta in list(wallets.items())[:max_rows]:
        strikes = int(meta.get("strikes") or 0)
        row = Text()
        row.append(f"{addr[:4]}…{addr[-4:]} ", style="bold")
        row.append(meta.get("label", ""), style="magenta")
        if strikes:
            row.append(f"  ⚠{strikes}", style="yellow")
        t.add_row(row)
    if not wallets:
        t.add_row(Text("none earned yet — the bar stays up", style="dim"))
    return t


def wallet_nickname(addr: str) -> str:
    digest = hashlib.blake2b(str(addr).encode("utf-8"), digest_size=4).digest()
    n = int.from_bytes(digest, "big")
    left = NICK_LEFT[n % len(NICK_LEFT)]
    right = NICK_RIGHT[(n // len(NICK_LEFT)) % len(NICK_RIGHT)]
    suffix = n % 100
    return f"{left}-{right}{suffix:02d}"


def _wallet_label(meta) -> str:
    if isinstance(meta, dict):
        return str(meta.get("label", "") or "")
    return str(meta or "")


def _wallet_strikes(meta) -> int:
    if isinstance(meta, dict):
        return int(meta.get("strikes") or 0)
    return 0


def _wallet_float(meta, key: str) -> float | None:
    if not isinstance(meta, dict):
        return None
    val = meta.get(key)
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _wallet_int(meta, key: str) -> int | None:
    if not isinstance(meta, dict):
        return None
    val = meta.get(key)
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _wallet_tier_text(tier: str) -> str:
    tier = str(tier or "").strip()
    if len(tier) > 1 and tier[0].isalnum() and " " not in tier:
        return f"{tier[0]} {tier[1:]}"
    return tier or "·"


def _wallet_rank_row(addr: str, meta) -> dict:
    label = _wallet_label(meta)
    tier_m = re.search(r"scout:([^,\s]+)", label)
    wr_m = re.search(r"(\d+)%\s*wr", label)
    pnl_m = re.search(r"([+-]\d+(?:\.\d+)?)\s*SOL", label)
    trades_m = re.search(r"(\d+)\s*trades", label)
    wr_val = _wallet_float(meta, "win_rate")
    if wr_val is None and wr_m:
        wr_val = float(wr_m.group(1)) / 100.0
    pnl_val = _wallet_float(meta, "net_sol")
    if pnl_val is None and pnl_m:
        pnl_val = float(pnl_m.group(1))
    trades_val = _wallet_int(meta, "closed_trades")
    if trades_val is None and trades_m:
        trades_val = int(trades_m.group(1))
    wr = "·"
    if wr_val is not None:
        pct = round(wr_val * 100)
        wr = "100" if pct >= 100 else f"{pct:.0f}%"
    return {
        "addr": addr,
        "nick": wallet_nickname(addr),
        "tier": _wallet_tier_text(tier_m.group(1) if tier_m else label[:5]),
        "wr": wr,
        "wr_val": wr_val,
        "pnl": f"{pnl_val:+.1f}" if pnl_val is not None else "·",
        "pnl_val": pnl_val,
        "trades": str(trades_val) if trades_val is not None else "·",
        "trades_val": trades_val,
        "strikes": _wallet_strikes(meta),
    }


def ranked_wallet_rows(wallets: dict, max_rows: int = 10) -> list[dict]:
    rows = [_wallet_rank_row(addr, meta) for addr, meta in wallets.items()]
    rows.sort(key=lambda r: (
        r["pnl_val"] is not None,
        r["pnl_val"] if r["pnl_val"] is not None else -999999.0,
        r["wr_val"] if r["wr_val"] is not None else -1.0,
        r["trades_val"] if r["trades_val"] is not None else -1,
    ), reverse=True)
    return rows[:max_rows]


def wallets_intel_panel(wallets: dict, max_rows: int = 10,
                        scroll: int = 0) -> Table:
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 0), header_style="bold bright_black")
    cols = (("wallet", "left", 14), ("tier", "left", 4),
            ("WR", "right", 3), ("SOL", "right", 5),
            ("tx", "right", 2), ("!", "left", 2))
    for name, justify, width in cols:
        t.add_column(name, justify=justify, no_wrap=True, width=width,
                     overflow="crop")
    max_rows = max(1, int(max_rows or 1))
    rows = ranked_wallet_rows(wallets, max(1, len(wallets)))
    start = min(max(0, int(scroll or 0)), max(0, len(rows) - max_rows))
    for row in rows[start:start + max_rows]:
        pnl_style = "green" if row["pnl"].startswith("+") else (
            "red" if row["pnl"].startswith("-") else "dim")
        strikes = int(row["strikes"] or 0)
        flags = str(strikes) if strikes else ""
        t.add_row(Text(row["nick"], style="bold"),
                  Text(row["tier"], style="magenta"),
                  Text(row["wr"], style="cyan"),
                  Text(row["pnl"], style=pnl_style),
                  Text(row["trades"], style="white"),
                  Text(flags, style="yellow" if strikes else "dim"))
    if not wallets:
        t.add_row(Text("none earned yet", style="dim"), "", "", "", "", "")
    return t


def trade_feed_lines(lines: list[str]) -> list[str]:
    return [ln for ln in lines if TRADE_FEED_RE.search(ln)]


def memehound_trade_lines(lines: list[str]) -> list[str]:
    return [ln for ln in lines if MEMEHOUND_TRADE_RE.search(ln)]


def compact_memehound_prefix(time_part: str, badge: str) -> str:
    return f"{time_part} {badge} "


def compact_memehound_reason(reason: str) -> str:
    reason = reason.strip()
    return MEMEHOUND_REASON_CODES.get(reason, reason)


def _memehound_price_text(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = raw.strip().removeprefix("$").replace(",", "")
    try:
        return fmt_price(float(cleaned))
    except ValueError:
        return raw.strip()


def _memehound_float(raw) -> float | None:
    try:
        return float(str(raw).strip().removeprefix("$").replace(",", ""))
    except (TypeError, ValueError):
        return None


def _memehound_fraction(size: str) -> float | None:
    try:
        if str(size).endswith("%"):
            return float(str(size).removesuffix("%")) / 100.0
        return None
    except (TypeError, ValueError):
        return None


def _memehound_pnl_text(raw) -> str:
    val = _memehound_float(raw)
    return "" if val is None else f"${val:+.2f}"


def _memehound_ledger_pnl(ledger_closes, *, token: str, size: str,
                          price: str, reason: str) -> str:
    fraction = _memehound_fraction(size)
    px = _memehound_float(price)
    symbol = str(token or "").split("@", 1)[0].lower()
    if fraction is None or px is None or not symbol:
        return ""
    for row in reversed(list(ledger_closes or [])):
        if row.get("kind") != "close":
            continue
        row_symbol = str(row.get("symbol") or "").lower()
        if row_symbol and row_symbol != symbol:
            continue
        row_fraction = _memehound_float(row.get("fraction"))
        if row_fraction is None or abs(row_fraction - fraction) > 0.001:
            continue
        if reason and str(row.get("reason") or "") != reason:
            continue
        row_px = _memehound_float(row.get("price"))
        if row_px is None or f"{row_px:.8f}" != f"{px:.8f}":
            continue
        return _memehound_pnl_text(row.get("pnl_usd"))
    return ""


def memehound_tape_rows(lines: list[str],
                        ledger_closes=None) -> list[dict[str, str]]:
    rows = []
    for line in memehound_trade_lines(lines):
        if m := MEMEHOUND_BUY_ROW_RE.match(line):
            rows.append({
                "time": m.group(1),
                "badge": m.group(2),
                "side": "BUY",
                "token": m.group(3),
                "size": m.group(4),
                "price": _memehound_price_text(m.group(5)),
                "move": "",
                "why": (m.group(6) or "").strip(),
                "pnl": "",
            })
            continue
        if m := MEMEHOUND_SELL_ROW_RE.match(line):
            move = ""
            reason = ""
            raw_reason = ""
            if m.group(7):
                details = [part.strip() for part in m.group(7).split(",")
                           if part.strip()]
                if details:
                    move = details[0]
                if len(details) > 1:
                    raw_reason = details[1]
                    reason = compact_memehound_reason(raw_reason)
            pnl = m.group(8) or ""
            if not pnl:
                pnl = _memehound_ledger_pnl(
                    ledger_closes,
                    token=m.group(4),
                    size=m.group(5),
                    price=m.group(6),
                    reason=raw_reason,
                )
            rows.append({
                "time": m.group(1),
                "badge": m.group(2),
                "side": m.group(3),
                "token": m.group(4),
                "size": m.group(5),
                "price": _memehound_price_text(m.group(6)),
                "move": move,
                "why": reason,
                "pnl": pnl,
            })
    return rows


def compact_memehound_trade_line(line: str) -> str:
    if m := MEMEHOUND_BUY_ROW_RE.match(line):
        return (f"{compact_memehound_prefix(m.group(1), m.group(2))}"
                f"{m.group(3)} buy {m.group(4)}")
    if m := MEMEHOUND_SELL_ROW_RE.match(line):
        move = ""
        reason = ""
        if m.group(7):
            details = [part.strip() for part in m.group(7).split(",")
                       if part.strip()]
            if details:
                move = details[0].removesuffix("%")
            if len(details) > 1:
                reason = compact_memehound_reason(details[1])
        tail = " ".join(
            part for part in (move, reason, m.group(8) or "") if part
        )
        tail = f" {tail}" if tail else ""
        return (f"{compact_memehound_prefix(m.group(1), m.group(2))}"
                f"{m.group(4)} sell{m.group(5).removesuffix('%')}{tail}")
    compact = MEMEHOUND_MODE_RE.sub(r"\1", line, count=1)
    return compact.replace(": ", " ", 1) if compact[:2].isdigit() else compact


def compact_memehound_trade_lines(lines: list[str]) -> list[str]:
    return [
        compact_memehound_trade_line(ln)
        for ln in memehound_trade_lines(lines)
    ]


MEMEHOUND_TAPE_COMPACT_AT = 84   # panel narrower than this drops size+px


def memehound_tape_panel(lines: list[str], max_rows: int,
                         scroll: int = 0, ledger_closes=None,
                         width: int | None = None) -> Table:
    # narrow panels (flow-page lower split) render a compact column set —
    # letting Rich collapse the full set crops time/side/why into confetti
    compact = bool(width and width < MEMEHOUND_TAPE_COMPACT_AT)
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 1), header_style="bold bright_black")
    if compact:
        cols = (
            ("time", "left", 8),
            ("side", "left", 4),
            ("token", "left", 10),
            ("move", "right", 6),
            ("why", "left", 8),
            ("pnl", "right", 8),
        )
    else:
        cols = (
            ("time", "left", 8),
            ("side", "left", 4),
            ("token", "left", 8),
            ("size", "right", 6),
            ("px", "right", 9),
            ("move", "right", 6),
            ("why", "left", 10),
            ("pnl", "right", 8),
        )
    for name, justify, col_width in cols:
        t.add_column(name, justify=justify, no_wrap=True, width=col_width,
                     overflow="crop")
    rows = memehound_tape_rows(lines, ledger_closes=ledger_closes)
    max_rows = max(1, int(max_rows or 1))
    scroll = max(0, int(scroll or 0))
    start = max(0, len(rows) - max_rows - scroll)
    for row in rows[start:start + max_rows]:
        side_style = "green" if row["side"] == "BUY" else "red"
        move_style = "green" if row["move"].startswith("+") else (
            "red" if row["move"].startswith("-") else "dim")
        pnl_style = "green" if row["pnl"].startswith("+") else (
            "red" if row["pnl"].startswith("-") else "dim")
        cells = [
            Text(row["time"], style="bright_black"),
            Text(row["side"], style=side_style),
            Text(row["token"], style="bold"),
        ]
        if not compact:
            cells.append(Text(row["size"], style="white"))
            cells.append(Text(row["price"] or "·",
                              style="cyan" if row["price"] else "dim"))
        cells.extend([
            Text(row["move"], style=move_style),
            Text(row["why"] or "·", style="yellow" if row["why"] else "dim"),
            Text(row["pnl"] or "·", style=pnl_style),
        ])
        t.add_row(*cells)
    if not rows:
        t.add_row(Text("no bot trades", style="dim"),
                  *[""] * (len(cols) - 1))
    return t


def shorten_addresses(line: str) -> str:
    """Base58 addresses -> 4…4 form. TRADES-panel display only: the log and
    the wide FEED panel keep full addresses (grep-ability)."""
    return re.sub(r"\b([1-9A-HJ-NP-Za-km-z]{32,44})\b",
                  lambda m: f"{m.group(1)[:4]}…{m.group(1)[-4:]}", line)


def smart_wallet_trade_lines(lines: list[str]) -> list[str]:
    return [ln for ln in lines if SMART_WALLET_TRADE_RE.search(ln)]


# page-3 (ops) event split: launch births go to their own panel; the rest of
# the interesting tape — our trades, exits, regime/lane events, insider flags,
# probes — becomes HAPPENINGS. The wallet-feed heartbeat (🛰), scan noise
# (📡/🐢) and raw launch spam (🚀, its own panel) are dropped from HAPPENINGS.
_LAUNCH_MARK = "🚀"
_HAPPENING_MARKS = ("🟩", "🟥", "🟢", "👁", "⛔", "🕸", "💀", "🧠", "🛡",
                    "🔭", "🔥", "🧪", "🕵", "🌧", "☀", "⏳", "🎯", "🧾",
                    "🐋", "🧲", "🌱", "🩹", "💎")
_HAPPENING_KEYWORDS = ("re-look", "leader-keep", "blow-off", "convergence",
                       "sensor", "regime", "explore probe", "insider",
                       "park", "unpark")


def launch_feed_lines(lines) -> list[str]:
    """The 🚀 launch births from the log ring buffer, newest last."""
    return [ln for ln in (lines or []) if _LAUNCH_MARK in ln[:14]]


def happenings_lines(lines) -> list[str]:
    """The interesting tape for page 3: trades, exits, lane/regime events,
    insider flags, probes — minus launch spam and the wallet/scan heartbeat."""
    out = []
    for ln in (lines or []):
        head = ln[:14]
        if _LAUNCH_MARK in head:
            continue
        low = ln.lower()
        if (any(m in head for m in _HAPPENING_MARKS)
                or any(k in low for k in _HAPPENING_KEYWORDS)):
            out.append(ln)
    return out


def _lane_badge(reason: str, roster: dict, slow: dict) -> str:
    """Best-effort tier+hands badge for a ledger row's lane reason."""
    leader = roster_wallet_for_source(position_source_wallet(reason), roster) \
        or roster_wallet_for_source(position_source_wallet(reason), slow)
    row = (roster or {}).get(leader) or (slow or {}).get(leader)
    return (" " + leader_badge(row)) if row else ""


def trade_ledger_summary(rows) -> str:
    """One-line today's realized $ / closed-trade count / win rate for the
    TRADES page title. 'Today' = ledger rows dated to the local calendar day."""
    import datetime
    today = datetime.date.today()
    pnl = 0.0
    wins = 0
    closes = 0
    for r in (rows or []):
        if r.get("kind") != "close" or r.get("pnl_usd") is None:
            continue
        t = r.get("t")
        if t and datetime.date.fromtimestamp(t) != today:
            continue
        p = float(r["pnl_usd"])
        pnl += p
        closes += 1
        wins += 1 if p > 0 else 0
    wr = (wins / closes * 100) if closes else 0.0
    return f"${pnl:+.2f} · {closes} closed · {wr:.0f}% wr"


def trade_ledger_panel(rows, roster: dict | None = None,
                       slow_roster: dict | None = None,
                       max_rows: int = 20, width: int = 100) -> Table:
    """Page-2 top half: the live buy/sell tape from the ledger, newest first.
    time · 🟩BUY/🟥SELL · symbol · lane+badge · size/frac · price · pnl · why."""
    roster = roster or {}
    slow_roster = slow_roster or {}
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 0), header_style="bold bright_black")
    cols = (("time", "left", 8), ("side", "left", 4), ("token", "left", 10),
            ("via", "left", 16), ("amt", "right", 7), ("price", "right", 10),
            ("pnl", "right", 8), ("why", "left", 16))
    for name, j, w in cols:
        t.add_column(name, justify=j, no_wrap=True, width=w, overflow="crop")
    for r in (rows or [])[:max(1, max_rows)]:
        is_buy = r.get("kind") == "open"
        stamp = time.strftime("%H:%M:%S", time.localtime(r.get("t", 0))) \
            if r.get("t") else ""
        side = Text("BUY", style="bold green") if is_buy \
            else Text("SELL", style="bold red")
        reason = str(r.get("reason") or "")
        via = reason + _lane_badge(reason, roster, slow_roster) if is_buy \
            else ""
        if is_buy:
            amt = f"{float(r.get('sol') or 0):.3f}◎"
        else:
            amt = f"{int(round(float(r.get('fraction') or 0) * 100))}%"
        pnl = r.get("pnl_usd")
        if pnl is None:
            pnl_txt = Text("—", style="bright_black")
        else:
            pnl_txt = Text(f"${pnl:+.2f}",
                           style="green" if pnl >= 0 else "red")
        t.add_row(stamp, side, (r.get("symbol") or "?")[:10],
                  via[:16], amt, fmt_price(r.get("price") or 0),
                  pnl_txt, ("" if is_buy else reason)[:16])
    return t


_EXIT_SHORT = {
    "blow-off-bank": "blowoff", "trailing-stop": "trail",
    "tp-quarter": "tp¼", "tp-half": "tp½", "stop-loss": "stop",
    "leader-exit": "leader", "leader-sold": "leader",
    "momentum-fade": "fade", "micro-bag-trail": "bag",
    "micro-bag-dead": "bag0", "micro-bag-stale": "bag",
    "micro-bag-evicted": "bag✂",
    "conviction-trim": "trim", "route-stop": "route",
    "take-profit-quarter": "tp¼", "take-profit-half": "tp½",
    "dead-token": "dead", "liquidity-rug": "rug", "warden-rug": "rug",
    "rug-risk": "rug", "dev-sold": "dev", "break-even-stop": "b/e",
    "max-hold": "clock", "manual-all": "manual", "manual": "manual",
    "second-chance": "2nd", "evicted-for-convergence": "evict",
}

_EPISODE_GAP_S = 6 * 3600     # closes on one mint this far apart = new trade


def pnl_coin_rows(closes) -> list[dict]:
    """Fold raw close rows into ONE row per coin trade (episode).

    The ledger writes a row per partial sell — blow-off half, tp-quarter,
    trail, micro-bag scraps — which made page 6 unreadable (one coin =
    3-5 rows, dollars scattered). An episode = all closes on a mint with
    <6h gaps. Returns dicts: t (last close), symbol, pnl, pct (return on
    basis, when derivable), exits ("blowoff+trail+bag"), n (closes)."""
    by_mint: dict[str, list[dict]] = {}
    for r in (closes or []):
        if r.get("pnl_usd") is None:
            continue
        by_mint.setdefault(r.get("mint") or r.get("symbol") or "?",
                           []).append(r)
    out = []
    for rows in by_mint.values():
        rows.sort(key=lambda r: r.get("t") or 0)
        ep: list[dict] = []
        for r in rows:
            if ep and (r.get("t") or 0) - (ep[-1].get("t") or 0) \
                    > _EPISODE_GAP_S:
                out.append(_fold_episode(ep))
                ep = []
            ep.append(r)
        if ep:
            out.append(_fold_episode(ep))
    return out


def _fold_episode(rows: list[dict]) -> dict:
    pnl = sum(float(r.get("pnl_usd") or 0) for r in rows)
    basis = 0.0
    for r in rows:
        entry, px = r.get("entry_price") or 0, r.get("price") or 0
        move = (px / entry - 1) if entry and px else 0.0
        if abs(move) > 1e-3 and r.get("pnl_usd"):
            basis += abs(float(r["pnl_usd"]) / move)
    exits, seen = [], set()
    for r in rows:
        tag = _EXIT_SHORT.get(str(r.get("reason") or ""),
                              str(r.get("reason") or "")[:6])
        if tag and tag not in seen:
            seen.add(tag)
            exits.append(tag)
    # basis is reconstructed from per-row moves, so it's an estimate — a
    # trade can't lose more than 100% of what went in; floor the display.
    pct = (pnl / basis * 100) if basis > 0.05 else None
    if pct is not None:
        pct = max(pct, -100.0)
    return {"t": rows[-1].get("t") or 0,
            "symbol": rows[-1].get("symbol") or "?",
            "pnl": pnl,
            "pct": pct,
            "exits": "+".join(exits), "n": len(rows)}


def fit_exit_chain(exits: str, n: int, max_cells: int) -> str:
    """Exit chain that fits in max_cells WITHOUT chopping a tag mid-word.

    Whole tags only, joined with '+'; tags that don't fit are dropped and
    '…' marks the omission; the ×n repeat count always survives —
    'tp¼+trim+blowoff+lea' garbage becomes 'tp¼+trim…×3'."""
    tail = f" ×{n}" if n > 1 else ""
    tags = [tag for tag in str(exits or "").split("+") if tag]
    if not tags:
        return tail.strip()
    kept: list[str] = []
    dropped = False
    for i, tag in enumerate(tags):
        cand = "+".join(kept + [tag])
        marker = "…" if i < len(tags) - 1 else ""
        if cell_len(cand + marker + tail) <= max_cells:
            kept.append(tag)
        else:
            dropped = True
            break
    if not kept:      # even the first tag alone overflows — hard-crop ONE
        room = max(1, max_cells - cell_len("…" + tail))
        return set_cell_size(tags[0], room) + "…" + tail
    return "+".join(kept) + ("…" if dropped else "") + tail


# page-6 half-panel geometry. _SPLIT_OVERHEAD = layout-slot cells that are
# NOT the flex column's content: fixed columns+gutters (44), outer Panel
# border+padding (4), and Rich's expand rounding (4) — MEASURED, not
# derived: a marker row renders exactly slot-52 cells at 60/85/120/170
_SPLIT_COLS = (("when", "left", 5), ("token", "left", 13),
               ("money", "right", 10), ("%", "right", 6))
_SPLIT_OVERHEAD = 52


def pnl_split_panel(closes, win_side: bool, max_rows: int = 20,
                    scroll: int = 0, width: int = 80) -> Table:
    """Page-6 half: one row per COIN trade, LATEST close first — the
    operator opens page 6 to see today's coins, not all-time whales.
    One shared scroll offset moves both halves together.

    Tight fixed columns; ONLY 'how it ended' flexes (ratio=1) — with
    expand=True spreading slack over every fixed column the money drifted
    a gulf away from the coin name (operator: unreadable). `width` is the
    layout slot this half sits in; the exit chain is fitted to the space
    the flex column actually gets, whole tags only."""
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False,
              padding=(0, 1), header_style="bold bright_black")
    for name, j, w in _SPLIT_COLS:
        label = ("made" if win_side else "lost") if name == "money" else name
        t.add_column(label, justify=j, no_wrap=True, width=w,
                     overflow="crop")
    how_w = max(8, int(width) - _SPLIT_OVERHEAD)
    t.add_column("how it ended" if how_w >= 12 else "how",
                 justify="left", no_wrap=True, overflow="crop", ratio=1)
    coins = [c for c in pnl_coin_rows(closes)
             if (c["pnl"] > 0) == win_side and c["pnl"] != 0]
    coins.sort(key=lambda c: -(c["t"] or 0))          # latest close first
    window = coins[scroll:scroll + max(1, max_rows)]
    now = time.time()
    for c in window:
        age_s = max(0, now - c["t"])
        stamp = (f"{age_s/60:.0f}m" if age_s < 3600
                 else f"{age_s/3600:.0f}h" if age_s < 86400
                 else f"{age_s/86400:.0f}d")
        style = "green" if win_side else "red"
        pct = f"{c['pct']:+.0f}%" if c["pct"] is not None else "·"
        t.add_row(Text(stamp, style="bright_black"),
                  Text(ellipsize_cells(c["symbol"], 13), style="bold"),
                  Text(f"${c['pnl']:+.2f}", style=style),
                  Text(pct, style=style),
                  Text(fit_exit_chain(c["exits"], c["n"], how_w),
                       style="bright_black"))
    if not window:
        t.add_row("", Text("no trades", style="dim"), "", "",
                  Text("no closed trades yet", style="dim"))
    return t


def pnl_split_totals(closes) -> tuple[int, float, int, float]:
    """(winning coins, win $, losing coins, loss $) for the page-6 titles.
    Coin-level, matching the panels — NOT raw partial-close counts."""
    coins = pnl_coin_rows(closes)
    wins = [c for c in coins if c["pnl"] > 0]
    losses = [c for c in coins if c["pnl"] < 0]
    return (len(wins), sum(c["pnl"] for c in wins),
            len(losses), sum(c["pnl"] for c in losses))


# the lane names the operator knows; anything outside folds into "other"
STRIP_LANES = {"convergence", "copy", "pile-in", "re-look", "fresh-green",
               "slow-copy", "accum", "launch"}


def lane_money_strip(day_lanes: dict | None) -> Text:
    """Page-6 answer to 'WHAT is making/losing money': one line, today's
    realized P&L per entry lane, plain words, biggest money first —
    `convergence +$310 ×12 · copy +$45 ×30 · re-look −$12 ×4`."""
    merged: dict[str, dict] = {}
    for lane, s in (day_lanes or {}).items():
        word = LANE_WORDS.get(lane, lane)
        if word not in STRIP_LANES:
            word = "other"
        m = merged.setdefault(word, {"pnl_usd": 0.0, "closes": 0})
        m["pnl_usd"] += float(s.get("pnl_usd") or 0.0)
        m["closes"] += int(s.get("closes") or 0)
    txt = Text(no_wrap=True, overflow="ellipsis")
    txt.append(" TODAY BY LANE  ", style="bold")
    if not merged:
        txt.append("no closes yet today", style="bright_black")
        return txt
    # biggest money first, either direction — a narrow terminal may crop
    # the tail, and what it crops must be the small movers, never a big loss
    for i, (word, s) in enumerate(sorted(merged.items(),
                                         key=lambda kv: (-abs(kv[1]["pnl_usd"]),
                                                         -kv[1]["pnl_usd"]))):
        if i:
            txt.append(" · ", style="bright_black")
        pnl = s["pnl_usd"]
        txt.append(f"{word} ", style="bold white")
        txt.append(f"{'+' if pnl >= 0 else '−'}${abs(pnl):.2f}",
                   style="bold green" if pnl >= 0 else "bold red")
        txt.append(f" ×{s['closes']}", style="bright_black")
    return txt


def prior_book_line(era: dict | None,
                    blended_usd: float | None = None) -> Text:
    """Page-6 one-liner: the pre-cut total, and NOTHING else.

    Owner ruling (final, 2026-08-05): the header carries the one pnl
    number (the era-2 book); the old book appears in exactly this ONE
    place, labeled `prior book` — no date, no split, no explanation ("a
    terminal, not a timeline"). History demoted, never hidden."""
    txt = Text(no_wrap=True, overflow="ellipsis")
    if era is None:
        # no ledger readable — say the one blended figure plainly
        if blended_usd is not None:
            txt.append(f" total ${blended_usd:+.2f}", style="bright_black")
        return txt
    p = float(era.get("pre_usd") or 0.0)
    txt.append(f" {eras.PRIOR_LABEL} ${p:+,.2f}", style="bright_black")
    return txt


_STAGE_STYLE = {"graduated": "magenta", "qualified": "green",
                "vetoed": "yellow", "curve": "bright_black"}


def _fmt_mcap(v: float) -> str:
    v = float(v or 0)
    if v <= 0:
        return "?"
    if v >= 1e6:
        return f"${v/1e6:.1f}M"
    if v >= 1e3:
        return f"${v/1e3:.0f}k"
    return f"${v:.0f}"


def growth_mult_cell(mult: float, dim: bool = False) -> Text:
    """Same visual language as pnl_cell: ▲/▼ + bold green/red."""
    if dim:
        return Text(f"{mult:.1f}x", style="bright_black")
    return Text(f"{'▲' if mult >= 1 else '▼'} {mult:.1f}x",
                style="bold green" if mult >= 1 else "bold red")


def _growth_stage_cell(r: dict, dim: bool) -> Text:
    # staleness lives in row dimming + the ° mcap marker, NOT here — this column
    # always shows the coin's real pipeline stage.
    base = "bright_black" if dim else ""
    if r.get("dev_sold"):
        return Text("dev-sold", style=base or "bold red")
    if r.get("veto"):
        return Text(str(r["veto"])[:10], style=base or "yellow")
    if r.get("qualified"):
        return Text("qualified", style=base or "green")
    stage = r.get("stage")
    if stage:
        return Text(str(stage)[:10],
                    style=base or _STAGE_STYLE.get(stage, "white"))
    return Text("", style="bright_black")


def _shorten_action(action: str) -> str:
    """Compact our-action labels so the money in them never truncates:
    'blow-off-bank $+8.30' -> 'blowoff +$8.30', 'take-profit-half $+1.96' ->
    'tp-half +$1.96'."""
    reps = (("blow-off-bank", "blowoff"), ("take-profit-quarter", "tp-qtr"),
            ("take-profit-half", "tp-half"), ("take-profit", "tp"),
            ("trailing-stop", "trail"), ("stop-loss", "stop"),
            ("conviction-fade", "conv-fade"), ("conviction-trim", "conv-trim"),
            ("momentum-fade", "mom-fade"), ("break-even-stop", "be-stop"),
            ("leader-exit", "ldr-exit"), ("re-look", "relook"))
    a = action
    for long, short in reps:
        a = a.replace(long, short)
    # money as '$+8.30' → '+$8.30' reads tighter and never splits
    import re
    a = re.sub(r"\$([+-])([\d.]+)", r"\1$\2", a)
    return a


def _growth_action_cell(action: str | None, dim: bool) -> Text:
    if not action:
        return Text("", style="bright_black")
    a = _shorten_action(action)
    if dim:
        return Text(a, style="bright_black")
    low = a.lower()
    if any(w in low for w in ("bought", "holding")) or "+$" in a:
        style = "bold green"
    elif any(w in low for w in ("stopped", "rug")) or "-$" in a:
        style = "bold red"
    else:
        style = "bold white"
    return Text(a, style=style)


def day_pct_cell(pct: float, dim: bool = False) -> Text:
    """Today's move — the growth board's ranking key. ▲/▼ + green/red; dim
    (stale) rows keep the arrow glyph, just greyed, so the column stays aligned."""
    arrow = "▲" if pct >= 0 else "▼"
    if dim:
        return Text(f"{arrow} {abs(pct):.0f}%", style="bright_black")
    return Text(f"{arrow} {abs(pct):.0f}%",
                style="bold green" if pct >= 0 else "bold red")


def launch_pipeline_panel(rows, max_rows: int = 40, width: int = 100,
                          wide: bool = True) -> Table:
    """Page-2 growth board: TODAY'S GAINERS, any age — ranked by today's move
    (chg_h24), so a 6-month-old and a newborn compete on one board. Dense,
    left-packed page-1 table language (fixed widths, no expand → no cavernous
    gaps). '~' on today% = derived from our day-window; from-birth multiple is
    '—' unless we caught the birth; coins not seen in 3min render dim."""
    # expand=True FILLS the terminal width (no cramped block floating in a sea
    # of empty space) — the flex columns (token, ours) absorb the extra room.
    t = Table(box=box.SIMPLE_HEAD, expand=True, pad_edge=False, width=width,
              padding=(0, 1), header_style="bold bright_black")
    # (name, justify, min_width, ratio) — ratio>0 flexes to fill the width.
    # token stays tight (symbols are short); the excess flows into the two
    # text columns (stage, ours) so nothing balloons or floats.
    cols = [("token", "left", 14, 0), ("age", "right", 7, 0),
            ("mcap", "right", 9, 0), ("today", "right", 9, 0),
            ("×birth", "right", 7, 0), ("smart", "left", 11, 0),
            ("stage", "left", 12, 1),
            ("🟢", "center", 2, 0), ("ours", "left", 18, 2)]
    if not wide:                      # narrow: money survives, detail yields
        cols = [c for c in cols if c[0] not in ("×birth", "🟢", "smart")]
    for name, j, w, ratio in cols:
        t.add_column(name, justify=j, no_wrap=True,
                     min_width=w,
                     ratio=ratio or None,
                     overflow="fold" if name == "ours" else "ellipsis")
    for r in (rows or [])[:max(1, max_rows)]:
        dim = bool(r.get("stale") or r.get("last_known"))
        base = "bright_black" if dim else ""
        age_min = float(r.get("age_s") or 0) / 60
        age_mark = "~" if r.get("age_approx") else ""
        day_mark = "~" if r.get("day_approx") else ""
        mult = r.get("mult")
        birth_txt = f"{mult:.1f}x" if mult else "—"
        # ° next to mcap flags a stale (last-known) reading; row is also dimmed
        mcap_txt = _fmt_mcap(r.get("cur_mcap")) + ("°" if dim else "")
        sym = Text((r.get("symbol") or "?")[:12], style=base or "bold")
        day = day_pct_cell(float(r.get("day_pct") or 0), dim)
        if day_mark:
            day = Text(day_mark, style="bright_black") + day
        cells = [sym,
                 Text(age_mark + fmt_age(age_min), style=base or "cyan"),
                 Text(mcap_txt, style=base or "white"),
                 day]
        if wide:
            cells.append(Text(birth_txt,
                              style="bright_black" if not mult
                              else (base or "white")))
            # 🧠 copyable roster wallets / 👁 watch-only sensor wallets in it
            cn = int(r.get("smart_copy") or 0)
            wn = int(r.get("smart_watch") or 0)
            parts = []
            if cn:
                parts.append(f"🧠 {cn}")
            if wn:
                parts.append(f"👁 {wn}")
            cells.append(Text("  ".join(parts),
                              style="bright_black" if dim else "magenta"))
        cells.append(_growth_stage_cell(r, dim))
        if wide:
            cells.append(Text(r.get("verdict") or "",
                              style=base or "white"))
        cells.append(_growth_action_cell(r.get("action"), dim))
        t.add_row(*cells)
    if not rows:
        empty = [Text("no gainers", style="dim"),
                 Text("", style="dim"), Text("today", style="dim")]
        empty += [""] * (len(cols) - len(empty))
        t.add_row(*empty)
    return t


def feed_panel(lines: list[str], max_rows: int, width: int = 100,
               scroll: int = 0) -> Text:
    # collapse runs of the same message: bot storms read as one line ×N
    rows: list[tuple[str, str, int]] = []
    for ln in lines:
        m = LINE_RE.match(ln.rstrip())
        if not m and rows:
            stamp, msg, n = rows[-1]
            rows[-1] = (stamp, f"{msg} {ln.strip()}", n)
            continue
        stamp, msg = (m.group(1), m.group(2)) if m else ("", ln.rstrip())
        if rows and rows[-1][1] == msg:
            rows[-1] = (stamp, msg, rows[-1][2] + 1)
        else:
            rows.append((stamp, msg, 1))
    txt = Text(no_wrap=True, overflow="crop")
    scroll = max(0, int(scroll or 0))
    max_rows = max(1, int(max_rows or 1))
    start = max(0, len(rows) - max_rows - scroll)
    for stamp, msg, n in rows[start:start + max_rows]:
        if stamp:
            txt.append(stamp + " ", style="bright_black")
        style = next((s for emoji, s in FEED_STYLES if emoji in msg[:8]),
                     "white")
        txt.append(msg, style=style)
        if n > 1:
            txt.append(f"  ×{n}", style="bold bright_black")
        txt.append("\n")
    if not lines:
        txt.append("… waiting for the market to do something stupid …",
                   style="dim")
    return txt


def money_strip(*, in_play_usd: float, open_pnl_usd: float, day_usd: float,
                live: bool, has_open: bool) -> Text:
    """One line in plain words for the operator: money on the table now,
    how it's doing, and profit locked today. 'made today' is realized
    (ledger-true); the up/down segment is the paper move on open
    positions only. Micro-bags stay OUT of it (owner ruling 2026-08-05):
    a bag's mark is full market value, not a gain, so adding it inflated
    the number — bags have their own display, and exactly one: the page-7
    BAGS book. Page 2 is open positions only, MONEY strip included.
    Lifetime pnl lives elsewhere
    (header `pnl` number; page-6 carries the prior-book line). A
    turnover/'spent today' figure
    was tried and removed — recycled-stake totals read as money lost
    (operator 2026-07-28); day_spent_sol stays visible on the pulse page
    for anyone who wants the busy-ness number."""
    def amt(v: float, signed: bool = False) -> str:
        mag = f"{abs(v):,.0f}" if abs(v) >= 100 else f"{abs(v):.2f}"
        sign = ("+" if v >= 0 else "-") if signed else ""
        return f"{sign}${mag}"

    # explicit colors everywhere: a Panel subtitle inherits the border
    # style, and dark-green "MONEY" on a dark terminal is invisible
    t = Text()
    t.append("MONEY  ", style="bold white")
    t.append(f"in play {amt(in_play_usd)}", style="bold white")
    if has_open:
        up = open_pnl_usd >= 0
        t.append(" · ", style="bright_black")
        t.append(f"{'up' if up else 'down'} {amt(abs(open_pnl_usd))} "
                 "right now", style="green" if up else "red")
    t.append(" · ", style="bright_black")
    t.append("made today ", style="white")
    t.append(amt(day_usd, signed=True),
             style="bold green" if day_usd >= 0 else "bold red")
    if live:
        # the warning earns its place only when money is real; in paper
        # mode silence is the label
        t.append(" · ", style="bright_black")
        t.append("REAL MONEY", style="bold red")
    return t


def header_bar(*, mode, daemon, ws_live, pushes, sol, scan_n, scan_age,
               n_radar, n_wallets, breaker, total_pnl_usd, regime,
               db=None, page=None, compact: bool = False,
               width: int | None = None, money: Text | None = None,
               era: dict | None = None, n_watch: int | None = None) -> Panel:
    """Status bar. One lifetime money number up here: `pnl` = the era-2
    realized total when the split is readable (2026-08-05 pricing cut;
    the pre-cut book lives ONLY on page 6's `prior book` line), else the
    legacy blended 'total pnl' (realized + open marks). The rest is in the
    MONEY strip on the same panel (in play / up-down / made today), and one
    concept gets one number on screen. Removed 2026-07-28 (operator: "why
    do we have 'day pnl' AND 'made today'?"): 'day pnl' was literally the
    same variable as the strip's 'made today'; 'unrl pnl' was the strip's
    up/down minus micro-bags (two similar-but-unequal numbers — moot since
    2026-08-05: the strip's up/down is positions-only too); 'invested'
    was lifetime recycled turnover, misread as money committed — the same
    trap that killed the strip's 'spent today' (a0226db)."""
    def assemble(show_clock: bool, show_db: bool,
                 show_radar: bool = True, show_watch: bool = True,
                 show_nav: bool = True) -> Text:
        h = Text()
        h.append(" memehound ", style="bold white on dark_green")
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
            h.append(" ws" if ws_live else " ws-", style="yellow")
            h.append(f"{pushes} ", style="bright_black")
        h.append(f"  SOL ${sol:,.0f}", style="bold")
        h.append(f" | #{scan_n}", style="white")
        if scan_age is not None:
            h.append(f" {scan_age:.0f}s", style="bright_black")
        h.append(f" | {page_label(page)}", style="cyan")
        if show_nav and not compact:
            # the map lives where the page number already is, so the answer
            # to "what does this key do" sits next to "where am I". It is
            # page-aware now: the radar names all four spokes, each spoke
            # names only the arrow that walks it home.
            h.append(f" | {nav_hint(page)}", style="bright_black")
        if compact:
            h.append(f" | radar {n_radar}", style="white")
        else:
            # roster = the COPY ROSTER (tracked.json), the number the
            # operator tracks against the 1,000 cap. It silently drifted to
            # "every streamed wallet" (roster + 600 watch tier + sensors +
            # slow, ~744) when the watch tier landed — callers now pass the
            # roster count here (2026-08-05 owner flag: "c 744"). Labels are
            # WORDS, not letters: `r43 | c36` was misread twice (r-as-roster,
            # 2026-08-04 owner flag) — short words cost ~11 cells, so the
            # drop ladder gained a rung: at 100 cols the radar count goes
            # before the money does; roster (the capped number) stays.
            # watch = the watch tier the daemon streams ("show watchers",
            # owner 2026-08-04); it sheds BEFORE roster on tight bars.
            seg = (f" | radar {n_radar} · roster {n_wallets}" if show_radar
                   else f" | roster {n_wallets}")
            if show_watch and n_watch:
                seg += f" · watch {n_watch}"
            h.append(seg, style="white")
        if not compact:
            if era is not None:
                # ONE pnl number (owner ruling, final): the era-2 running
                # total, labeled simply `pnl` — no dates, no split, no
                # second figure. The pre-cut total lives in exactly one
                # place: the page-6 `prior book` line.
                hp = float(era.get("honest_usd") or 0.0)
                h.append(f" | {eras.PNL_LABEL} ", style="white")
                h.append(f"${hp:+.2f}",
                         style="bold green" if hp >= 0 else "bold red")
            else:
                h.append(" | total pnl ", style="white")
                h.append(f"${total_pnl_usd:+.2f}",
                         style="bold green" if total_pnl_usd >= 0
                         else "bold red")
        if db and not compact and show_db:
            h.append(f"  | sensors {db.get('proven', 0)}✓ "
                     f"{db.get('promising', 0)}≈ "
                     f"of {db.get('graded', 0)}", style="magenta")
        if not compact and show_clock:
            h.append(f"  | {time.strftime('%H:%M:%S')}", style="bright_black")
        return h

    # money numbers must never fall off the right edge: drop the least
    # important segments (the nav hint, then the clock, then sensors, then
    # the watch count, then the radar count — watch sheds before roster,
    # which never sheds) until the bar fits.
    # The nav hint sheds FIRST: it is a teaching aid, and every rung below
    # it is a number. Shedding it first also leaves the four older rungs
    # byte-identical to what they rendered before the hint existed.
    h = assemble(True, True)
    if width:
        for flags in ((True, True, True, True, False),
                      (False, True, True, True, False),
                      (False, False, True, True, False),
                      (False, False, True, False, False),
                      (False, False, False, False, False)):
            if h.cell_len <= width - 2:
                break
            h = assemble(*flags)
    return Panel(Align.left(h), box=box.HEAVY, border_style="dark_green",
                 padding=0, subtitle=money, subtitle_align="left")


def _diagnostic_rows(snapshot, *, groups: set[str] | None = None,
                     exclude_groups: set[str] | None = None):
    rows = list(getattr(snapshot, "rows", []) or [])
    if groups is not None:
        rows = [row for row in rows if str(row.group) in groups]
    if exclude_groups is not None:
        rows = [row for row in rows if str(row.group) not in exclude_groups]
    return rows


def diagnostics_summary_panel(snapshot, wide: bool) -> Table:
    t = Table(expand=True, show_edge=False, box=None, padding=(0, 1),
              header_style="bold bright_black")
    t.add_column("section", no_wrap=True)
    t.add_column("state", no_wrap=True)
    t.add_column("checks", justify="right", no_wrap=True)
    t.add_column("attention", overflow="fold")
    rows = _diagnostic_rows(snapshot)
    if not rows:
        t.add_row("runtime", "[bright_black]UNKNOWN[/]", "0",
                  "waiting for first snapshot")
        return t
    style = {
        "OK": "green",
        "WARN": "yellow",
        "FAIL": "red",
        "UNKNOWN": "bright_black",
    }
    groups = []
    for row in rows:
        if row.group not in groups:
            groups.append(row.group)
    for group in groups:
        group_rows = [row for row in rows if row.group == group]
        worst = max(group_rows, key=lambda r: STATUS_ORDER.get(r.status, 1))
        issues = [f"{row.name}: {row.detail}" for row in group_rows
                  if row.status != "OK"]
        if not issues:
            issues = [f"{group_rows[0].name}: {group_rows[0].detail}"]
        t.add_row(str(group).upper(),
                  f"[{style.get(worst.status, 'white')}]{worst.status}[/]",
                  str(len(group_rows)),
                  " · ".join(issues[:3]))
    return t


def diagnostics_panel(snapshot, wide: bool, max_rows: int = 24,
                      *, groups: set[str] | None = None,
                      exclude_groups: set[str] | None = None) -> Table:
    t = Table(expand=True, show_edge=False, box=None, padding=(0, 1))
    t.add_column("area", style="bright_black", no_wrap=True)
    t.add_column("state", no_wrap=True)
    t.add_column("check", style="bold", no_wrap=True)
    t.add_column("detail", overflow="fold")
    if wide:
        t.add_column("lat", justify="right", no_wrap=True)
    style = {
        "OK": "green",
        "WARN": "yellow",
        "FAIL": "red",
        "UNKNOWN": "bright_black",
    }
    rows = _diagnostic_rows(snapshot, groups=groups,
                            exclude_groups=exclude_groups)[:max_rows]
    for row in rows:
        vals = [
            str(row.group),
            f"[{style.get(row.status, 'white')}]{row.status}[/]",
            str(row.name),
            str(row.detail),
        ]
        if wide:
            vals.append("" if row.latency_ms is None else f"{row.latency_ms:.0f}ms")
        t.add_row(*vals)
    if not rows:
        vals = ["runtime", "[bright_black]UNKNOWN[/]", "diagnostics",
                "waiting for first snapshot"]
        if wide:
            vals.append("")
        t.add_row(*vals)
    return t


def build(console, *, mode, daemon, ws_live, pushes, sol, scan_n, scan_s,
          scan_age, tokens, trader, prices, feed, n_wallets, breaker,
          attach_mode, charts=None, db=None, roster=None, diagnostics=None,
          n_watch: int | None = None,
          page: str | int | None = "trade", feed_scroll: int = 0,
          trades_scroll: int = 0, memehound_scroll: int | None = None,
          wallets_scroll: int = 0,
          ledger_closes=None,
          selected_position_mint: str | None = None,
          position_scroll: int = 0,
          lanes: dict | None = None,
          token_registry: dict | None = None,
          slow_roster: dict | None = None,
          trade_rows: list | None = None,
          launch_pipeline: list | None = None,
          search: dict | None = None,
          book_selected_mint: str | None = None,
          book_scroll: int | None = None,
          bag_selected_mint: str | None = None,
          bag_scroll: int = 0,
          health=None) -> Layout:
    page = page_key(page)
    # mcap for open bags is read from the in-memory token board only; when the
    # caller has no dedicated registry, index the ranked tokens we already hold.
    if token_registry is None:
        token_registry = {getattr(t, "mint", None): t for t in (tokens or [])}
    feed_scroll = max(0, int(feed_scroll or 0))
    trades_scroll = max(0, int(trades_scroll or 0))
    memehound_scroll = (
        0 if memehound_scroll is None
        else max(0, int(memehound_scroll or 0))
    )
    wallets_scroll = max(0, int(wallets_scroll or 0))
    wide = console.width >= WIDE_AT
    height = console.height
    s = trader.pnl_summary(prices)
    realized_pnl = s["realized_usd"]
    unrealized_pnl = s["unrealized_usd"]
    open_banked = s.get("open_banked_usd", 0.0)
    open_pnl = s.get("open_total_usd", unrealized_pnl)
    total_pnl = s.get("total_pnl_usd", realized_pnl + unrealized_pnl)
    day_pnl = s.get("day_realized_usd", 0.0)
    # MONEY strip inputs — all from state already in RAM, nothing re-parsed.
    # "in play" = cost basis of the open book; up/down = open POSITIONS
    # ONLY (owner ruling 2026-08-05). The old `+ bag_mark` term blended a
    # bag's FULL market value (not a gain) into a pnl number — and the
    # viewer's sparse `prices` dict rarely priced bag mints anyway, so the
    # figure meant three different things. Bags keep their own rows in the
    # page-3 book (marks from micro_bag_rows).
    positions = getattr(trader, "positions", None) or {}
    in_play = 0.0
    for p in positions.values():
        usd = float(getattr(p, "usd_in", 0.0) or 0.0)
        if not usd:
            usd = (float(getattr(p, "qty", 0.0) or 0.0)
                   * float(getattr(p, "entry_price", 0.0) or 0.0))
        in_play += usd
    money = money_strip(
        in_play_usd=in_play, open_pnl_usd=unrealized_pnl,
        day_usd=day_pnl, live=(mode == "LIVE"),
        has_open=bool(positions))
    # honest-pricing era split (2026-08-05 cut): read once per frame,
    # mtime-cached inside eras — the header and page 6 must never headline
    # a lifetime figure that blends inflated pre-cut marks into it
    try:
        era = eras.realized_split(str(getattr(trader, "data_dir", "") or ""))
    except Exception:
        era = None
    regime = None
    try:
        regime = trader.shadow.recent_hit_rate()
    except Exception:
        pass

    root = Layout()
    rows = [Layout(name="hdr", size=3)]
    if health is not None:
        rows.append(Layout(service_health_banner(health, console.width), name="health",
                           size=1))
    rows.append(Layout(name="body"))
    root.split_column(*rows)
    body = root["body"]
    radar_rows = max(5, min(12, height - 18))
    # Page 3 is one holdings book: positions and bags share one profit-ranked
    # table, cursor and viewport. Its command field is always visible; `/`
    # focuses it and Enter runs the existing parser/channel.
    search_supported = search is not None
    search = search or {}
    card = search.get("card") if page == "book" else None
    search_line = bool(page == "book" and search_supported)
    if page == "book":
        card_size = 7 if not search.get("status") else 8
        rows = [Layout(name="summary", size=1), Layout(name="book")]
        if card:
            rows.append(Layout(name="card", size=card_size))
        rows.append(Layout(name="actions", size=1))
        if search_line:
            rows.append(Layout(name="search", size=1))
        body.split_column(*rows)
        feed_rows = max(5, height - 7)
        lower_rows = feed_rows
    elif page == "growth":
        # letter page `d`: the GROWTH BOARD, full height, one panel
        body.split_column(Layout(name="pipeline"))
        feed_rows = max(5, height - 7)
        lower_rows = feed_rows
    elif page == "wallets":
        # letter page `e`: WALLET INTEL, full height, one panel
        body.split_column(Layout(name="wallets"))
        feed_rows = max(5, height - 7)
        lower_rows = feed_rows
    elif wide:
        if page == "ledger":
            body.split_column(Layout(name="lane_strip", size=1),
                              Layout(name="era_strip", size=1),
                              Layout(name="coins"))
            body["coins"].split_row(Layout(name="wins"),
                                    Layout(name="losses"))
            feed_rows = max(5, height - 9)
            lower_rows = feed_rows
        else:
            rows = [Layout(name="radar", size=radar_rows + 4),
                    Layout(name="lower")]
            body.split_column(*rows)
            if page == "diag":
                body["lower"].split_row(Layout(name="api", ratio=2),
                                        Layout(name="diag_detail", ratio=3))
            elif lanes is not None and trade_lanes_width(console.width):
                body["lower"].split_row(Layout(name="pos", ratio=1),
                                        Layout(name="lanes", size=LANES_W))
            else:
                body["lower"].split_row(Layout(name="pos", ratio=1))
            feed_rows = max(5, height - radar_rows - 10)
            lower_rows = feed_rows
    else:
        if page == "ledger":
            # narrow terminals stack the two halves instead of side-by-side
            body.split_column(Layout(name="lane_strip", size=1),
                              Layout(name="era_strip", size=1),
                              Layout(name="wins"), Layout(name="losses"))
            feed_rows = max(3, (height - 12) // 2)
            lower_rows = feed_rows
        else:
            rows = [Layout(name="radar", ratio=3)]
            if page == "diag":
                rows.extend([Layout(name="api", ratio=2),
                             Layout(name="diag_detail", ratio=2)])
            else:
                rows.append(Layout(name="pos", ratio=2))
            body.split_column(*rows)
            radar_rows = max(4, height // 3)
            feed_rows = max(3, height // 4)
            lower_rows = feed_rows

    # header 'c' = copy roster size (tracked.json). n_wallets arrives as
    # len(tracker.wallets) = EVERYTHING streamed (roster + 600-wallet watch
    # tier + sensors + slow ≈ 744) — that read as a wrong roster count
    # (owner 2026-08-05). The roster dict handed to this frame is the truth.
    n_roster = len(roster) if roster else n_wallets
    if getattr(trader, "persist", True) is False:
        state_load = getattr(trader, "state_load", None)
        status = getattr(getattr(state_load, "status", None), "value", None)
        status = str(status or "DISABLED").upper()
        # `top` intentionally loads a read-only Trader, so persist=False is
        # normal there and says nothing about the watch daemon's writer. Only
        # an invalid state load proves that the daemon disabled persistence.
        if status in {"CORRUPT", "PARTIAL"}:
            persistence_warning = f"STATE {status}: PERSISTENCE OFF"
            breaker = (f"{persistence_warning} | {breaker}"
                       if breaker else persistence_warning)
    root["hdr"].update(header_bar(
        mode=mode, daemon=daemon, ws_live=ws_live, pushes=pushes, sol=sol,
        scan_n=scan_n, scan_age=scan_age, n_radar=len(tokens),
        n_wallets=n_roster, n_watch=n_watch, breaker=breaker,
        total_pnl_usd=total_pnl,
        regime=regime, db=db, page=page, compact=not wide,
        width=console.width, money=money, era=era))
    if page not in ("ledger", "book", "growth", "wallets"):
        # on-page legend for the wallet column: plain words, no decoding
        # needed (owner: no cryptic letters)
        smart_legend = (" · roster+watch = our wallets in the coin"
                        if wide and console.width >= SMART_COL_AT else "")
        radar_title = (f"[bold]DIAGNOSTICS[/] [bright_black]"
                       f"{getattr(diagnostics, 'worst_status', 'UNKNOWN')}[/]"
                       if page == "diag"
                       else f"[bold]RADAR[/] [bright_black]{scan_s:.0f}s scan · "
                       f"5m / 30m / 1h{smart_legend}[/]")
        body["radar"].update(Panel(
            diagnostics_summary_panel(diagnostics, wide) if page == "diag"
            else radar_table(tokens, wide, radar_rows, roster=roster,
                             width=console.width),
            title=radar_title,
            title_align="left", box=box.ROUNDED, border_style="bright_black"))
    if page == "growth":
        # letter page `d`: the GROWTH BOARD, restored as its own page (owner
        # ruling 2026-08-09). j/k scroll it via `feed_scroll`.
        grows = max(8, feed_rows)
        allrows = launch_pipeline or []
        gscroll = min(max(0, int(feed_scroll or 0)),
                      max(0, len(allrows) - 1))
        visible = allrows[gscroll:]
        shown = min(len(visible), grows)
        live_n = sum(1 for r in visible[:grows]
                     if not (r.get("stale") or r.get("last_known")))
        scroll_tag = f" · row {gscroll + 1}" if gscroll else ""
        body["pipeline"].update(Panel(
            launch_pipeline_panel(visible, grows,
                                  max(60, console.width - 4), wide=wide),
            title=f"[bold]GROWTH BOARD[/] [bright_black]today's gainers · "
                  f"any age · showing {shown} ({live_n} live) · "
                  f"by today's move{scroll_tag}[/]",
            title_align="left", box=box.ROUNDED, border_style="bright_black"))
    if page == "wallets":
        # letter page `e`: WALLET INTEL, restored as its own page (owner
        # ruling 2026-08-09). j/k scroll it via `wallets_scroll`.
        wrows = max(8, feed_rows)
        scroll_tag = (f" · row {wallets_scroll + 1}"
                      if wallets_scroll else "")
        body["wallets"].update(Panel(
            wallets_intel_panel(roster or {}, wrows, scroll=wallets_scroll),
            title=f"[bold]WALLET INTEL[/] [bright_black]"
                  f"ranked {len(roster or {})}{scroll_tag}[/]",
            title_align="left", box=box.ROUNDED, border_style="bright_black"))
    if page == "ledger":
        # page 6 (key 's'): profits left, losses right, ONE ROW PER COIN,
        # latest close first, shared scroll. Lifetime pnl lives in the
        # header; the pre-cut book gets its one small `prior book` line
        # here — "made today" already sits in the MONEY strip above.
        closes = ledger_closes or []
        # WHAT is making the money: per-lane strip above the coin panels.
        # day_lane_pnl memoizes on ledger mtimes — free on unchanged files.
        day_lanes = getattr(trader, "day_lane_pnl", None)
        body["lane_strip"].update(
            lane_money_strip(day_lanes() if callable(day_lanes) else None))
        # the pre-cut book, in its ONE allowed place (owner ruling): a
        # small `prior book $X` line — the header's `pnl` number is the
        # era-2 book, and this replaces the old blended 'all time' subtitle
        body["era_strip"].update(
            prior_book_line(era, s.get("realized_usd")))
        wn, wsum, ln_, lsum = pnl_split_totals(closes)
        scroll = max(0, int(trades_scroll or 0))
        scroll_tag = f" · row {scroll + 1}" if scroll else ""
        window_net = wsum + lsum
        half_w = console.width // 2 if wide else console.width
        body["wins"].update(Panel(
            pnl_split_panel(closes, True, max_rows=max(8, feed_rows),
                            scroll=scroll, width=half_w),
            title=f"[bold green]WINNING COINS[/] [bright_black]{wn} coins · "
                  f"+${wsum:.2f} · latest first{scroll_tag}[/]",
            title_align="left", box=box.ROUNDED, border_style="green"))
        body["losses"].update(Panel(
            pnl_split_panel(closes, False, max_rows=max(8, feed_rows),
                            scroll=scroll, width=half_w),
            title=f"[bold red]LOSING COINS[/] [bright_black]{ln_} coins · "
                  f"-${abs(lsum):.2f} · latest first{scroll_tag}[/]",
            subtitle=f"[bright_black]shown period net "
                     f"{window_net:+.2f}[/]",
            subtitle_align="right",
            title_align="left", box=box.ROUNDED, border_style="red"))
    if page == "book":
        all_positions = ordered_positions_by_pnl(
            getattr(trader, "positions", {}) or {}, prices)
        all_bags = micro_bag_rows(trader, prices)
        holdings = book_holding_rows(trader, prices)
        summary = positions_summary_line(trader, prices)
        if all_bags:
            summary.append(" · ", style="bright_black")
            summary.append(f"{len(all_bags)} bags", style="bold cyan")
        body["summary"].update(summary)
        book_rows = book_holdings_max_rows(
            height, has_positions=bool(all_positions),
            has_bags=bool(all_bags), search_line=search_line,
            card=bool(card),
            card_status=bool(card and search.get("status")))
        book_scroll = max(0, int((trades_scroll if book_scroll is None
                                  else book_scroll) or 0))
        selected_book_mint = book_selected_mint or bag_selected_mint
        visible, book_scroll, total_holdings = position_window(
            holdings, selected_book_mint, book_rows, book_scroll)
        selected_holding = next(
            (row for row in holdings if row["mint"] == selected_book_mint),
            holdings[0] if holdings else None)
        scroll_tag = f" · row {book_scroll + 1}" if book_scroll else ""
        shown = len(visible)
        window_tag = (f" · showing {book_scroll + 1}-"
                      f"{book_scroll + shown} of {total_holdings}{scroll_tag}"
                      if total_holdings > shown else "")
        body["book"].update(Panel(
            book_holdings_table(visible, width=console.width,
                                selected_mint=selected_book_mint),
            title=f"[bold]BOOK[/] [bright_black]{len(all_positions)} "
                  f"positions · {len(all_bags)} bags · profit$ high to low · "
                  f"j/k rows"
                  f"{window_tag}[/]",
            title_align="left", box=box.ROUNDED,
            border_style="bright_black"))
        body["actions"].update(book_action_bar(selected_holding))
        if search_line:
            body["search"].update(search_input_text(
                str(search.get("text") or ""),
                bool(search.get("active")),
                str(search.get("status") or "")))
        if card:
            body["card"].update(Panel(
                coin_card_panel(card, str(search.get("status") or "")),
                title="[bold]COIN[/] [bright_black]found · esc closes[/]",
                title_align="left", box=box.ROUNDED, border_style="cyan"))
    if page == "diag":
        body["api"].update(Panel(
            diagnostics_panel(diagnostics, wide, feed_rows,
                              groups={"providers"}),
            title="[bold]API[/] [bright_black]providers[/]",
            title_align="left", box=box.ROUNDED,
            border_style="bright_black"))
        body["diag_detail"].update(Panel(
            diagnostics_panel(diagnostics, wide, feed_rows,
                              exclude_groups={"providers"}),
            title="[bold]SYSTEM[/] [bright_black]runtime · data · config[/]",
            title_align="left", box=box.ROUNDED,
            border_style="bright_black"))
    elif page == "trade":
        pos_w = console.width
        if wide and lanes is not None and trade_lanes_width(console.width):
            pos_w -= LANES_W
        body["pos"].update(Panel(
            positions_panel(trader, prices, roster=roster or {},
                            selected_mint=selected_position_mint,
                            max_rows=trade_position_max_rows(
                                console.width, console.height),
                            scroll=position_scroll,
                            token_registry=token_registry,
                            slow_roster=slow_roster or {},
                            width=pos_w),
            # no unrl figure here: the MONEY strip's 'up/down right now' on
            # the same screen already carries the open-book move (incl.
            # micro-bags) — two similar-but-unequal numbers confuse (2026-07-28)
            title=f"[bold]POSITIONS[/] [bright_black]open {s['open']} · "
                  f"closed {s['closed']} · "
                  f"banked ${open_banked:+.2f}[/]",
            title_align="left", box=box.ROUNDED, border_style="bright_black"))
        if lanes is not None and trade_lanes_width(console.width):
            body["lanes"].update(Panel(
                lanes_panel(lanes),
                title="[bold]LANES[/] [bright_black]entry gates · "
                      "blocks last 15m[/]",
                title_align="left", box=box.ROUNDED,
                border_style="bright_black"))
    return root
