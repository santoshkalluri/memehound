"""Page-2 (ops) view: positions + LAUNCHES + HAPPENINGS replace the old
intelligence panels (which duplicated page 1). 2026-07-15 rework."""
from rich.console import Console

from memehound import ui


class _Shadow:
    def recent_hit_rate(self):
        return (0.3, 12)


class _Trader:
    executor = None
    positions = {}
    closed = []
    equity = []
    conv_scores = {}
    shadow = _Shadow()

    def pnl_summary(self, _p):
        return {"realized_usd": 5.0, "unrealized_usd": -1.0, "open": 0,
                "closed": 10, "open_banked_usd": 0.0, "open_total_usd": -1.0,
                "total_pnl_usd": 4.0, "day_realized_usd": 2.0,
                "overall_spent_sol": 1.0}

    def breaker_status(self, _s):
        return None

    def recent_close_rows(self):
        return []


_FEED = [
    "01:36:01 🚀 launch: RUNE dev buy 0.30 SOL (watching 128)",
    "01:36:05 🚀 launch: HBULL dev buy 0.00 SOL (watching 129)",
    "01:34:00 🟩 PAPER BUY RUNE 0.06 SOL @ $0.00008 (re-look:stack)",
    "01:34:20 🟥 PAPER SELL RUNE 25% @ $0.00011 (+40%, take-profit-quarter)",
    "01:35:00 🔥 confluence: 6 tokens with 2+ families",
    "01:35:10 🛰 wallet feed heartbeat noise",
    "01:35:12 📡 scan #5: 45 on radar",
    "01:35:20 🧪 explore probe (fresh-green) shrimp",
    "01:35:30 🌧 regime gate: fresh-green parked",
]


def _render(page, width=150, feed=_FEED):
    console = Console(record=True, width=width, height=40)
    console.print(ui.build(
        console, mode="PAPER", daemon=None, ws_live=True, pushes=0, sol=150,
        scan_n=5, scan_s=9.0, scan_age=None, tokens=[], trader=_Trader(),
        prices={}, feed=feed, n_wallets=70, breaker=None, attach_mode=False,
        page=page, token_registry={}, roster={}, slow_roster={}))
    return console.export_text()


def test_launch_feed_lines_keeps_only_launches():
    got = ui.launch_feed_lines(_FEED)
    assert len(got) == 2
    assert all("🚀" in ln for ln in got)


def test_happenings_excludes_launch_and_heartbeat_noise():
    got = ui.happenings_lines(_FEED)
    assert not any("🚀" in ln for ln in got)      # launches have their panel
    assert not any("🛰" in ln for ln in got)      # wallet heartbeat dropped
    assert not any("📡" in ln for ln in got)      # scan noise dropped
    assert any("re-look" in ln for ln in got)     # our trade kept
    assert any("🧪" in ln for ln in got)          # explore probe kept
    assert any("🌧" in ln for ln in got)          # regime event kept


def test_ops_page_shows_positions_launches_and_happenings():
    out = _render("intel")
    assert "POSITIONS" in out
    assert "LAUNCHES" in out
    assert "HAPPENINGS" in out
    # the old duplicated intelligence panel title is gone from page 2
    assert "INTELLIGENCE" not in out
    # launches surface here, heartbeat noise does not
    assert "RUNE" in out
    assert "wallet feed heartbeat" not in out


def test_ops_page_renders_narrow_without_crashing():
    out = _render("intel", width=100)
    assert "POSITIONS" in out
    assert "LAUNCHES" in out
    assert "HAPPENINGS" in out


def test_ops_page_empty_feed_shows_placeholders_not_crash():
    out = _render("intel", feed=[])
    assert "LAUNCHES" in out and "HAPPENINGS" in out


def test_page1_trade_still_has_radar():
    out = _render("trade")
    assert "RADAR" in out          # page 1 untouched
    assert "POSITIONS" in out


def test_page_label_reads_ops():
    assert ui.page_label("intel") == "page 2/5 ops"
