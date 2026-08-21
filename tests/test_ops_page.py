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
                "overall_spent_sol": 1.0, "day_spent_sol": 0.5}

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
    {"mint": "DERmint", "symbol": "DERIV", "age_s": 5 * 86400,
     "cur_mcap": 30000, "peak_mcap": 40000, "day_pct": 200.0,
     "day_approx": True, "mult": None, "approx": True, "last_known": False,
     "stage": "vetoed", "veto": "bundle-shaped-sizes", "qualified": False,
     "verdict": None, "score": None, "dev_sold": False, "action": None},
    {"mint": "OLDmint", "symbol": "OLDBIG", "age_s": 180 * 86400,
     "cur_mcap": 8_000_000, "peak_mcap": 9_000_000, "day_pct": 120.0,
     "day_approx": False, "mult": None, "approx": True, "last_known": False,
     "stage": None, "veto": None, "qualified": False, "verdict": "🟢",
     "score": 70, "dev_sold": False, "action": "holding +5%"},
    {"mint": "RUNEmint", "symbol": "RUNE", "age_s": 2 * 3600,
     "cur_mcap": 95000, "peak_mcap": 126000, "day_pct": 60.0,
     "day_approx": False, "mult": 15.8, "approx": False, "last_known": False,
     "stage": "qualified", "veto": None, "qualified": True, "verdict": "🟢",
     "score": 88, "dev_sold": False, "action": "BOUGHT re-look"},
    {"mint": "ZOMBmint", "symbol": "ZOMBIE", "age_s": 10 * 3600,
     "cur_mcap": 4000, "peak_mcap": 25000, "day_pct": -60.0,
     "day_approx": False, "mult": None, "approx": True, "last_known": True,
     "stage": "graduated", "veto": None, "qualified": False, "verdict": "🔴",
     "score": 20, "dev_sold": False, "action": None},
]
_FEED = ["01:35:00 🔥 confluence: 6 tokens", "01:35:10 🛰 heartbeat noise",
         "01:35:30 🌧 regime gate: fresh-green parked"]


def _render(page="ledger", width=150, trades=_TRADES, growth=_GROWTH,
            feed=_FEED, height=42, mode="PAPER"):
    console = Console(record=True, width=width, height=height)
    console.print(ui.build(
        console, mode=mode, daemon=None, ws_live=True, pushes=0, sol=150,
        scan_n=5, scan_s=9.0, scan_age=None, tokens=[], trader=_Trader(),
        prices={}, feed=feed, n_wallets=70, breaker=None, attach_mode=False,
        page=page, token_registry={}, roster={}, slow_roster={},
        trade_rows=trades, launch_pipeline=growth,
        ledger_closes=[r for r in (trades or [])
                       if r.get("kind") == "close"]))
    return console.export_text()


def _board(growth=_GROWTH, width=150, rows=12):
    """Render the GROWTH BOARD table DIRECTLY (2026-08-08: the growth board
    left the terminal as a nav page — ui.launch_pipeline_panel is still the
    renderer, and the browser flow map + direct callers use it)."""
    console = Console(record=True, width=width, height=42)
    wide = width >= ui.WIDE_AT
    console.print(ui.launch_pipeline_panel(growth, rows,
                                           max(60, width - 4), wide=wide))
    return console.export_text()


# ---- panels

def test_growth_rows_drops_corrupt_scale():
    now = 1_000_000.0
    tracked = {
        # mc/liq = 20,800 → corrupt-scale, dropped
        "TST": {"symbol": "TST", "last_mcap": 10_400_000, "liq": 500,
                "last_t": now - 60, "chg24": 413209.0, "age_min": 9,
                "age_real": True},
        # day_pct over the sane cap → dropped
        "FAN": {"symbol": "FANTASY", "last_mcap": 100000, "liq": 50000,
                "last_t": now - 60, "chg24": 99999.0, "age_min": 100,
                "age_real": True},
        # clean live coin → kept
        "OK": {"symbol": "OK", "last_mcap": 400000, "liq": 30000,
               "last_t": now - 60, "chg24": 120.0, "age_min": 300,
               "age_real": True},
    }
    syms = [r["symbol"] for r in growth_rows(tracked, now)]
    assert syms == ["OK"]                       # both fantasy rows dropped


def test_growth_rows_live_ranks_above_stale():
    now = 1_000_000.0
    tracked = {
        "LIVE": {"symbol": "LIVE", "last_mcap": 400000, "liq": 30000,
                 "last_t": now - 60, "chg24": 120.0, "age_min": 300,
                 "age_real": True},
        # stale (seen 3h ago) with a much bigger frozen day move
        "DEAD": {"symbol": "DEAD", "last_mcap": 90000, "liq": 20000,
                 "last_t": now - 3 * 3600, "chg24": 1565.0, "age_min": 600,
                 "age_real": True},
    }
    rows = growth_rows(tracked, now)
    assert [r["symbol"] for r in rows] == ["LIVE", "DEAD"]  # live first
    assert rows[0]["stale"] is False
    assert rows[1]["stale"] is True             # despite +1565%, sinks below


def test_growth_rows_real_age_vs_session_fallback():
    now = 1_000_000.0
    tracked = {
        "R": {"symbol": "R", "last_mcap": 5000, "liq": 2000, "last_t": now - 60,
              "chg24": 50.0, "age_min": 300, "age_real": True},     # real age
        "S": {"symbol": "S", "last_mcap": 5000, "liq": 2000, "last_t": now - 60,
              "chg24": 50.0, "age_min": 1, "age_real": False},      # session
    }
    by = {r["symbol"]: r for r in growth_rows(tracked, now)}
    assert by["R"]["age_approx"] is False       # real coin age, no ~
    assert by["S"]["age_approx"] is True        # session first-seen → ~


def test_growth_board_money_never_truncates():
    from memehound import ui
    from rich.console import Console
    row = {"mint": "x", "symbol": "WIN", "age_s": 3600, "age_approx": False,
           "cur_mcap": 400000, "peak_mcap": 500000, "day_pct": 120.0,
           "day_approx": False, "mult": None, "approx": True, "stale": False,
           "last_known": False, "stage": "qualified", "veto": None,
           "qualified": True, "verdict": "🟢", "score": 88, "dev_sold": False,
           "action": "blow-off-bank $+8.30"}
    for w in (120, 150, 210):
        con = Console(record=True, width=w)
        con.print(ui.launch_pipeline_panel([row], 5, min(w - 6, 140),
                                           wide=True))
        out = con.export_text()
        assert "+$8.30" in out, f"money truncated at width {w}"


def test_growth_board_fills_height_no_empty_band():
    # a bigger row budget shows more of a big dump, not a fixed 12
    big = [{"mint": "m%d" % i, "symbol": "COIN%d" % i, "age_s": i * 3600,
            "cur_mcap": 50000 + i * 1000, "peak_mcap": 90000,
            "day_pct": 900.0 - i, "day_approx": False, "mult": None,
            "approx": True, "last_known": (i % 6 == 0), "stage": None,
            "veto": None, "qualified": False, "verdict": "🟢", "score": 80,
            "dev_sold": False, "action": None} for i in range(40)]
    tall = _board(growth=big, width=150, rows=30)
    short = _board(growth=big, width=150, rows=8)
    tall_rows = sum(1 for ln in tall.splitlines() if "COIN" in ln)
    short_rows = sum(1 for ln in short.splitlines() if "COIN" in ln)
    assert tall_rows > 20, f"only rendered {tall_rows} rows"
    assert tall_rows > short_rows           # bigger budget → more rows shown


def test_growth_board_last_known_keeps_arrow():
    # dim (stale) rows must keep the ▲/▼ glyph so the column stays aligned
    from memehound import ui
    row = {"mint": "x", "symbol": "STALE", "age_s": 3600, "cur_mcap": 9000,
           "peak_mcap": 9000, "day_pct": 1565.0, "day_approx": False,
           "mult": None, "approx": True, "last_known": True, "stage": None,
           "veto": None, "qualified": False, "verdict": None, "score": 0,
           "dev_sold": False, "action": None}
    from rich.console import Console
    con = Console(record=True, width=120)
    con.print(ui.launch_pipeline_panel([row], 5, 110, wide=True))
    out = con.export_text()
    assert "▲ 1565%" in out                 # arrow present even when dim


def test_growth_board_renders_directly_not_as_a_page():
    # 2026-08-08: the growth board is no longer a terminal nav page. It
    # renders on demand via launch_pipeline_panel (columns + rows), and the
    # book page it was merged near does NOT carry it.
    board = _board()
    for col in ("token", "age", "mcap", "today", "stage", "ours"):
        assert col in board, col
    assert "RUNE" in board
    # no terminal page titles it "GROWTH BOARD" any more
    book = _render(page="book")
    assert "GROWTH BOARD" not in book
    assert "BOOK 0 positions · 0 bags" in book
    assert "no holdings" in book


def test_trades_page_shows_all_buys_sells():
    out = _render(page="ledger")
    assert "WINNING COINS" in out and "LOSING COINS" in out
    assert "GROWTH BOARD" not in out           # growth board is page 2, not here
    assert "RUNE" in out
    # RUNE's two partial closes (+0.61 tp, -1.20 stop) are ONE trade now:
    # net -$0.59 on the losing side, with the exit chain, never both sides.
    assert "$-0.59" in out
    assert "$+0.61" not in out
    assert "tp¼+stop" in out                   # exit chain column


def test_trades_page_summary_counts_today_only():
    from memehound import ui
    import time
    now = time.time()
    rows = [
        {"kind": "close", "t": now - 60, "symbol": "A", "pnl_usd": 2.0,
         "fraction": 1.0, "price": 1e-4, "reason": "tp"},
        {"kind": "close", "t": now - 120, "symbol": "B", "pnl_usd": -1.0,
         "fraction": 1.0, "price": 1e-4, "reason": "sl"},
        {"kind": "close", "t": now - 40 * 3600, "symbol": "OLD",
         "pnl_usd": 99.0, "fraction": 1.0, "price": 1e-4, "reason": "tp"},
    ]
    s = ui.trade_ledger_summary(rows)
    assert "$+1.00" in s                        # 2.0 - 1.0, OLD excluded
    assert "2 closed" in s
    assert "50% wr" in s


def test_ops_panels_match_page1_box_and_columns():
    board = _board()
    page1 = _render(page="trade")
    ledger = _render(page="ledger")
    # page 1 uses rounded-box panels — the history page uses the same corners
    assert "╭" in page1 and "╭" in ledger
    # growth board reads as aligned columns (page-1 SIMPLE_HEAD table)
    for col in ("token", "age", "mcap", "today", "stage", "ours"):
        assert col in board
    # history (trades) page is columnar too
    for col in ("token", "made", "how it ended"):
        assert col in ledger
    # rows render inside a SIMPLE_HEAD table (header underline rule present)
    assert "────" in board and "────" in ledger


def test_growth_board_ranks_any_age_by_today_move():
    out = _board()
    # a 180-day-old coin up 120% today outranks a young coin up 60% — any age
    # competes by today's move; DERIV (+200%) tops the board
    assert out.index("DERIV") < out.index("OLDBIG")
    assert "OLDBIG" in out and "180" in out    # 6-month-old coin is on the board
    assert "8.0M" in out                       # its mcap now
    assert "120%" in out and "200%" in out     # today's moves


def test_growth_board_marks_derived_and_stale():
    out = _board()
    assert "~" in out                          # DERIV today% derived (day_approx)
    assert "15.8x" in out                      # RUNE birth known → ×birth column
    assert "°" in out                          # ZOMBIE stale → ° mcap marker
    assert "last-known" not in out             # staleness is NOT in stage column


def test_growth_board_carries_stage_and_our_action():
    out = _board()
    assert "qualified" in out                  # RUNE stage shows real stage
    assert "bundle-sha" in out                 # DERIV veto (stage col, cropped)
    assert "graduated" in out                  # ZOMBIE stage shows even when stale
    assert "relook" in out                     # our action, shortened
    assert "holding +5%" in out


def test_s_is_home_d_is_growth_e_is_wallets():
    from memehound import app as A
    from memehound import ui
    # owner ruling 2026-08-09: s = Home, d = growth, e = wallets, from every
    # page. The other letter jumps (p/i/g/f) are gone.
    for page in ("trade", "ledger", "book", "diag", "pulse",
                 "growth", "wallets"):
        assert A._top_page_after_key(page, "s") == ("trade", False), page
        assert A._top_page_after_key(page, "d") == ("growth", False), page
        assert A._top_page_after_key(page, "e") == ("wallets", False), page
    for page in ("trade", "ledger", "book"):
        for letter in ("p", "i", "g", "f", "t"):
            assert A._top_page_after_key(page, letter) == (page, False), \
                (page, letter)
    # number keys still reach every numbered page from anywhere
    assert A._top_page_after_key("book", "2") == ("ledger", False)
    assert A._top_page_after_key("pulse", "1") == ("trade", False)
    # on the radar the WATCH daemon still arms the manual sell on `s` — the
    # watch loop consults this handler before the page map, so `s` there arms
    # the live sell rather than going Home (live sell affordance preserved)
    assert A._watch_trade_action_after_key("trade", False, "s") == (
        None, True, True)
    # `s` off the radar is not a trade action — the loop lets it go Home
    assert A._watch_trade_action_after_key("book", False, "s") == (
        None, False, False)
    # `s` as a --page alias resolves Home to the radar now
    assert ui.page_key("s") == "trade"
    assert ui.page_label("ledger") == "page 2/5 history"


def test_ops_page_narrow_renders():
    board = _board(width=100)
    assert "token" in board and "RUNE" in board
    assert _render(page="ledger", width=100).count("WINNING COINS") >= 1


def test_ops_page_empty_states():
    board = _board(growth=[])
    assert "no gainers" in board
    led = _render(page="ledger", trades=[])
    assert "no closed trades yet" in led


def test_page1_trade_untouched():
    out = _render(page="trade")
    assert "RADAR" in out
    assert "POSITIONS" in out                   # positions still on page 1


def test_page_labels_read_the_new_names():
    # owner ruling 2026-08-09: ops/intel became the letter-only GROWTH page
    # (key d); positions/bags are the book; ledger is "history"
    assert ui.page_label("intel") == "growth · d"
    assert ui.page_label("ops") == "growth · d"
    assert ui.page_label("book") == "page 3/5 book"
    assert ui.page_label("ledger") == "page 2/5 history"


# ---- pure growth_rows builder

# ---- any-age day-gainer builder (replaces the born-<=24h tests)

def test_growth_rows_ranks_any_age_by_today_move():
    now = 1_000_000.0
    tracked = {
        "OLD": {"symbol": "OLD", "birth_mcap": 5e6, "birth_t": now - 180 * 86400,
                "peak_mcap": 8e6, "last_mcap": 8e6, "last_t": now - 30,
                "approx": True, "chg24": 120.0, "age_min": 180 * 1440},
        "NEW": {"symbol": "NEW", "birth_mcap": 6000, "birth_t": now - 3600,
                "peak_mcap": 9000, "last_mcap": 9000, "last_t": now - 20,
                "approx": False, "chg24": 40.0, "age_min": 60},
    }
    rows = growth_rows(tracked, now, limit=12)
    # a 6-month-old coin up 120% today outranks a newborn up 40%
    assert [r["symbol"] for r in rows] == ["OLD", "NEW"]
    assert rows[0]["day_pct"] == 120.0
    assert rows[0]["age_s"] > 100 * 86400          # old coin, still on the board


def test_growth_rows_birth_known_shows_multiple_else_none():
    now = 1_000_000.0
    tracked = {
        "K": {"symbol": "K", "birth_mcap": 6000, "birth_t": now - 3600,
              "peak_mcap": 9000, "last_mcap": 9000, "last_t": now - 20,
              "approx": False, "chg24": 50.0, "age_min": 60},
        "U": {"symbol": "U", "birth_mcap": 5e6, "birth_t": now - 86400,
              "peak_mcap": 8e6, "last_mcap": 8e6, "last_t": now - 20,
              "approx": True, "chg24": 30.0, "age_min": 1440},
    }
    by = {r["symbol"]: r for r in growth_rows(tracked, now)}
    assert by["K"]["mult"] == 1.5                  # birth caught → multiple
    assert by["U"]["mult"] is None                 # birth unknown → —


def test_growth_rows_derives_day_pct_and_flags_approx():
    now = 1_000_000.0
    tracked = {"D": {"symbol": "D", "birth_mcap": 0, "birth_t": now - 5 * 86400,
                     "peak_mcap": 30000, "last_mcap": 30000, "last_t": now - 40,
                     "approx": True, "chg24": None, "day_base_mcap": 10000,
                     "day_base_t": now - 20 * 3600, "age_min": 5 * 1440}}
    r = growth_rows(tracked, now)[0]
    assert r["day_approx"] is True                 # ~ derived, not from source
    assert abs(r["day_pct"] - 200.0) < 1           # 30k/10k - 1 = 200%


def test_growth_rows_excludes_not_seen_today():
    now = 1_000_000.0
    tracked = {"S": {"symbol": "S", "birth_mcap": 1000, "birth_t": now - 2 * 86400,
                     "peak_mcap": 2000, "last_mcap": 1500, "last_t": now - 30 * 3600,
                     "approx": False, "chg24": 200.0, "age_min": 2880}}
    assert growth_rows(tracked, now) == []          # last seen >24h ago → off board


def test_growth_tracker_persists_across_restart(tmp_path):
    from memehound.app import App, GROWTH_TRACK_FILE

    class _Cfg:
        data_dir = str(tmp_path)

    a = App.__new__(App)                 # skip heavy __init__
    a.cfg = _Cfg()
    a._growth = {"Mint": {"symbol": "M", "birth_mcap": 6000, "birth_t": 1.0,
                          "peak_mcap": 90000, "last_mcap": 90000, "last_t": 2.0,
                          "chg24": 50.0, "approx": False}}
    a._save_growth()
    assert (tmp_path / GROWTH_TRACK_FILE).exists()

    b = App.__new__(App)                 # a fresh "restart" reloads the highs
    b.cfg = _Cfg()
    b._load_growth()
    assert b._growth == a._growth        # not reset to 1.0x


def test_growth_tracker_prunes_stale(tmp_path):
    import time as _t
    from memehound.app import App

    class _Cfg:
        data_dir = str(tmp_path)

    a = App.__new__(App)
    a.cfg = _Cfg()
    a.ranked = []
    a.launchlane = None
    now = _t.time()
    a._growth = {
        "fresh": {"symbol": "F", "last_mcap": 100, "last_t": now - 60,
                  "birth_t": now - 3600, "day_base_t": now - 3600},
        "stale": {"symbol": "S", "last_mcap": 100, "last_t": now - 60 * 3600,
                  "birth_t": now - 60 * 3600, "day_base_t": now - 60 * 3600},
    }
    a._update_growth()                   # no ranked → just prunes + saves
    assert "fresh" in a._growth
    assert "stale" not in a._growth      # last seen >48h ago


def test_growth_rows_last_known_and_empty():
    now = 1_000_000.0
    tracked = {"S": {"symbol": "S", "birth_mcap": 1000, "birth_t": now - 600,
                     "peak_mcap": 5000, "last_mcap": 3000, "last_t": now - 9000,
                     "approx": False, "chg24": 10.0, "age_min": 10}}
    assert growth_rows(tracked, now)[0]["last_known"] is True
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


# ---- MONEY strip: the operator's one-line answer on every page

def test_money_strip_renders_on_trade_and_ledger_pages():
    for page in ("trade", "ledger"):
        out = _render(page=page)
        line = next(l for l in out.splitlines() if "MONEY" in l)
        assert "in play" in line
        assert "made today +$2.00" in line       # fake trader: day 2.0
        assert "spent today" not in line         # turnover confused the operator
        assert "made all time" not in line       # header already shows total
        assert "practice" not in line            # paper mode stays silent
        assert "REAL MONEY" not in line          # PAPER render
    # the warning appears only when the executor is live
    line = next(l for l in _render(page="trade", mode="LIVE").splitlines()
                if "MONEY" in l)
    assert "REAL MONEY" in line
