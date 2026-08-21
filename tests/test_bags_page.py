"""Page 7 — the full BAGS book (2026-08-05).

Every micro-bag / whale remainder gets one full row: what it was kept on,
how old it is, how much is left, what that is worth at mark, the multiple
since it was kept, its peak multiple, the trail line it rides and what
happens next. Biggest value at mark first — the tail worth the most is
the tail worth a decision. This is where the owner inspects the tails;
the page-2 BAGS panel only ever showed the top four.

The MARK comes from the daemon's `last_px` stamp, not from the viewer's
`prices` dict (which is primed for open positions only and does not cover
bag mints) — so every row carries the age of its price and the page says
which marks are old.
"""
import time

from rich.console import Console

from memehound import ui


class _Exits:
    micro_bag_trail_pct = 40


class _Cfg:
    exits = _Exits()


class _Shadow:
    def recent_hit_rate(self):
        return None


class _Trader:
    conv_scores = {}
    closed = []
    shadow = _Shadow()
    cfg = _Cfg()

    def __init__(self, micro_bags=None, positions=None):
        self.micro_bags = micro_bags or {}
        self.positions = positions or {}

    def pnl_summary(self, _prices):
        return {"realized_usd": 0.0, "unrealized_usd": 0.0,
                "open_banked_usd": 0.0, "open_total_usd": 0.0,
                "total_pnl_usd": 0.0, "day_realized_usd": 0.0,
                "open": len(self.positions), "closed": 0, "shadow": {}}


def _bag(mint="B1", symbol="TAIL", qty=1000.0, keep=0.001, peak=0.004,
         last=0.003, kept_ago_h=5.0, px_ago_h=0.1, why="leader-exit",
         kind="micro", **kw):
    now = time.time()
    return {"mint": mint, "symbol": symbol, "qty": qty, "keep_px": keep,
            "peak": peak, "last_px": last, "entry_price": keep,
            "last_px_t": now - px_ago_h * 3600, "t": now - kept_ago_h * 3600,
            "from": why, "kind": kind, **kw}


def _trader(*bags):
    return _Trader({b["mint"]: b for b in bags})


def _render(trader, width=170, height=34, prices=None, **kw):
    console = Console(record=True, width=width, height=height)
    # the attach viewer always hands a search dict — that is what arms the
    # book page's command bar (verbs live on this page now)
    kw.setdefault("search", {"active": False, "text": "", "status": "",
                             "card": None, "pending": ""})
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0, sol=150,
        scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[], trader=trader,
        prices=prices or {}, feed=[], n_wallets=1, roster={}, breaker="",
        attach_mode=True, page="book", **kw))
    return console.export_text()


# --------------------------------------------------------- key and label

def test_bags_fold_into_the_book_page():
    """2026-08-08 (eight become five): bags are a read-only section on the
    BOOK page (key 3) now. Every legacy bags alias resolves there."""
    assert ui.page_key("3") == "book"
    assert ui.page_key("bags") == "book"
    assert ui.page_key("tails") == "book"
    assert ui.page_key("7") == "book"
    assert ui.page_label("3") == "page 3/5 book"
    # `g` is no longer a bags alias (owner ruling 2026-08-09) — letter page
    # jumps are s/d/e only, so a bare g falls home to the radar
    assert ui.page_key("g") == "trade"
    # the old flow board became the letter-only WALLETS page (key e)
    assert ui.page_key("8") == "wallets"
    assert ui.page_key("flow") == "wallets"


def test_book_answers_to_key_three_and_to_the_right_arrow_from_the_radar():
    """The book page answers to key `3` (and every legacy positions/bags
    alias) from anywhere, and to → FROM THE RADAR (hub-and-spoke). From a
    spoke → does nothing unless it is the reverse that walks home."""
    from memehound.app import _top_page_after_key
    for page in ("trade", "ledger", "book", "diag", "pulse"):
        assert _top_page_after_key(page, "3") == ("book", False)
    # → reaches the book from the radar; the reverse (←) walks it home
    assert _top_page_after_key("trade", "\x1b[C") == ("book", False)
    assert _top_page_after_key("book", "\x1b[D") == ("trade", False)
    # letter jumps are gone: g/p no longer navigate
    assert _top_page_after_key("trade", "g") == ("trade", False)
    assert _top_page_after_key("ledger", "p") == ("ledger", False)
    # a non-reverse arrow on a spoke does nothing
    assert _top_page_after_key("book", "\x1b[C") == ("book", False)
    assert _top_page_after_key("ledger", "\x1b[D") == ("ledger", False)


# ------------------------------------------------------ the mark, honestly

def test_mark_falls_back_to_the_daemon_stamp_and_reports_its_age():
    """The viewer's `prices` dict never holds bag mints, so `last_px` is
    the working source — and the row says how old that print is."""
    t = _trader(_bag(mint="B1", last=0.003, px_ago_h=9.0))
    row = ui.micro_bag_rows(t, {})[0]
    assert row["px"] == 0.003
    assert row["px_live"] is False
    assert 8.9 * 3600 < row["px_age_s"] < 9.1 * 3600
    assert ui.bag_mark_age_text(row).plain.startswith("9h")


def test_live_price_wins_when_the_feed_actually_has_the_mint():
    t = _trader(_bag(mint="B1", qty=100.0, last=0.003))
    row = ui.micro_bag_rows(t, {"B1": 0.005})[0]
    assert row["px"] == 0.005
    assert row["px_live"] is True
    assert row["mark"] == 0.5
    assert ui.bag_mark_age_text(row).plain == "live"


def test_multiples_are_measured_against_the_kept_price():
    t = _trader(_bag(keep=0.001, peak=0.004, last=0.003))
    row = ui.micro_bag_rows(t, {})[0]
    assert round(row["mult"], 2) == 3.0
    assert round(row["peak_mult"], 2) == 4.0


def test_rows_are_ranked_by_value_at_mark():
    t = _trader(_bag(mint="S", symbol="SMALL", qty=10.0, last=0.001),
                _bag(mint="B", symbol="BIG", qty=10_000.0, last=0.001),
                _bag(mint="M", symbol="MID", qty=500.0, last=0.001))
    assert [r["symbol"] for r in ui.micro_bag_rows(t, {})] == [
        "BIG", "MID", "SMALL"]


# ---------------------------------------------------------- what's next

def test_next_action_shows_the_room_left_above_the_trail_line():
    # peak 0.004, trail 40% -> sells at 0.0024; price 0.003 is 25% above
    row = ui.micro_bag_rows(_trader(_bag(peak=0.004, last=0.003)), {})[0]
    out = ui.bag_next_action_text(row, 40).plain
    assert "trail 40%" in out and "25% left" in out


def test_next_action_says_selling_when_the_trail_is_already_breached():
    row = ui.micro_bag_rows(_trader(_bag(peak=0.004, last=0.002)), {})[0]
    assert "selling" in ui.bag_next_action_text(row, 40).plain


def test_dead_route_clock_wins_over_a_comfortable_looking_cushion():
    """A bag whose SELL ROUTE has been gone 21h books at ZERO in 3h. That
    must not render as a roomy trail cushion just because the last print
    was high."""
    now = time.time()
    row = ui.micro_bag_rows(
        _trader(_bag(peak=0.004, last=0.004, px_ago_h=21.0, route="dead",
                     no_route_since=now - 21 * 3600)), {})[0]
    out = ui.bag_next_action_text(row, 40).plain
    assert "no route" in out and "zero in 3h" in out
    assert "left" not in out


def test_a_stale_mark_alone_never_cries_write_off():
    """The write-off warning keys on the ROUTER, not on price age.

    Jupiter's batch price API does not index most micro-caps, so a stale
    mark is usually our own blind spot — 26 live bags carried one on the
    day this was measured. Warning on price age would have called every
    one of them a write-off. With no no-route verdict, the row shows its
    ordinary trail cushion and the px_age column carries the staleness."""
    row = ui.micro_bag_rows(
        _trader(_bag(peak=0.004, last=0.004, px_ago_h=21.0)), {})[0]
    out = ui.bag_next_action_text(row, 40).plain
    assert "zero" not in out and "trail 40%" in out
    assert row["route"] == "" and row["no_route_s"] is None
    # the staleness column still tells the truth about the mark
    assert 20.9 * 3600 < row["px_age_s"] < 21.1 * 3600


def test_bag_rows_carry_the_routers_verdict_for_the_page():
    now = time.time()
    row = ui.micro_bag_rows(
        _trader(_bag(route="dead", no_route_since=now - 2 * 3600)), {})[0]
    assert row["route"] == "dead"
    assert 1.9 * 3600 < row["no_route_s"] < 2.1 * 3600


def test_lane_renders_a_dot_when_no_lane_was_recorded():
    plain = _trader(_bag())
    assert ui.bag_lane_text(ui.micro_bag_rows(plain, {})[0]).plain == "·"
    armed = _trader(_bag(whale_key="a", whale_arm="b"))
    assert "whale a" in ui.bag_lane_text(
        ui.micro_bag_rows(armed, {})[0]).plain


# ------------------------------------------------------------ the total

def test_total_line_counts_the_tails_and_their_worth():
    t = _trader(_bag(mint="A", qty=1000.0, last=0.01),
                _bag(mint="B", qty=1000.0, last=0.02))
    out = ui.bags_total_line(ui.micro_bag_rows(t, {}), 40).plain
    assert "2 riding" in out and "$30.00 at mark" in out
    assert "all trail 40% off peak" in out


def test_total_line_flags_marks_that_are_going_stale():
    t = _trader(_bag(mint="A", px_ago_h=0.1), _bag(mint="B", px_ago_h=9.0))
    out = ui.bags_total_line(ui.micro_bag_rows(t, {}), 40).plain
    assert "1 priced over 6h ago" in out


def test_total_line_on_an_empty_book():
    assert "no bags riding" in ui.bags_total_line([], 40).plain


# ------------------------------------------------------------- rendering

def test_bags_section_renders_every_column_in_words():
    t = _trader(_bag(symbol="TAILCOIN", why="leader-exit", qty=80_300.0,
                     keep=0.001, peak=0.004, last=0.003, kept_ago_h=20.0))
    out = _render(t)
    assert "page 3/5 book" in out
    assert "1 bags" in out
    for header in ("token", "kind", "source", "age", "basis", "now",
                   "profit", "profit$", "value$", "next"):
        assert header in out, header
    assert "TAILCOIN" in out and "leader-exit" in out
    assert "$240.90" in out          # value at mark
    assert "▲ 200%" in out
    assert "trail 40%" in out
    assert "type coin, mint, buy, sell or hold" in out


def test_book_page_states_the_arrow_map_on_screen():
    """The page-specific navigation hint names the working destinations."""
    hint = ui.nav_hint("book")
    assert "← radar" in hint
    assert "1-5 pages" in hint
    # the words of the rejected walk are gone from the screen
    assert "← prev" not in hint and "→ next" not in hint


def test_book_page_empty_book_says_so():
    # no positions and no bags -> one honest empty row
    out = _render(_Trader())
    assert "no open" in out and "no holdings" in out


def test_bags_page_never_crops_a_word_at_any_width():
    """The drop ladder must shed whole COLUMNS, never half a word. Two
    slack cells stay unspent so rich's expand only ever pads."""
    t = _trader(*[_bag(mint=f"B{i}", symbol=f"TAIL{i}", qty=1000.0 * (i + 1),
                       why="momentum-fade", last=0.003)
                  for i in range(6)])
    for width in (208, 170, 150, 120, 100):
        out = _render(t, width=width)
        assert "page 3/5 book" in out, width
        assert "6 bags" in out, width
        # every rendered line fits its terminal
        for line in out.splitlines():
            assert len(line) <= width, (width, len(line), line)
        # Common economic columns survive every rung, spelled in full.
        for header in ("token", "kind", "source", "profit", "profit$",
                       "value$", "next"):
            assert header in out, (width, header)
        assert "momentum-fade" in out, width
        assert "trail 40%" in out, width


def test_bags_book_width_ladder_stays_under_budget():
    for width in (100, 120, 150, 170, 208, 260):
        cols = ui.bags_book_cols(width)
        total = sum(w for _, _, w in cols)
        assert total <= max(60, width - 6) - 2, (width, total)
        names = [c[0] for c in cols]
        # the core never drops, at any width
        for core in ("token", "kept on", "age", "worth", "vs kept", "next"):
            assert core in names, (width, core)
        # the reason column always has room for the longest real reason
        # (`conviction-collapse`, 19) — it is never the thing that crops
        kept_w = next(w for n, _, w in cols if n == "kept on")
        assert kept_w >= 20, (width, kept_w)
        token_w = next(w for n, _, w in cols if n == "token")
        assert token_w >= 15, (width, token_w)
    # qty and peak are the rungs that pay for that floor at 100 cols
    assert "qty" not in [c[0] for c in ui.bags_book_cols(100)]
    assert "qty" in [c[0] for c in ui.bags_book_cols(120)]


# ----------------------------------------------------- selection + scroll

def _mints(t):
    return [r["mint"] for r in ui.micro_bag_rows(t, {})]


def test_selection_follows_the_cursor_past_both_edges():
    """The shared list-follow mechanic (the open book uses it too): ↑/↓ and
    PgUp/PgDn move the cursor, and the window only shifts when the cursor
    walks past an edge, never losing it."""
    from memehound.app import _book_cursor_after_key
    t = _trader(*[_bag(mint=f"B{i:02d}", symbol=f"T{i}",
                       qty=(40 - i) * 100.0, last=0.001) for i in range(40)])
    mints = _mints(t)
    rows, scroll, cursor = 8, 0, 0
    seen_scrolls = []
    for key, times in (("j", 20), ("k", 25), ("\x1b[6~", 5),
                       ("\x1b[5~", 8)):
        for _ in range(times):
            cursor = _book_cursor_after_key(cursor, key, len(mints))
            if cursor < scroll:
                scroll = cursor
            elif cursor >= scroll + rows:
                scroll = cursor - rows + 1
            visible, scroll, total = ui.position_window(
                ui.micro_bag_rows(t, {}), mints[cursor], rows, scroll)
            assert total == 40
            assert mints[cursor] in [v["mint"] for v in visible]
            seen_scrolls.append(scroll)
    assert cursor == 0                      # clamped back at the top
    assert max(seen_scrolls) > 0            # the viewport really moved
    assert min(seen_scrolls) == 0


def test_selected_bag_row_is_marked_in_the_shared_viewport():
    t = _trader(*[_bag(mint=f"B{i:02d}", symbol=f"TAIL{i}",
                       qty=(30 - i) * 100.0, last=0.001) for i in range(30)])
    mints = _mints(t)                      # ranked by value at mark, desc
    out = _render(t, height=40, bag_selected_mint=mints[2])
    assert ">TAIL2" in out
    assert "showing top" not in out


def test_book_is_one_window_and_every_bag_is_reachable_by_shared_scroll():
    t = _trader(*[_bag(mint=f"B{i:02d}", symbol=f"TAIL{i}",
                       qty=(30 - i) * 100.0, last=0.001) for i in range(30)])
    mints = _mints(t)
    out = _render(t, height=18, book_scroll=29,
                  book_selected_mint=mints[-1])
    assert ">TAIL29" in out
    assert "showing top" not in out
    assert sum(line.startswith("╭─") for line in out.splitlines()) == 1


def test_short_terminal_shows_all_bags_count_and_the_input_bar():
    t = _trader(*[_bag(mint=f"B{i:02d}", qty=100.0, last=0.001)
                  for i in range(30)])
    out = _render(t, width=150, height=18)
    assert "30 bags" in out
    assert "type coin, mint, buy, sell or hold" in out
    assert ui.bags_book_max_rows(18) == 8


def test_big_bag_worth_compacts_instead_of_cropping_its_cents():
    """A cropped `$771,400.19` reads as `$771,400.` — a money figure must
    never lose digits silently, so it compacts past $10k instead."""
    assert ui.fmt_bag_worth(77.44) == "$77.44"
    assert ui.fmt_bag_worth(2137.94) == "$2,137.94"
    assert ui.fmt_bag_worth(9999.99) == "$9,999.99"
    assert ui.fmt_bag_worth(771_400.19) == "$771.4k"
    assert ui.fmt_bag_worth("bad") == "·"
    t = _trader(_bag(qty=10_000_000.0, last=0.1))
    assert "$1,000.0k" in _render(t, width=150)


def test_kept_qty_compacts_across_five_orders_of_magnitude():
    assert ui.fmt_qty(56) == "56"
    assert ui.fmt_qty(80_307.9) == "80.3k"
    assert ui.fmt_qty(2_500_000) == "2.5M"
    assert ui.fmt_qty(0.25) == "0.25"
    assert ui.fmt_qty(None) == "·"


def test_bag_mark_stays_out_of_the_money_strip_up_down_number():
    """Owner ruling 2026-08-05: the up/down number is OPEN POSITIONS ONLY.

    A bag's mark is its full market value, not a gain, so adding it turned
    a P&L figure into a mixture of two different things — on the live book
    that inflated `up $50` to `up $477`. Bags keep their own display.
    """
    from memehound.models import Position
    bags = {f"B{i}": _bag(mint=f"B{i}", qty=1000.0, last=0.1)
            for i in range(4)}                       # $400 at mark
    t = _Trader(bags, {"M1": Position(
        mint="M1", symbol="OPEN", entry_price=0.001, qty=100_000.0,
        sol_in=1.0, usd_in=100.0, opened=time.time() - 600,
        reason="copy:7cVy")})
    t.pnl_summary = lambda _p: {
        "realized_usd": 0.0, "unrealized_usd": 50.0, "open_banked_usd": 0.0,
        "open_total_usd": 0.0, "total_pnl_usd": 50.0,
        "day_realized_usd": 7.0, "open": 1, "closed": 0, "shadow": {}}
    console = Console(record=True, width=170, height=30)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0, sol=150,
        scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[], trader=t,
        prices={"M1": 0.0015}, feed=[], n_wallets=1, roster={}, breaker="",
        attach_mode=True, page="positions"))
    strip = [ln for ln in console.export_text().splitlines()
             if "MONEY" in ln][0]
    assert "in play $100" in strip          # cost basis of the open book
    assert "up $50.00 right now" in strip   # the position's gain, alone
    assert "$450" not in strip and "$400" not in strip   # no bag mark
    # and the bags are not lost — they have their own line
    assert sum(r["mark"] for r in ui.micro_bag_rows(t, {})) == 400.0
