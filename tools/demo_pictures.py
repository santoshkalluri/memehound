#!/usr/bin/env python3
"""Make the README pictures: the real tables and the real scoring, with made-up coins.

    .venv/bin/python tools/demo_pictures.py      # writes docs/images/*.svg (no network, no trading)
"""
import io
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from rich.console import Console, Group  # noqa: E402
from rich.panel import Panel  # noqa: E402
from rich.terminal_theme import TerminalTheme  # noqa: E402
from rich.text import Text  # noqa: E402
from memehound import config, safety, ui  # noqa: E402
from memehound.models import Token  # noqa: E402

THEME = TerminalTheme((40, 42, 54), (248, 248, 242),
                      [(33, 34, 44), (255, 85, 85), (80, 250, 123), (241, 250, 140), (189, 147, 249), (255, 121, 198), (139, 233, 253), (248, 248, 242)],
                      [(130, 140, 180), (255, 110, 110), (105, 255, 148), (255, 255, 165), (214, 172, 255), (255, 146, 223), (164, 255, 255), (255, 255, 255)])
cfg = config.load(str(ROOT / "config.example.yaml"))
NOW = time.time()


def coin(symbol, age_min, liq, cap, vol5, moves, buys, sells, **facts):
    m5, m30, h1 = moves
    tok = Token(mint=(symbol + "Demo1111111111111111111111111111111111111")[:43], symbol=symbol, price_usd=cap / 1e9,
                liquidity_usd=liq, fdv=cap, market_cap_usd=cap, vol_m5=vol5, vol_h1=vol5 * 7, vol_h24=vol5 * 30,
                buys_m5=buys, sells_m5=sells, buys_h1=buys * 8, sells_h1=sells * 8, chg_m5=m5, chg_m30=m30, chg_h1=h1,
                chg_h24=h1, pair_created_ms=int((NOW - age_min * 60) * 1000), sources={"dexscreener", "gecko-new"}, socials=2)
    base = dict(mint_renounced=True, freeze_renounced=True, rug_score=4, top10_pct=14, roundtrip_pct=97, tape_organic=82,
                token2022=False)
    for key, value in {**base, **facts}.items():
        setattr(tok, key, value)
    tok.spark = facts.get("spark", "▂▃▄▅▆▇")
    safety.score(tok, cfg)
    return tok


coins = [
    coin("MOONCAT", 42, 118_000, 940_000, 61_000, (9, 21, 64), 190, 88, in_roster=2, in_watch=5, trend=6),
    coin("TOASTER", 95, 84_000, 610_000, 33_000, (6, 12, 38), 120, 70, in_roster=1, in_watch=3, top10_pct=19, trend=3),
    coin("DUCKBOT", 18, 31_000, 210_000, 24_000, (14, 30, 71), 96, 61, top10_pct=33, rug_score=26, tape_organic=58, spark="▂▂▃▅▅▆"),
    coin("SNOOZE", 380, 52_000, 330_000, 2_100, (-2, -5, -11), 11, 17, tape_organic=71, spark="▆▅▄▃▂▂", trend=-4),
    coin("PAPERHAT", 27, 22_000, 480_000, 40_000, (22, 55, 140), 260, 31, top10_pct=61, tape_organic=18, spark="▁▂▅▇▇▇",
         rug_risks=["Top 10 holders high ownership"], rug_score=58),
    coin("TRAPDOOR", 9, 19_000, 150_000, 18_000, (31, 80, 80), 140, 2, roundtrip_pct=0, spark="▁▃▅▇▇▇"),
    coin("FREEZER", 55, 40_000, 260_000, 9_000, (3, 8, 15), 40, 28, freeze_renounced=False, mint_renounced=False),
]


def save(name, title, width, *parts):
    console = Console(width=width, record=True, file=io.StringIO(), force_terminal=True, color_system="truecolor")
    console.print(Group(*parts))
    out = ROOT / "docs/images" / f"{name}.svg"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(console.export_svg(title=title, theme=THEME, unique_id=name))
    print(name, [(t.symbol, t.verdict, round(t.safety), round(t.momentum)) for t in coins] if name == "radar" else "")


head = Text.assemble((" memehound ", "bold black on yellow"), ("  PAPER ", "bold green"), ("no real money   ", "dim"),
                     ("made-up coins for the demo", "dim"))
save("radar", "memehound: radar", 138, head, Text(), ui.radar_table(coins, True, width=138), Text(),
     Text.assemble(("🟢 passes both checks   🟡 watch   🔴 stay away     ", ""),
                   ("exit = % of your money you get back if you buy and sell right away", "dim")))
t0 = NOW - 3600
rows = [
    dict(kind="open", t=t0 + 60, symbol="MOONCAT", reason="convergence", sol=0.05, price=0.00094),
    dict(kind="close", t=t0 + 700, symbol="MOONCAT", reason="tp-quarter", fraction=0.25, price=0.00133, pnl_usd=0.94),
    dict(kind="close", t=t0 + 1300, symbol="MOONCAT", reason="trailing-stop", fraction=0.75, price=0.00109, pnl_usd=0.71),
    dict(kind="open", t=t0 + 1500, symbol="TOASTER", reason="fresh-green", sol=0.025, price=0.00061),
    dict(kind="open", t=t0 + 1700, symbol="DUCKBOT", reason="convergence", sol=0.05, price=0.00021),
    dict(kind="close", t=t0 + 1900, symbol="DUCKBOT", reason="stop-loss", fraction=1, price=0.00015, pnl_usd=-2.61),
    dict(kind="close", t=t0 + 2600, symbol="TOASTER", reason="max-hold", fraction=1, price=0.00058, pnl_usd=-0.37),
]
save("trades", "memehound: paper trades", 96, head, Text(), ui.trade_ledger_panel(rows[::-1], width=96), Text(),
     Text("Every buy and sell is written down with its reason.", style="dim"))
