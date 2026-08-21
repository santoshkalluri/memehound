"""Page 2 — the full-length POSITIONS page (2026-08-05).

Every open position gets one full row (the page-1 corner panel stays as
it was). OPEN POSITIONS ONLY: the BAGS summary section this page used to
carry was removed on the owner's ruling — bags are page 7 and nowhere
else. The page carries the
coin search (`/`) and the operator money order (`buy <mint> [sol]`,
`buy!` for the soft gates) through the existing viewer→daemon command
file; the daemon answers on ui_replies.jsonl.
"""
import asyncio
import json
import time
from types import SimpleNamespace

from rich.console import Console

from memehound import ui
from memehound.models import Position, Token


class _Shadow:
    def recent_hit_rate(self):
        return None


class _Trader:
    conv_scores = {}
    closed = []
    shadow = _Shadow()

    def __init__(self, positions=None, micro_bags=None):
        self.positions = positions or {}
        self.micro_bags = micro_bags or {}

    def pnl_summary(self, _prices):
        return {"realized_usd": 0.0, "unrealized_usd": 0.0,
                "open_banked_usd": 0.0, "open_total_usd": 0.0,
                "total_pnl_usd": 0.0, "day_realized_usd": 0.0,
                "open": len(self.positions), "closed": 0, "shadow": {}}


def _pos(mint="M1", symbol="COIN", entry=0.001, qty=1000.0, **kw):
    return Position(mint=mint, symbol=symbol, entry_price=entry, qty=qty,
                    sol_in=kw.pop("sol_in", 0.1),
                    usd_in=kw.pop("usd_in", entry * qty),
                    opened=kw.pop("opened", time.time() - 600),
                    reason=kw.pop("reason", "copy:7cVy"), **kw)


def _render(trader, prices, width=170, height=34, page="book",
            search=None, trades_scroll=0, book_selected_mint=None,
            book_scroll=None):
    if search is None:
        search = {"active": False, "text": "", "status": "", "card": None,
                  "pending": ""}
    console = Console(record=True, width=width, height=height)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0, sol=150,
        scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[], trader=trader,
        prices=prices, feed=[], n_wallets=1, roster={}, breaker="",
        attach_mode=True, page=page, search=search,
        trades_scroll=trades_scroll,
        book_selected_mint=book_selected_mint, book_scroll=book_scroll))
    return console.export_text()


# ------------------------------------------------------- keys and labels

def test_positions_folds_into_the_book_page():
    """2026-08-08 (eight become five): positions + bags merged into the
    BOOK page (key 3). Every legacy positions alias still resolves there,
    so muscle memory keeps working."""
    assert ui.page_key("3") == "book"
    assert ui.page_key("book") == "book"
    assert ui.page_key("positions") == "book"
    assert ui.page_key("pos") == "book"
    assert ui.page_key("p") == "book"
    assert ui.page_label("3") == "page 3/5 book"
    # bags fold into the same page
    assert ui.page_key("bags") == "book"
    assert ui.page_key("7") == "book"
    # the other pages, by their new names
    assert ui.page_label("1") == "page 1/5 radar"
    assert ui.page_label("2") == "page 2/5 history"
    assert ui.page_label("4") == "page 4/5 health"
    assert ui.page_label("5") == "page 5/5 services"
    # flow became the letter-only WALLETS page (owner ruling 2026-08-09) —
    # its aliases resolve there now
    assert ui.page_key("flow") == "wallets"
    assert ui.page_key("feed") == "wallets"
    assert ui.page_key("wallets") == "wallets"


def test_book_page_no_longer_rides_the_ledger_offset():
    # the book scrolls by selection (j/k move the cursor, the viewport
    # follows) — the ledger's shared offset ignores the book page
    from memehound.app import _top_flow_scrolls_after_key
    for key in ("\x1b[5~", "\x1b[6~", "\x1b[A", "\x1b[B"):
        scrolls, handled = _top_flow_scrolls_after_key(
            "book", (0, 0, 0, 0), key, 170, 40)
        assert not handled and scrolls == (0, 0, 0, 0)
    # page 2 (history/ledger) keeps its shared offset — j / PgDn advance it
    scrolls, handled = _top_flow_scrolls_after_key(
        "ledger", (0, 0, 0, 0), "\x1b[6~", 170, 40)
    assert handled and scrolls[1] > 0


def test_book_cursor_moves_and_clamps_at_both_edges():
    from memehound.app import _book_cursor_after_key
    # j/k move one row; the cursor clamps, never wraps. Every arrow is page
    # navigation and therefore falls through this handler.
    UP, DOWN = "\x1b[A", "\x1b[B"
    assert _book_cursor_after_key(1, "j", 5) == 2
    assert _book_cursor_after_key(1, "k", 5) == 0
    assert _book_cursor_after_key(0, "k", 5) == 0     # top edge
    assert _book_cursor_after_key(4, "j", 5) == 4     # bottom edge
    # PgUp/PgDn step; the wheel moves the selection too
    assert _book_cursor_after_key(0, "\x1b[6~", 30) == 10
    assert _book_cursor_after_key(10, "\x1b[5~", 30) == 0
    assert _book_cursor_after_key(3, "\x1b[<64;5;5M", 30) == 2   # wheel up
    assert _book_cursor_after_key(3, "\x1b[<65;5;5M", 30) == 4   # wheel down
    # arrows are NOT selection keys → None (fall through to page keys)
    for key in (UP, DOWN, "\x1b[C", "\x1b[D", "5"):
        assert _book_cursor_after_key(3, key, 30) is None
    # empty book pins to 0
    assert _book_cursor_after_key(7, "j", 0) == 0


def test_book_viewport_follows_the_selection():
    # the render-side follow: position_window keeps the selected row in
    # the visible slice, shifting only when it walks past an edge
    t, prices = _book(n_extra=20)
    rows = ui.ordered_positions_by_open_pnl(t.positions, prices)
    # selection below the window pulls the window down
    sel = rows[9].mint
    visible, scroll, total = ui.position_window(rows, sel, 5, 0)
    assert total == 23 and scroll == 5
    assert any(p.mint == sel for p in visible)
    # selection above the window pulls it back up
    visible, scroll, _ = ui.position_window(rows, sel, 5, 12)
    assert scroll == 9 and any(p.mint == sel for p in visible)
    # selection inside the window leaves the scroll alone
    visible, scroll, _ = ui.position_window(rows, rows[6].mint, 5, 4)
    assert scroll == 4


# ------------------------------------------------------------- the order

def test_book_orders_by_open_dollars_not_percent():
    a = _pos("A", "SMALL", entry=0.001, qty=100)      # +900% but tiny $
    b = _pos("B", "BIG", entry=0.01, qty=10000)       # +10% but big $
    prices = {"A": 0.01, "B": 0.011}
    rows = ui.ordered_positions_by_open_pnl({"A": a, "B": b}, prices)
    assert [p.mint for p in rows] == ["B", "A"]


# ---------------------------------------------------------------- guards

def test_guard_ladder_words():
    e = None
    assert ui.position_guard_text(_pos(), e).plain == "stop -35%"
    # revival lane (A/B graduated 2026-08-12): the stop follows the
    # REASON now, not the retired arm stamp
    assert ui.position_guard_text(_pos(reason="re-look:stack"), e).plain \
        == "stop -40%"
    assert ui.position_guard_text(_pos(reason="second-look"), e).plain \
        == "stop -40%"
    assert ui.position_guard_text(_pos(relook_arm="b"), e).plain \
        == "stop -35%"
    assert ui.position_guard_text(_pos(be_armed=True), e).plain \
        == "floor entry"
    assert ui.position_guard_text(_pos(took_profit=True), e).plain \
        == "trail 30%"
    assert ui.position_guard_text(
        _pos(reason="slow-copy:w", took_profit=True), e).plain \
        == "trail 45%"
    assert ui.position_guard_text(
        _pos(took_profit=True, blowoff_fired=True), e).plain \
        == "trail 25%"
    assert ui.position_guard_text(
        _pos(contract="whale", took_profit=True, took_early=True,
             peak_price=0.0015), e).plain == "trail 55%"
    # the whale ratchet: 2x printed → the floor is the entry, and it
    # outranks a trail line that sits below it
    assert ui.position_guard_text(
        _pos(contract="whale", peak_price=0.002), e).plain == "floor entry"
    assert ui.position_guard_text(
        _pos(contract="whale", took_profit=True, took_early=True,
             peak_price=0.002), e).plain == "floor entry"
    assert ui.position_guard_text(_pos(hold=True), e).plain == "rug only"
    assert ui.position_guard_text(
        _pos(risk_flags=["gmgn-rug-ratio"]), e).plain == "rug watch"


def test_guard_reads_config_knobs_when_handed():
    class E:
        trail_pct = 20
        stop_loss_pct = -50
    assert ui.position_guard_text(_pos(), E()).plain == "stop -50%"
    assert ui.position_guard_text(_pos(took_profit=True), E()).plain \
        == "trail 20%"


def test_contract_and_flag_cells():
    assert ui.position_contract_text(_pos()).plain == "·"
    assert ui.position_contract_text(
        _pos(contract="whale", whale_arm="w")).plain == "whale W"
    assert ui.position_contract_text(
        _pos(whale_arm="c")).plain == "normal C"
    assert ui.position_flags_text(_pos(reason="manual")).plain == "manual"
    assert ui.position_flags_text(
        _pos(reason="manual-ui")).plain == "manual"
    assert ui.position_flags_text(
        _pos(reason="convergence")).plain == "golden"
    assert ui.position_flags_text(_pos(hold=True)).plain == "held"
    assert ui.position_flags_text(_pos()).plain == ""


# ------------------------------------------------------------ the render

def _book(n_extra=0):
    now = time.time()
    positions = {
        "M1": _pos("M1", "DOGWIF", entry=0.0001, qty=50000,
                   reason="convergence", contract="whale", whale_arm="w",
                   took_profit=True, took_early=True, peak_price=0.00025,
                   opened=now - 3600),
        "M2": _pos("M2", "CATE", entry=0.001, qty=3000, hold=True,
                   opened=now - 7200),
        "M3": _pos("M3", "PONKE", entry=0.01, qty=100, reason="manual",
                   be_armed=True, opened=now - 600),
    }
    for i in range(n_extra):
        positions[f"X{i}"] = _pos(f"X{i}", f"COIN{i}", entry=0.001,
                                  qty=100)
    bags = {"M9": {"symbol": "YOTS", "qty": 1000, "keep_px": 0.0001,
                   "peak": 0.0002, "last_px": 0.00015,
                   "last_px_t": now, "t": now - 3600,
                   "from": "take-profit-half", "kind": "third-strike"}}
    prices = {"M1": 0.0002, "M2": 0.0008, "M3": 0.013}
    return _Trader(positions, bags), prices


def test_positions_page_full_rows_and_money_strip():
    t, prices = _book()
    out = _render(t, prices, width=170)
    assert "page 3/5 book" in out
    assert "MONEY" in out                        # money strip identical
    assert "profit$ high to low" in out
    # the one-line summary sits at the top so nothing hides below the fold
    assert "3 open" in out and "on the table" in out
    # Positions retain their visible sell control inside the common table.
    assert "25/50/100" in out
    for sym in ("DOGWIF", "CATE", "PONKE"):
        assert sym in out
    # The mixed table has one set of economically comparable columns.
    for header in ("token", "kind", "source", "age", "basis", "now",
                   "profit", "profit$", "value$", "next"):
        assert header in out, header
    assert "trail 55%" in out and "floor entry" in out and "rug only" in out
    assert "convergence" in out and "manual" in out
    # banned-on-screen words stay off this page as well
    for banned in ("honest", "era", "inflated", "fake"):
        assert banned not in out.lower(), banned


def test_disabled_trader_persistence_is_loud_in_every_page_header():
    trader, prices = _book()
    trader.persist = False
    trader.state_load = SimpleNamespace(
        status=SimpleNamespace(value="CORRUPT"))

    for page in ("trade", "ledger", "book", "diag", "pulse", "growth",
                 "wallets"):
        out = _render(trader, prices, width=170, page=page)
        assert "STATE CORRUPT: PERSISTENCE OFF" in out, page


def test_read_only_dashboard_does_not_report_valid_daemon_persistence_off():
    """A passive viewer is read-only by design; that is not a daemon fault."""
    trader, prices = _book()
    trader.persist = False
    trader.state_load = SimpleNamespace(status=SimpleNamespace(value="VALID"))

    out = _render(trader, prices, width=170)

    assert "STATE VALID: PERSISTENCE OFF" not in out


def test_combined_book_rows_rank_positions_and_bags_by_dollar_profit():
    """One economic ordering, regardless of which storage bucket holds it."""
    now = time.time()
    positions = {
        "PWIN": _pos("PWIN", "POSWIN", entry=1.0, qty=100.0,
                     usd_in=100.0),
        "PLOSE": _pos("PLOSE", "POSLOSE", entry=1.0, qty=100.0,
                      usd_in=100.0),
    }
    bags = {
        "BWIN": {"symbol": "BAGWIN", "qty": 100.0, "keep_px": 1.0,
                 "peak": 3.0, "last_px": 3.0, "last_px_t": now,
                 "t": now - 60, "from": "take-profit-half"},
        "BLOSE": {"symbol": "BAGLOSE", "qty": 100.0, "keep_px": 1.0,
                  "peak": 1.0, "last_px": 0.9, "last_px_t": now,
                  "t": now - 60, "from": "leader-exit"},
    }
    trader = _Trader(positions, bags)
    rows = ui.book_holding_rows(
        trader, {"PWIN": 1.5, "PLOSE": 0.5})

    assert [row["symbol"] for row in rows] == [
        "BAGWIN", "POSWIN", "BAGLOSE", "POSLOSE"]
    assert [round(row["profit_usd"], 2) for row in rows] == [
        200.0, 50.0, -10.0, -50.0]
    assert [row["kind"] for row in rows] == [
        "bag", "position", "bag", "position"]


def test_combined_book_surfaces_pending_position_and_bag_exits():
    now = time.time()
    pos = _pos("POS", "POSITION")
    pos.evidence["paper_exit_pending"] = {
        "reason": "stop-loss", "attempts": 3, "detail": "server_error"}
    bag = {"symbol": "BAG", "qty": 100.0, "keep_px": 1.0,
           "peak": 1.0, "last_px": 0.8, "last_px_t": now,
           "t": now - 60, "from": "take-profit-half",
           "paper_exit_pending": {
               "reason": "micro-bag-trail", "attempts": 2,
               "detail": "rate_limit"}}

    rows = ui.book_holding_rows(_Trader({"POS": pos}, {"BAG": bag}),
                                {"POS": 0.0008})
    by_symbol = {row["symbol"]: row for row in rows}

    assert "EXIT PENDING" in by_symbol["POSITION"]["next"]
    assert "stop-loss" in by_symbol["POSITION"]["next"]
    assert "attempt 3" in by_symbol["POSITION"]["next"]
    assert "EXIT PENDING" in by_symbol["BAG"]["next"]
    assert "micro-bag-trail" in by_symbol["BAG"]["next"]


def test_page_three_is_one_mixed_table_with_a_permanent_command_field():
    t, prices = _book()
    out = _render(
        t, prices, width=170,
        search={"active": False, "text": "", "status": "", "card": None})

    assert "kind" in out and "profit$" in out
    assert "OPEN POSITIONS" not in out
    assert " BAGS" not in out
    assert "DOGWIF" in out and "YOTS" in out
    assert "type coin, mint, buy, sell or hold" in out
    for control in ("[BUY]", "[25]", "[50]", "[100]", "[ALL]", "[HOLD]"):
        assert control in out

    # DOGWIF is +$5; YOTS is +$0.05 since being kept. The common table must
    # order them by money, not by storage type or percentage.
    assert out.index("DOGWIF") < out.index("YOTS")


# ------------------------------ book page = open positions + bags (merge)
# Owner ruling 2026-08-08 (eight become five): the book page carries the
# open positions in full rows AND the read-only bags as a section beneath
# them. The old positions/bags split is gone — this is where bags live now.


def test_book_page_shows_positions_and_bags_in_one_table_at_every_width():
    t, prices = _book()          # the fixture keeps one bag (YOTS)
    for width in (208, 170, 120, 100):
        out = _render(t, prices, width=width)
        assert "position" in out and "DOGWIF" in out, width
        assert "bag" in out and "YOTS" in out, width
        assert "OPEN POSITIONS" not in out and " BAGS" not in out, width


def test_book_page_bag_rows_appear_only_when_bags_exist():
    empty = _render(_Trader(), {}, width=208)
    assert "no open" in empty and "no holdings" in empty
    t, prices = _book()
    searching = _render(t, prices, width=208,
                        search={"active": True, "text": "wif", "status": ""})
    assert "bag" in searching and "YOTS" in searching


def test_the_book_page_owns_every_bag():
    t, prices = _book()
    # the "bags" alias folds into the book page — same content
    out = _render(t, prices, width=208, page="bags")
    assert "profit$ high to low" in out and "YOTS" in out


def test_positions_page_drop_ladder_narrow_widths():
    t, prices = _book()
    wide = _render(t, prices, width=208)
    assert "age" in wide and "basis" in wide and "now" in wide
    mid = _render(t, prices, width=120)
    assert "profit$" in mid and "value$" in mid and "next" in mid
    # Core words and complete sell affordances survive the tight widths.
    for w in (150, 120, 100):
        out = _render(t, prices, width=w)
        assert "floor entry" in out
        assert "floor entr " not in out
        assert "profit$" in out and "value$" in out
        assert "25/50/100" in out
        # money columns never crop
        assert "+" in out and "▲" in out
    narrow = _render(t, prices, width=100)
    narrow_cols = [name for name, _, _ in ui.book_holding_cols(100)]
    assert "basis" not in narrow_cols and "now" not in narrow_cols


def test_positions_page_scrolls_and_reports_the_window():
    t, prices = _book(n_extra=20)
    out = _render(t, prices, width=170, height=18, trades_scroll=3)
    assert "showing 4-" in out and "row 4" in out


def test_positions_page_empty_book_says_so():
    out = _render(_Trader(), {}, width=170)
    assert "no open" in out


def test_positions_page_search_line_and_card():
    t, prices = _book()
    out = _render(t, prices, width=170,
                  search={"active": True, "text": "buy Abc", "status": ""})
    # The explicitly activated search line echoes what is typed.
    assert "❯ buy Abc▌" in out and "esc clears" in out
    card = {"kind": "card", "mint": "M" * 32, "symbol": "WIFARG",
            "held": False, "bag": False, "price": 0.00042, "mcap": 420000,
            "liq": 136000, "opens": 3, "closes": 3, "pnl": -4.2,
            "stamps": {"score": 4,
                       "taint": {"bundled": 2, "snipers": 5},
                       "pros": {"sniper": 2},
                       "whale_flow": {"whales_in": 3, "net": "holding"},
                       "dev": {"exited_early": False}}}
    out = _render(t, prices, width=170,
                  search={"active": False, "card": card,
                          "status": "refused: verdict red — buy! overrides"})
    assert "WIFARG" in out and "not held" in out
    assert "score 4" in out and "bundled 2 sniped 5" in out
    assert "whales 3 holding" in out and "dev stayed" in out
    assert "buys 3 · closes 3" in out and "$-4.20" in out
    assert "refused: verdict red" in out
    # The card and mixed holding rows coexist.
    assert "YOTS" in out and "bag" in out


def test_card_renders_dots_for_unknowns_never_guesses():
    lines = ui.coin_card_panel({"mint": "M" * 32, "symbol": "X"})
    console = Console(record=True, width=120)
    console.print(lines)
    out = console.export_text()
    assert "price ·" in out and "mcap ·" in out and "liq ·" in out
    assert "score ·" in out and "birth ·" in out and "dev ·" in out


# ------------------------------------------- search parsing and matching

def test_parse_search_submit_forms():
    from memehound.app import _parse_search_submit
    assert _parse_search_submit("Abc") == ("card", "Abc")
    kind, p = _parse_search_submit("buy Mint111 0.2")
    assert kind == "buy" and p == {"query": "Mint111", "sol": 0.2,
                                   "force": False}
    kind, p = _parse_search_submit("buy! Mint111")
    assert kind == "buy" and p["force"] and p["sol"] is None
    assert _parse_search_submit("buy")[0] == "error"
    assert _parse_search_submit("buy m x")[0] == "error"
    assert _parse_search_submit("buy m 99")[0] == "error"
    assert _parse_search_submit("two words")[0] == "error"


def test_search_matches_ticker_across_radar_book_and_ledger():
    from memehound.app import _search_matches
    tokens = [Token(mint="A" * 32, symbol="WIF", price_usd=0.1)]
    positions = {"B" * 32: _pos("B" * 32, "WIF")}
    closes = [{"mint": "C" * 32, "symbol": "CATE"}]
    hits = _search_matches("wif", tokens, positions, closes)
    assert {m for m, _ in hits} == {"A" * 32, "B" * 32}   # ambiguous
    assert _search_matches("cate", tokens, positions, closes) \
        == [("C" * 32, "CATE")]
    # a pasted mint always matches itself
    assert _search_matches("D" * 32, tokens, positions, closes) \
        == [("D" * 32, "D" * 6)]


# --------------------------------------------------- the command channel

def test_ui_command_channel_carries_buy_mint_and_card(tmp_path):
    from memehound.app import (_normalize_ui_command, append_ui_command,
                               _read_ui_commands_since, _ui_commands_path)
    mint = "M" * 32
    assert _normalize_ui_command({"kind": "buy_mint", "mint": mint}) \
        == {"kind": "buy_mint", "mint": mint, "force": False}
    assert _normalize_ui_command({"kind": "buy_mint", "mint": mint,
                                  "sol": 0.2, "force": True}) \
        == {"kind": "buy_mint", "mint": mint, "force": True, "sol": 0.2}
    # garbage never reaches the daemon: short mint, bad or oversized sol
    assert _normalize_ui_command({"kind": "buy_mint", "mint": "short"}) \
        is None
    assert _normalize_ui_command({"kind": "buy_mint", "mint": mint,
                                  "sol": "x"}) is None
    assert _normalize_ui_command({"kind": "buy_mint", "mint": mint,
                                  "sol": 99}) is None
    assert _normalize_ui_command({"kind": "card", "mint": mint}) \
        == {"kind": "card", "mint": mint}
    assert _normalize_ui_command({"kind": "card"}) is None
    # file roundtrip — the same path manual sell/hold rides
    data = str(tmp_path)
    assert append_ui_command(data, {"kind": "buy_mint", "mint": mint,
                                    "force": True})
    assert append_ui_command(data, {"kind": "card", "mint": mint})
    _, commands = _read_ui_commands_since(_ui_commands_path(data), 0)
    assert [c["kind"] for c in commands] == ["buy_mint", "card"]


# ------------------------------------------------- the daemon buy verb

class _V2Gate:
    def __init__(self, why=""):
        self.why = why

    def reason(self, _mint):
        return self.why


class _BuyTrader:
    executor = None

    def __init__(self, hard=(), soft=(), ban=0.0, lineage=""):
        self.positions = {}
        self.micro_bags = {}
        self.opened = []
        self._hard = list(hard)
        self._soft = list(soft)
        self._ban = ban
        self.v2gate = _V2Gate(lineage)

    def hard_rug_reasons(self, _tok):
        return list(self._hard)

    def soft_rug_reasons(self, _tok):
        return list(self._soft)

    def rug_ban_left_s(self, _mint):
        return self._ban

    def _slot_full(self, _reason):
        return False

    async def open(self, tok, sol, reason, leader, sol_price):
        self.opened.append((tok.mint, sol, reason, leader, sol_price))
        self.positions[tok.mint] = object()
        return True


class _Audit:
    def __init__(self):
        self.rows = []

    def write(self, *a, **kw):
        self.rows.append((a, kw))


def _buy_app(cfg, trader, tok):
    from memehound.app import App
    app = App.__new__(App)
    app.cfg = cfg
    app.trader = trader
    app.audit = _Audit()
    app.sol = 100.0
    app.log = lambda *_: None
    app._sync_pool_subs = lambda: None

    async def resolve(_mint):
        return tok
    app.resolve_token = resolve
    return app


MINT = "N" * 32


def _clean_tok():
    return Token(mint=MINT, symbol="WIF", price_usd=0.01, safety=90.0,
                 verdict="🟢", mint_renounced=True, freeze_renounced=True)


def _replies(cfg):
    import os
    path = os.path.join(cfg.data_dir, "ui_replies.jsonl")
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def test_manual_buy_mint_opens_with_reason_manual(cfg):
    t = _BuyTrader()
    app = _buy_app(cfg, t, _clean_tok())
    assert asyncio.run(app.manual_buy_mint(MINT))
    mint, sol, reason, leader, sol_price = t.opened[0]
    assert (mint, reason, leader) == (MINT, "manual", "")
    assert sol == cfg.copy.manual_buy_sol
    rows = _replies(cfg)
    assert rows[-1]["ok"] and "bought WIF" in rows[-1]["msg"]


def test_manual_buy_soft_gate_refuses_verbatim_and_force_overrides(cfg):
    tok = _clean_tok()
    tok.safety = 10.0
    tok.verdict = "🔴"
    t = _BuyTrader(soft=["gmgn-rug-ratio"])
    app = _buy_app(cfg, t, tok)
    assert not asyncio.run(app.manual_buy_mint(MINT))
    assert t.opened == []
    msg = _replies(cfg)[-1]["msg"]
    assert "verdict red" in msg and "gmgn-rug-ratio" in msg
    assert "buy! overrides" in msg
    # the force form steps past the soft gates — and says it did
    assert asyncio.run(app.manual_buy_mint(MINT, force=True))
    assert t.opened and t.opened[0][2] == "manual"
    assert "forced past" in _replies(cfg)[-1]["msg"]


def test_manual_buy_hard_gates_refuse_even_forced(cfg):
    for trader in (_BuyTrader(hard=["gmgn-honeypot"]),
                   _BuyTrader(ban=1800.0),
                   _BuyTrader(lineage="rug-lineage")):
        app = _buy_app(cfg, trader, _clean_tok())
        assert not asyncio.run(app.manual_buy_mint(MINT, force=True))
        assert trader.opened == []
        msg = _replies(cfg)[-1]["msg"]
        assert "no override" in msg


def test_manual_buy_unverified_authorities_is_hard(cfg):
    tok = _clean_tok()
    tok.mint_renounced = None
    t = _BuyTrader()
    app = _buy_app(cfg, t, tok)
    assert not asyncio.run(app.manual_buy_mint(MINT, force=True))
    assert "authorities-unverified" in _replies(cfg)[-1]["msg"]


def test_manual_buy_respects_size_argument_and_cap(cfg):
    t = _BuyTrader()
    app = _buy_app(cfg, t, _clean_tok())
    assert asyncio.run(app.manual_buy_mint(MINT, sol=5.0))
    assert t.opened[0][1] == cfg.copy.max_sol_per_trade


def test_manual_positions_are_never_auto_evicted(cfg):
    from memehound.trader import Trader
    t = Trader.__new__(Trader)
    assert not t._evictable(_pos(reason="manual"))
    assert not t._evictable(_pos(reason="manual-ui"))
    assert t._evictable(_pos(reason="fresh-green"))


# ------------------------------ permanent command/search field

def test_command_field_is_visible_and_slash_focuses_it():
    t, prices = _book()
    for w in (208, 170, 150, 120, 100):
        out = _render(t, prices, width=w,
                      search={"active": False, "text": "", "status": ""})
        assert "type coin, mint, buy, sell or hold" in out, w
        assert "/ to type" in out, w
    # `/` activation is represented by active=True in the pure renderer.
    out = _render(t, prices, width=100,
                  search={"active": True, "text": "sell CA", "status": ""})
    assert "❯ sell CA▌" in out and "esc clears" in out


def test_card_contextual_verbs_follow_held_state():
    held = ui.coin_card_panel({"mint": "M" * 32, "symbol": "CATE",
                               "held": True})
    console = Console(record=True, width=120)
    console.print(held)
    out = console.export_text()
    assert "sell CATE [25|50|100%] · hold CATE" in out
    unheld = ui.coin_card_panel({"mint": "M" * 32, "symbol": "WIF",
                                 "held": False})
    console = Console(record=True, width=120)
    console.print(unheld)
    out = console.export_text()
    assert "buy WIF [sol] · buy! forces the soft gates" in out


def test_explicit_search_line_echoes_typed_text_across_widths():
    t, prices = _book()
    for w in (208, 170, 150, 120, 100):
        out = _render(t, prices, width=w,
                      search={"active": True, "text": "sell CATE 50",
                              "status": ""})
        assert "❯ sell CATE 50▌" in out, w


def test_book_text_input_is_permanent_and_shows_focus_state():
    t, prices = _book()
    inactive = _render(
        t, prices, width=170,
        search={"active": False, "text": "", "status": ""})
    assert "type coin, mint, buy, sell or hold" in inactive
    assert "▌" not in inactive

    active = _render(
        t, prices, width=170,
        search={"active": True, "text": "CATE", "status": ""})
    assert "❯ CATE▌" in active


# --------------------------------------- selection + follow (2026-08-05)

def test_selected_row_marker_and_window_follow_in_the_render():
    t, prices = _book(n_extra=20)
    t.micro_bags = {}            # no bags → the open book gets the full page
    # the render sorts by gain now, so pick the selection from the SAME order
    rows = ui.ordered_positions_by_pnl(t.positions, prices)
    sel = rows[15]
    # 18-row terminal -> 7 book rows after the permanent action line;
    # selection deep
    # below the stored window pulls the viewport down to it
    out = _render(t, prices, width=170, height=18,
                  book_selected_mint=sel.mint, book_scroll=0)
    assert f">{sel.symbol}" in out
    assert "showing 10-16" in out
    # and walking back to the top pulls the viewport back up
    top = rows[0]
    out = _render(t, prices, width=170, height=18,
                  book_selected_mint=top.mint, book_scroll=13)
    assert f">{top.symbol}" in out and "showing 1-7" in out


def test_book_max_rows_formula():
    assert ui.book_holdings_max_rows(
        18, has_positions=True, has_bags=False) == 7
    assert ui.book_holdings_max_rows(
        34, has_positions=True, has_bags=False) == 23
    assert ui.book_holdings_max_rows(
        34, has_positions=True, has_bags=True) == 23
    assert ui.book_holdings_max_rows(
        34, has_positions=True, has_bags=True, search_line=True) == 23
    assert ui.book_holdings_max_rows(
        34, has_positions=True, has_bags=False, card=True) == 16
    assert ui.book_holdings_max_rows(
        8, has_positions=True, has_bags=False) == 3


# --------------------------------------- sell/hold from the command line

def test_parse_search_submit_sell_and_hold_forms():
    from memehound.app import _parse_search_submit
    kind, p = _parse_search_submit("sell CATE")
    assert kind == "sell"
    assert p == {"query": "CATE", "fraction": 1.0, "label": "100"}
    _, p = _parse_search_submit("sell CATE 50")
    assert p["fraction"] == 0.5 and p["label"] == "50"
    _, p = _parse_search_submit("sell CATE 25%")
    assert p["fraction"] == 0.25 and p["label"] == "25"
    assert _parse_search_submit("sell")[0] == "error"
    assert _parse_search_submit("sell CATE x")[0] == "error"
    assert _parse_search_submit("sell CATE 0")[0] == "error"
    assert _parse_search_submit("sell CATE 150")[0] == "error"
    assert _parse_search_submit("hold CATE") == ("hold", "CATE")
    assert _parse_search_submit("hold")[0] == "error"
    assert _parse_search_submit("hold a b")[0] == "error"


def test_match_held_position_resolves_only_the_open_book():
    from memehound.app import _match_held_position
    positions = {"B" * 32: _pos("B" * 32, "WIF")}
    assert _match_held_position("wif", positions) \
        == ("B" * 32, "WIF", "")
    mint, _, err = _match_held_position("cate", positions)
    assert mint is None and "not holding" in err
    # a pasted mint outside the book refuses too — matching itself in
    # _search_matches is not the same as being held
    mint, _, err = _match_held_position("D" * 32, positions)
    assert mint is None and "not holding" in err
    assert _match_held_position("B" * 32, positions)[0] == "B" * 32


def test_match_held_position_includes_bags_for_manual_sell():
    from memehound.app import _match_held_position

    bags = {"B" * 32: {"symbol": "TAIL"}}
    assert _match_held_position("tail", {}, bags) == (
        "B" * 32, "TAIL", "")


# ------------------------------------------- the daemon's sell/hold replies

class _SellTrader:
    executor = None

    def __init__(self, positions=None, ok=True):
        self.positions = positions or {}
        self.micro_bags = {}
        self.closed = []
        self._ok = ok

    async def close(self, mint, price, why, sol_price, fraction,
                    force=False, price_src=""):
        self.closed.append((mint, price, why, fraction))
        return self._ok

    async def bag_route_price(self, mint, sol_price, min_interval_s):
        return 0.02

    async def close_micro_bag_fraction(self, mint, price, why, fraction,
                                       *, sol_price):
        self.closed.append((mint, price, why, fraction, sol_price))
        if fraction >= 1:
            self.micro_bags.pop(mint, None)
        else:
            self.micro_bags[mint]["qty"] *= 1 - fraction
        return True


def _sell_app(cfg, trader, prices=None):
    from memehound.app import App
    app = App.__new__(App)
    app.cfg = cfg
    app.trader = trader
    app.sol = 100.0
    app.prices = prices or {}
    app.log = lambda *_: None
    app.alert = lambda *_: None
    app._sync_pool_subs = lambda: None
    app.audit = _Audit()
    return app


def test_manual_sell_reports_fill_and_refusal_on_the_reply_file(cfg):
    t = _SellTrader({MINT: _pos(MINT, "WIF")})
    app = _sell_app(cfg, t, {MINT: 0.01})
    assert asyncio.run(app.manual_sell_mint(MINT, 0.5, "50"))
    assert t.closed[0][2] == "manual-50" and t.closed[0][3] == 0.5
    row = _replies(cfg)[-1]
    assert row["kind"] == "sell_reply" and row["ok"]
    assert "sold 50% of WIF" in row["msg"]
    # refusal, with the reason where the owner is looking
    assert not asyncio.run(app.manual_sell_mint("X" * 32, 1.0, "100"))
    row = _replies(cfg)[-1]
    assert not row["ok"] and "no open position" in row["msg"]
    # a close the book refuses says so too
    t2 = _SellTrader({MINT: _pos(MINT, "WIF")}, ok=False)
    app2 = _sell_app(cfg, t2, {MINT: 0.01})
    assert not asyncio.run(app2.manual_sell_mint(MINT, 1.0, "100"))
    assert "refused the sell" in _replies(cfg)[-1]["msg"]


def test_manual_sell_works_on_a_bag_and_preserves_partial_remainder(cfg):
    t = _SellTrader()
    t.micro_bags[MINT] = {"symbol": "TAIL", "qty": 100.0,
                          "last_px": 0.01}
    app = _sell_app(cfg, t)

    assert asyncio.run(app.manual_sell_mint(MINT, 0.25, "25"))
    assert t.closed[-1][0:4] == (MINT, 0.02, "manual-bag-25", 0.25)
    assert t.micro_bags[MINT]["qty"] == 75.0
    assert "sold 25% of bag TAIL" in _replies(cfg)[-1]["msg"]


def test_manual_bag_sell_does_nothing_without_a_fresh_route(cfg):
    t = _SellTrader()
    t.micro_bags[MINT] = {"symbol": "TAIL", "qty": 100.0,
                          "last_px": 99.0}

    async def no_route(*_args, **_kwargs):
        return 0.0

    t.bag_route_price = no_route
    app = _sell_app(cfg, t)

    assert not asyncio.run(app.manual_sell_mint(MINT, 1.0, "ALL"))
    assert t.micro_bags[MINT]["qty"] == 100.0
    assert t.closed == []
    assert "no fresh sell route" in _replies(cfg)[-1]["msg"]


def test_hold_toggle_answers_on_the_reply_file(cfg):
    class _T:
        positions = {MINT: _pos(MINT, "WIF")}

        def save(self):
            pass

    app = _sell_app(cfg, _T())
    assert app.toggle_hold(MINT)
    row = _replies(cfg)[-1]
    assert row["kind"] == "hold_reply" and row["ok"]
    assert "HOLD ON" in row["msg"] and "WIF" in row["msg"]
    assert app.toggle_hold(MINT)
    assert "off — normal exits resume" in _replies(cfg)[-1]["msg"]
    assert not app.toggle_hold("Y" * 32)
    assert not _replies(cfg)[-1]["ok"]
