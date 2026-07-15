"""Page-2 (ops) view: TRADE LEDGER (buys+sells) on top, GROWTH BOARD (today's
coins ranked by growth from birth) below, HAPPENINGS strip. 2026-07-15."""
import time

from rich.console import Console

from memehound import ui
from memehound.launch import Launch, pipeline_rows, growth_rows
from memehound.config import load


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
        return {"realized_usd": 5.0, "unrealized_usd": -1.0, "open": 2,
                "closed": 10, "open_banked_usd": 0.0, "open_total_usd": -1.0,
                "total_pnl_usd": 4.0, "day_realized_usd": 2.0,
                "overall_spent_sol": 1.0}

    def breaker_status(self, _s):
        return None

    def recent_close_rows(self, _n=60):
        return []


_TRADES = [
    {"kind": "open", "t": 1784080000, "symbol": "RUNE",
     "reason": "re-look:stack", "sol": 0.06, "price": 8e-5},
    {"kind": "close", "t": 1784080200, "symbol": "RUNE",
     "reason": "take-profit-quarter", "fraction": 0.25, "price": 11e-5,
     "pnl_usd": 0.61},
    {"kind": "close", "t": 1784080300, "symbol": "RUNE",
     "reason": "stop-loss", "fraction": 1.0, "price": 5e-5, "pnl_usd": -1.20},
]

_NOW = time.time()
_GROWTH = [
    {"mint": "brainmint", "symbol": "brain", "age_s": 20 * 3600,
     "birth_mcap": 8000, "cur_mcap": 348000, "peak_mcap": 1600000,
     "mult": 43.5, "peak_mult": 200.0, "approx": True, "last_known": False,
     "stage": "graduated", "veto": None, "qualified": False, "verdict": "🟢",
     "score": 80, "dev_sold": False, "action": "copy +$2.58"},
    {"mint": "RUNEmint", "symbol": "RUNE", "age_s": 2 * 3600,
     "birth_mcap": 6000, "cur_mcap": 95000, "peak_mcap": 126000,
     "mult": 15.8, "peak_mult": 21.0, "approx": False, "last_known": False,
     "stage": "qualified", "veto": None, "qualified": True, "verdict": "🟢",
     "score": 88, "dev_sold": False, "action": "BOUGHT re-look"},
    {"mint": "HOPmint", "symbol": "HOPIUM", "age_s": 23 * 3600,
     "birth_mcap": 18000, "cur_mcap": 6000, "peak_mcap": 40000,
     "mult": 0.3, "peak_mult": 2.0, "approx": False, "last_known": False,
     "stage": "vetoed", "veto": "bundle-shaped-sizes", "qualified": False,
     "verdict": None, "score": None, "dev_sold": False, "action": None},
    {"mint": "ZOMBmint", "symbol": "ZOMBIE", "age_s": 10 * 3600,
     "birth_mcap": 20000, "cur_mcap": 4000, "peak_mcap": 25000,
     "mult": 0.2, "peak_mult": 1.25, "approx": False, "last_known": True,
     "stage": "graduated", "veto": None, "qualified": False, "verdict": "🔴",
     "score": 20, "dev_sold": False, "action": None},
]
_FEED = ["01:35:00 🔥 confluence: 6 tokens", "01:35:10 🛰 heartbeat noise",
         "01:35:30 🌧 regime gate: fresh-green parked"]


def _render(page="intel", width=150, trades=_TRADES, growth=_GROWTH,
            feed=_FEED):
    console = Console(record=True, width=width, height=42)
    console.print(ui.build(
        console, mode="PAPER", daemon=None, ws_live=True, pushes=0, sol=150,
        scan_n=5, scan_s=9.0, scan_age=None, tokens=[], trader=_Trader(),
        prices={}, feed=feed, n_wallets=70, breaker=None, attach_mode=False,
        page=page, token_registry={}, roster={}, slow_roster={},
        trade_rows=trades, launch_pipeline=growth))
    return console.export_text()


# ---- panels

def test_ops_page_growth_on_top_ledger_below():
    out = _render()
    assert "GROWTH BOARD" in out
    assert "TRADE LEDGER" in out
    assert "HAPPENINGS" in out
    # growth board is the star — it sits ABOVE the trade ledger
    assert out.index("GROWTH BOARD") < out.index("TRADE LEDGER")
    assert "INTELLIGENCE" not in out          # old duplicate panel gone
    assert "POSITIONS" not in out             # positions live on page 1 now


def test_ops_panels_match_page1_box_and_columns():
    out = _render()
    page1 = _render(page="trade")
    # page 1 uses rounded-box panels — page 2 must use the same corners
    assert "╭" in page1 and "╭" in out
    # growth board reads as aligned columns (page-1 SIMPLE_HEAD table), not
    # pipe-separated text — its header row carries the column names
    for col in ("token", "born", "now", "growth", "stage", "ours"):
        assert col in out
    # trade ledger is columnar too
    for col in ("side", "price", "pnl"):
        assert col in out
    # rows render inside a SIMPLE_HEAD table (header underline rule present),
    # not the old pipe-separated inline text
    assert "────" in out


def test_trade_ledger_shows_buys_sells_and_colored_pnl():
    out = _render()
    assert "BUY" in out and "SELL" in out
    assert "RUNE" in out
    assert "$+0.61" in out                     # a bank
    assert "$-1.20" in out                     # a loss
    assert "re-look:stack" in out              # lane on the buy row


def test_growth_board_ranks_by_multiple_and_shows_birth_to_now():
    out = _render()
    # brain (43.5x) ranks above HOPIUM (0.3x) in the growth board (both only
    # appear there — RUNE is confounded by the trade ledger above)
    assert out.index("brain") < out.index("HOPIUM")
    assert "$8k" in out and "$348k" in out     # born → now
    assert "43.5x" in out
    assert "200x" in out                       # peak multiple column


def test_growth_board_marks_approx_and_last_known():
    out = _render()
    assert "~$8k" in out                       # brain baseline is first-seen
    assert "last-known" in out                 # ZOMBIE no longer scanned


def test_growth_board_carries_stage_and_our_action():
    out = _render()
    assert "qualified" in out                  # RUNE stage
    assert "bundle-shaped-" in out             # HOPIUM veto (stage col)
    assert "BOUGHT re-look" in out             # our action column
    assert "copy +$2.58" in out


def test_happenings_excludes_heartbeat_keeps_events():
    out = _render()
    assert "heartbeat" not in out              # 🛰 noise dropped
    assert "confluence" in out or "🔥" in out
    assert "regime" in out or "🌧" in out


def test_ops_page_narrow_renders():
    out = _render(width=100)
    assert "TRADE LEDGER" in out
    assert "GROWTH BOARD" in out


def test_ops_page_empty_states():
    out = _render(trades=[], growth=[], feed=[])
    assert "TRADE LEDGER" in out
    assert "no launches" in out


def test_page1_trade_untouched():
    out = _render(page="trade")
    assert "RADAR" in out
    assert "POSITIONS" in out                   # positions still on page 1


def test_page_label_reads_ops():
    assert ui.page_label("intel") == "page 2/5 ops"


# ---- pure growth_rows builder

def test_growth_rows_ranks_and_windows():
    now = 1_000_000.0
    tracked = {
        "A": {"symbol": "A", "birth_mcap": 6000, "birth_t": now - 3600,
              "peak_mcap": 120000, "last_mcap": 90000, "last_t": now - 30,
              "approx": False},
        "B": {"symbol": "B", "birth_mcap": 8000, "birth_t": now - 20 * 3600,
              "peak_mcap": 1_600_000, "last_mcap": 400000, "last_t": now - 40,
              "approx": True},
        "OLD": {"symbol": "OLD", "birth_mcap": 5000,
                "birth_t": now - 30 * 3600, "peak_mcap": 9000,
                "last_mcap": 9000, "last_t": now - 100, "approx": False},
    }
    rows = growth_rows(tracked, now, limit=12)
    syms = [r["symbol"] for r in rows]
    assert syms == ["B", "A"]                  # 50x before 15x, OLD windowed out
    assert rows[0]["approx"] is True
    assert rows[1]["approx"] is False


def test_growth_rows_flags_last_known_and_empty():
    now = 1_000_000.0
    tracked = {"S": {"symbol": "S", "birth_mcap": 1000, "birth_t": now - 600,
                     "peak_mcap": 5000, "last_mcap": 3000,
                     "last_t": now - 9000, "approx": False}}
    rows = growth_rows(tracked, now, limit=12)
    assert rows[0]["last_known"] is True        # last seen > 3 min ago
    assert growth_rows({}, now) == []


# ---- pipeline_rows stage classifier still used to feed the board's stage col

def _mk(sym, age_min, dev, raised, complete=False, buyers=0):
    now = time.time()
    l = Launch(mint=sym + "mint", creator="c", curve="cv",
               t0=now - age_min * 60, symbol=sym)
    l.dev_buy_sol = dev
    l.sol_raised = raised
    l.complete = complete
    l.buyers = {f"w{i}": {"sol": 0.2, "tok": 1, "t": now}
                for i in range(buyers)}
    return l


def test_pipeline_rows_classifies_stage():
    lcfg = load().launch
    grad = _mk("GRAD", 5, 1.0, 60, complete=True)
    veto = _mk("VETO", 5, 50, 60, buyers=20)          # dev-buy-too-high
    curve = _mk("CURVE", 0.02, 0.5, 5)                # too-fresh → curve
    launches = {l.mint: l for l in (grad, veto, curve)}
    rows = {r["symbol"]: r for r in pipeline_rows(launches, lcfg, limit=99)}
    assert rows["GRAD"]["stage"] == "graduated"
    assert rows["GRAD"]["veto"] is None
    assert rows["VETO"]["stage"] == "vetoed"
    assert rows["VETO"]["veto"] == "dev-buy-too-high"
    assert rows["CURVE"]["stage"] == "curve"
