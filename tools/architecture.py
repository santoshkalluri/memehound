#!/usr/bin/env python3
"""Draw docs/images/architecture.svg and .png (the PNG step needs playwright with Chromium)."""
from html import escape
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "docs/images"
ORANGE, CYAN, GREEN, VIOLET, GREY, TEXT = "#FFB86C", "#8BE9FD", "#50FA7B", "#BD93F9", "#9AA0B8", "#F8F8F2"
parts = []


def text(x, y, words, size=15, colour=TEXT, weight=400, anchor="middle", mono=False):
    family = "'DejaVu Sans Mono',monospace" if mono else "'Noto Sans','DejaVu Sans',sans-serif"
    parts.append(f'<text x="{x}" y="{y}" font-size="{size}" fill="{colour}" font-weight="{weight}" '
                 f'text-anchor="{anchor}" font-family="{family}">{escape(words)}</text>')


def box(x, y, w, h, title, lines=(), files="", colour=VIOLET):
    parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="#343746" stroke="{colour}" '
                 'stroke-width="2"/>')
    middle, row = x + w / 2, y + 32
    text(middle, row, title, 19, colour, 700)
    for line in lines:
        row += 24
        text(middle, row, line, 15)
    if files:
        text(middle, y + h - 14, files, 12.5, GREY, mono=True)


def arrow(points, colour=GREY, both=False, dashed=False):
    path = "M" + " L".join(f"{x},{y}" for x, y in points)
    name = colour.strip("#")
    parts.append(f'<path d="{path}" fill="none" stroke="{colour}" stroke-width="2.5" stroke-linejoin="round" '
                 f'marker-end="url(#a{name})"' + (f' marker-start="url(#a{name})"' if both else "")
                 + (' stroke-dasharray="7 6"' if dashed else "") + "/>")


box(330, 20, 540, 96, "Public data", ("new coins, prices, trades and wallets on Solana",), "DexScreener  GeckoTerminal  Pump.fun  RPC", TEXT)
parts.append('<rect x="40" y="150" width="1120" height="612" rx="18" fill="#21222C" stroke="#6272A4" stroke-width="2"/>')
text(64, 180, "memehound", 20, TEXT, 700, "start")
text(206, 180, "one Python program", 14, GREY, 400, "start")
box(90, 212, 440, 92, "Radar", ("finds new and trending coins",), "scanner.py  sources.py", ORANGE)
box(670, 212, 440, 92, "Scout", ("finds wallets and grades their real profit",), "scout.py  clusters.py", CYAN)
box(90, 360, 440, 116, "Safety check", ("Can you sell it? Who holds it?", "Is the crowd real or faked?"), "safety.py  tape.py  forensics.py", ORANGE)
box(670, 360, 440, 116, "Tracker", ("watches the graded wallets", "and sees their buys within seconds"), "tracker.py  rpc.py", CYAN)
box(330, 532, 540, 92, "Paper trader", ("buys and sells with pretend money, with fees and slippage",), "trader.py  fees.py", VIOLET)
box(90, 650, 440, 88, "Dashboard", ("live view in your terminal",), "ui.py", GREEN)
box(670, 650, 440, 88, "Ledger and report", ("every trade and its reason",), "data/ledger.jsonl", GREEN)
arrow([(430, 118), (330, 206)], ORANGE)
arrow([(770, 118), (870, 206)], CYAN)
arrow([(310, 306), (310, 354)], ORANGE)
arrow([(890, 306), (890, 354)], CYAN)
arrow([(400, 478), (470, 526)], ORANGE)
arrow([(800, 478), (730, 526)], CYAN)
arrow([(430, 626), (380, 646)], GREEN)
arrow([(770, 626), (820, 646)], GREEN)

markers = "".join(f'<marker id="a{c.strip("#")}" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" '
                  f'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{c}"/></marker>'
                  for c in (ORANGE, CYAN, GREEN, GREY))
svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 796" width="1200" height="796">'
       f'<title>How memehound works</title><defs>{markers}</defs>'
       f'<rect width="1200" height="796" rx="18" fill="#282A36"/>{"".join(parts)}</svg>\n')
OUT.mkdir(parents=True, exist_ok=True)
(OUT / "architecture.svg").write_text(svg)
from playwright.sync_api import sync_playwright  # noqa: E402
with sync_playwright() as pw:
    page = pw.chromium.launch().new_page(viewport={"width": 1200, "height": 796}, device_scale_factor=1.6)
    page.set_content("<style>body{margin:0;background:transparent}svg{display:block}</style>" + svg)
    page.screenshot(path=str(OUT / "architecture.png"), omit_background=True)
