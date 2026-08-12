"""Formatters, charts, config semantics."""
from rich.console import Console

from memehound import config, ui
from memehound.models import Position, Token
from memehound.scanner import note_price_sample, window_change_pct
from memehound.servicehealth import HealthSnapshot, ServiceRow


def _styled_parts(t):
    return [(t.plain[s.start:s.end], str(s.style)) for s in t.spans]


def _service_health_snapshot(*rows):
    return HealthSnapshot(checked_at=100.0, rows=tuple(
        ServiceRow(name=name, expected="enabled", actual="active/running",
                   severity=severity, restarts=0, last_output_at=99.0,
                   reason=reason) for name, severity, reason in rows))


def test_service_health_banner_is_compact_bounded_and_warning_aware():
    healthy = _service_health_snapshot(("memehound.service", "ok", "running"))
    warning = _service_health_snapshot(
        ("optional.service", "warn", "active but disabled"))
    failing = _service_health_snapshot(
        ("one.service", "fail", "one"), ("two.service", "fail", "two"),
        ("three.service", "fail", "three"), ("four.service", "fail", "four"))
    assert ui.service_health_banner(healthy).plain == "SYSTEM OK"
    assert ui.service_health_banner(warning).plain.startswith("SYSTEM WARN")
    failed = ui.service_health_banner(failing).plain
    assert failed.startswith("SYSTEM FAIL")
    assert "one.service: one" in failed and "two.service: two" in failed
    assert "three.service" not in failed and "+2 more" in failed


def test_service_health_banner_stays_one_line_and_preserves_failure_count():
    health = _service_health_snapshot(
        ("gmgn-wallet.service", "fail", "oldest coverage 999s old"),
        ("memehound-gmgn-wallet-bridge.service", "fail", "cursor behind"),
        ("memehound.service", "fail", "radar stale"),
        ("memehound-walletminer.service", "fail", "job stale"))
    for width in (60, 80, 120):
        console = Console(record=True, width=width, height=3)
        console.print(ui.service_health_banner(health, width=width))
        lines = console.export_text().rstrip("\n").splitlines()
        assert len(lines) == 1 and lines[0].startswith("SYSTEM FAIL")
        assert "more" in lines[0] and len(lines[0]) <= width


def test_services_scroll_accepts_list_keys_and_clamps_to_last_window():
    from memehound.app import _service_scroll_after_key
    assert _service_scroll_after_key(0, "j", 41, 4) == (1, True)
    assert _service_scroll_after_key(0, "k", 41, 4) == (0, True)
    assert _service_scroll_after_key(0, "\x1b[6~", 41, 4) == (10, True)
    assert _service_scroll_after_key(37, "\x1b[6~", 41, 4) == (37, True)
    assert _service_scroll_after_key(1, "\x1b[<64;20;10M", 41, 4) == (0, True)


def test_money_strip_plain_words_and_sign_styling():
    m = ui.money_strip(in_play_usd=42.0, open_pnl_usd=3.1, day_usd=12.0,
                       live=False, has_open=True)
    parts = _styled_parts(m)
    assert "in play $42.00" in m.plain
    assert ("up $3.10 right now", "green") in parts
    assert ("+$12.00", "bold green") in parts            # made today
    # redundant all-time and the turnover figure are gone (operator:
    # recycled-stake totals read as money lost); paper mode stays silent
    assert "made all time" not in m.plain
    assert "spent today" not in m.plain
    assert "practice" not in m.plain
    assert "REAL MONEY" not in m.plain
    # losses go red, and a live executor screams REAL MONEY;
    # no sol price -> SOL amount only, no USD guess
    m = ui.money_strip(in_play_usd=0.0, open_pnl_usd=-2.0, day_usd=-5.0,
                       live=True, has_open=True)
    parts = _styled_parts(m)
    assert ("down $2.00 right now", "red") in parts
    assert ("-$5.00", "bold red") in parts
    assert ("REAL MONEY", "bold red") in parts
    # nothing open: the up/down segment stays out of the way
    m = ui.money_strip(in_play_usd=0.0, open_pnl_usd=0.0, day_usd=0.0,
                       live=False, has_open=False)
    assert "right now" not in m.plain


def test_fmt_price_subscript_notation():
    assert ui.fmt_price(3.427e-05) == "0.0₄3427"
    assert ui.fmt_price(1.3e-09) == "0.0₈13"
    assert ui.fmt_price(0.0523) == "0.0523"
    assert ui.fmt_price(3.45) == "3.45"
    assert ui.fmt_price(1234.5) == "1,234"
    assert ui.fmt_price(0) == "—"


def test_fmt_usd_and_age():
    assert ui.fmt_usd(13_523) == "13.5k"
    assert ui.fmt_usd(1_234_567) == "1.2M"
    assert ui.fmt_usd(1_234_567_890) == "1.2B"
    assert ui.fmt_usd(999) == "999"
    assert ui.fmt_age(2) == "2m"
    assert ui.fmt_age(192) == "3h12m"
    assert ui.fmt_age(347) == "5h47m"
    assert ui.fmt_age(604) == "10h"
    assert ui.fmt_age(664) == "11h"
    assert ui.fmt_age(None) == "?"


class _McapTrader:
    """Minimal trader stub for rendering the positions panel."""

    def __init__(self, positions):
        self.positions = positions
        self.conv_scores = {}


def _mcap_position(mint, symbol):
    return Position(mint=mint, symbol=symbol, entry_price=1.0, qty=10.0,
                    sol_in=0.1, usd_in=10.0, opened=0.0, reason="copy:leader")


def _render_positions(trader, prices, registry, width=120):
    console = Console(record=True, width=width, height=25)
    console.print(ui.positions_panel(trader, prices, now=0.0,
                                     token_registry=registry))
    return console.export_text()


def test_positions_panel_mcap_is_live_from_price():
    # mcap now tracks the LIVE price × pump supply, so it keeps updating even
    # after the coin drops off the radar — price 0.0039 × 1e9 = $3.9M
    pos = _mcap_position("RUNNER", "BIG")
    trader = _McapTrader({"RUNNER": pos})
    registry = {"RUNNER": Token(mint="RUNNER", symbol="BIG",
                                market_cap_usd=1_000.0)}  # stale — ignored

    out = _render_positions(trader, {"RUNNER": 0.0039}, registry)

    assert "mcap" in out          # column header present
    assert "3.9M" in out          # live price drives it, not the stale registry


def test_positions_panel_mcap_falls_back_to_registry_then_placeholder():
    known = _mcap_position("TICKET", "SML")
    unknown = _mcap_position("GHOST", "UNK")
    trader = _McapTrader({"TICKET": known, "GHOST": unknown})
    # no live price (0.0) -> fall back to registry FDV; GHOST not on the board
    registry = {"TICKET": Token(mint="TICKET", symbol="SML", fdv=21_600.0)}

    out = _render_positions(trader, {"TICKET": 0.0, "GHOST": 0.0}, registry)

    assert "21.6k" in out         # FDV fallback humanized
    assert "·" in out        # dim placeholder for the unknown mint


def test_move_cell_uses_column_safe_percent_text():
    assert ui.move_cell(3).plain == "↗3%"
    assert ui.move_cell(236).plain == "↑236%"
    assert ui.move_cell(1796).plain == "↑1.8k"
    assert ui.move_cell(-59).plain == "↓59%"
    assert ui.move_cell(-1250).plain == "↓1.2k"


def test_braille_chart_shape():
    lines = ui.braille_chart(list(range(10)), width=20, height=3)
    assert len(lines) == 3 and all(len(ln) == 20 for ln in lines)
    assert any(ch != " " for ln in lines for ch in ln)
    # degenerate inputs never crash
    assert ui.braille_chart([], 10, 2) == [" " * 10] * 2
    assert ui.braille_chart([5.0], 10, 2) == [" " * 10] * 2
    assert ui.braille_chart([3, 3, 3], 10, 2)[1]  # flat series ok


def test_meter_bands():
    assert ui.meter(100).plain.startswith("▰▰▰▰▰")
    assert ui.meter(0).plain.startswith("▱▱▱▱▱")


ALL_PAGES = ("trade", "positions", "intel", "diag", "pulse", "ledger",
             "bags", "flow")


def test_top_keyboard_page_actions():
    """The eight-page map (owner ruling 2026-08-05): positions 3->2, ops
    2->3, bags NEW on 7, flow 7->8. Letters follow their page."""
    from memehound.app import _top_page_after_key

    assert _top_page_after_key("trade", "1") == ("trade", False)
    assert _top_page_after_key("trade", "2") == ("positions", False)
    assert _top_page_after_key("trade", "3") == ("intel", False)
    assert _top_page_after_key("trade", "4") == ("diag", False)
    assert _top_page_after_key("trade", "5") == ("pulse", False)
    assert _top_page_after_key("trade", "6") == ("ledger", False)
    assert _top_page_after_key("trade", "7") == ("bags", False)
    assert _top_page_after_key("trade", "8") == ("flow", False)
    # letters ride along with their page
    assert _top_page_after_key("trade", "p") == ("positions", False)
    assert _top_page_after_key("trade", "i") == ("intel", False)
    assert _top_page_after_key("trade", "d") == ("diag", False)
    assert _top_page_after_key("trade", "g") == ("bags", False)
    assert _top_page_after_key("trade", "f") == ("flow", False)
    assert _top_page_after_key("intel", "s") == ("ledger", False)
    assert _top_page_after_key("intel", "1") == ("trade", False)
    # tab is unchanged by the move: still trade <-> ops, now 1 <-> 3
    assert _top_page_after_key("trade", "\t") == ("intel", False)
    assert _top_page_after_key("intel", "\t") == ("trade", False)
    assert _top_page_after_key("trade", "x") == ("trade", False)
    assert _top_page_after_key("intel", "q") == ("intel", True)


# The whole arrow map, as the owner ruled it on 2026-08-05 (final): four
# FIXED DESTINATIONS, the same answer from every one of the eight pages.
# Every arrow test in this file reads this one dict, so the map cannot be
# right in one test and stale in the next.
ARROW_DESTINATIONS = {
    "\x1b[D": "positions",   # left  → the open positions book (page 2)
    "\x1b[C": "bags",        # right → the bags (page 7)
    "\x1b[A": "trade",       # up    → home (page 1)
    "\x1b[B": "positions",   # down  → kept on the open book, same as left
}


def test_every_arrow_is_one_fixed_destination_from_every_page():
    """Owner ruling 2026-08-05 (FINAL, replacing the prev/next walk that
    shipped in 13b7741 and was rejected on use): ← is always the open
    positions page, → is always the bags page, ↑ is always page 1, and ↓
    keeps pointing at the open positions page. Where you stood before the
    keypress must make NO difference — that is the whole ruling."""
    from memehound.app import _top_page_after_key

    for page in ALL_PAGES:
        for key, dest in ARROW_DESTINATIONS.items():
            assert _top_page_after_key(page, key) == (dest, False), (page, key)


def test_left_twice_stays_and_left_then_right_is_positions_then_bags():
    """The owner's own sequence, spelled out: ← twice is still positions
    (a walking ← would have moved on), ← then → is positions then bags,
    and ↑ lands home from wherever the pair left you. A prev/next walk
    cannot pass this, which is the point of pinning it as a sequence."""
    from memehound import ui
    from memehound.app import _top_page_after_key

    left, right, up = "\x1b[D", "\x1b[C", "\x1b[A"
    page, seen = "trade", []
    for key in (left, left, right, left, right, right, up):
        page, _quit = _top_page_after_key(page, key)
        seen.append(ui.page_number(page))
    assert seen == [2, 2, 7, 2, 7, 7, 1]
    # and the same sequence from every other starting page ends the same
    for start in ALL_PAGES:
        page = start
        for key in (left, right, left):
            page, _quit = _top_page_after_key(page, key)
        assert ui.page_number(page) == 2, start


def test_the_legend_names_the_page_each_arrow_actually_goes_to():
    """The words on screen and the map in the code are pinned to each
    other. A legend that says one page while the key opens another is the
    failure this whole arrow thread has been about, so the test derives
    the expected words from the map rather than repeating them."""
    from memehound import ui
    from memehound.app import _top_page_after_key

    for key, dest in ARROW_DESTINATIONS.items():
        assert _top_page_after_key("diag", key) == (dest, False)
    # ← and ↓ share page 2, so the legend prints them together; → names
    # the bags page; ↑ names page 1 by NUMBER, since "trade" is page 1
    assert ui.PAGE_TITLES["positions"] in ui.NAV_HINT
    assert ui.PAGE_TITLES["bags"] in ui.NAV_HINT
    assert f"page {ui.page_number('trade')}" in ui.NAV_HINT
    assert "1-8 pages" in ui.NAV_HINT
    for arrow in ("←", "→", "↑", "↓"):
        assert arrow in ui.NAV_HINT, arrow
    # the short form the page-2 bar prints is the same map, fewer cells
    assert "← positions" in ui.NAV_HINT_SHORT
    assert "→ bags" in ui.NAV_HINT_SHORT
    # the rejected walk's words are nowhere
    for word in ("prev", "next"):
        assert word not in ui.NAV_HINT and word not in ui.NAV_HINT_SHORT


def test_books_no_longer_swallow_the_arrow_keys():
    """Row movement lives on j/k, PgUp/PgDn and the wheel so the arrows can
    reach the page map from inside both books."""
    from memehound.app import _book_cursor_after_key

    for arrow in ("\x1b[A", "\x1b[B", "\x1b[C", "\x1b[D"):
        assert _book_cursor_after_key(5, arrow, 40) is None
    assert _book_cursor_after_key(5, "j", 40) == 6
    assert _book_cursor_after_key(5, "k", 40) == 4
    assert _book_cursor_after_key(5, "\x1b[6~", 40) == 15
    assert _book_cursor_after_key(5, "\x1b[5~", 40) == 0


def test_no_handler_anywhere_claims_an_arrow_key():
    """Sweep every keyboard handler on every page: an arrow must fall
    through all of them unhandled so the page map is the only thing that
    ever sees it.

    The gap this pins was real and pty-proven: page 6 (trades) routed
    ↑/↓ into _top_scroll_delta_after_key without the arrow guard its
    neighbours had, so ↑ scrolled the LOSSES column instead of returning
    to page 1."""
    from memehound.app import (ARROW_KEYS, _book_cursor_after_key,
                               _top_feed_scroll_after_key,
                               _top_flow_scrolls_after_key,
                               _top_scroll_delta_after_key,
                               _watch_trade_action_after_key)

    for arrow in ARROW_KEYS:
        assert _top_scroll_delta_after_key(arrow) is None, arrow
        assert _book_cursor_after_key(5, arrow, 40) is None, arrow
        for page in ALL_PAGES:
            assert _top_feed_scroll_after_key(page, 4, arrow) == (4, False)
            assert _top_flow_scrolls_after_key(
                page, (1, 2, 3, 4), arrow, 208, 52) == ((1, 2, 3, 4), False)
            _a, _p, handled = _watch_trade_action_after_key(
                page, False, arrow)
            assert handled is False, (page, arrow)
    # the keys that DO scroll are untouched
    assert _top_scroll_delta_after_key("k") == 1
    assert _top_scroll_delta_after_key("j") == -1
    assert _top_flow_scrolls_after_key(
        "ledger", (0, 0, 0, 0), "k", 208, 52)[1] is True


def test_both_key_loops_dispatch_arrows_before_anything_else():
    """Ordering, not just arithmetic. The page map can be perfect and the
    arrows still broken if a page-specific handler runs first — which is
    exactly what the `/` command line did on page 2: it owned the keyboard
    while open, dropped every non-printable key, and ←/→/↑ did nothing at
    all until Esc. Every drain loop must hand an arrow straight to the
    page map."""
    import inspect
    import re

    from memehound import app

    src = inspect.getsource(app).splitlines()
    loops = [i for i, line in enumerate(src) if line.strip() == "while key:"]
    assert len(loops) == 2, f"expected the watch + viewer loops, got {loops}"
    for i in loops:
        guard = src[i + 1].strip()
        assert re.fullmatch(r"if _is_arrow\(key\):", guard), \
            f"line {i + 2} must guard arrows first, found {guard!r}"


def test_escape_sequences_are_never_delivered_in_pieces():
    """THE root cause of "if I go left and again press right I go to some
    other page" (owner, 2026-08-05), pinned at the byte level.

    A terminal may hand over ESC, '[' and 'D' in three separate reads.
    The old reader gave up after one 10 ms poll and returned them as three
    keys — and 'D' is the hotkey for page 4, so a LEFT that arrived a beat
    late landed on diag while the next RIGHT appeared to do nothing. A
    fragment must never leave read_key as a key."""
    import os
    import time

    from memehound.app import ESC_HOLD_SECONDS, _TopKeyboard, _esc_state

    assert _esc_state(b"\x1b") == "more"
    assert _esc_state(b"\x1b[") == "more"
    assert _esc_state(b"\x1b[D") == "done"
    assert _esc_state(b"\x1b[<64;20;10") == "more"
    assert _esc_state(b"\x1b[<64;20;10M") == "done"
    assert _esc_state(b"\x1b[5~") == "done"
    assert _esc_state(b"a") == "done"

    r, w = os.pipe()
    try:
        kb = _TopKeyboard()
        kb.fd = r
        for arrow in ("\x1b[A", "\x1b[B", "\x1b[C", "\x1b[D"):
            # byte-at-a-time delivery, each byte a full poll apart
            for i, byte in enumerate(arrow.encode()):
                os.write(w, bytes([byte]))
                got = kb.read_key()
                if i < len(arrow) - 1:
                    assert got == "", (arrow, i, got)
            assert got == arrow, (arrow, got)
        # application-cursor-key spelling folds onto the same key
        os.write(w, b"\x1bOD")
        assert kb.read_key() == "\x1b[D"
        # a real, lone Esc still arrives — after the hold, not before
        os.write(w, b"\x1b")
        assert kb.read_key() == ""
        time.sleep(ESC_HOLD_SECONDS + 0.02)
        assert kb.read_key() == "\x1b"
        # ordinary keys are untouched and never held
        os.write(w, b"7")
        assert kb.read_key() == "7"
    finally:
        os.close(r)
        os.close(w)


def test_the_destinations_are_the_same_in_every_state_the_viewer_can_be_in():
    """Arrow determinism, pinned against the four states that have each
    broken the arrows at least once: bytes arriving split, a book cursor
    active, the `/` search line open, and a real Esc just before.

    In all of them the SAME sequence must land on the same pages, because
    the guard hands arrows to the page map before any state is consulted.
    """
    import os
    import time

    from memehound import ui
    from memehound.app import (ESC_HOLD_SECONDS, _TopKeyboard,
                               _book_cursor_after_key, _is_arrow,
                               _top_page_after_key)

    def trip(keys, start="trade"):
        page, seen = start, []
        for key in keys:
            page, _q = _top_page_after_key(page, key)
            seen.append(ui.page_number(page))
        return seen

    right, left, up = "\x1b[C", "\x1b[D", "\x1b[A"
    # the owner's sequence: ←, →, ← again, ↑
    sequence = [left, right, left, up]
    expected = [2, 7, 2, 1]

    # 1. the plain trip, from page 1
    assert trip(sequence) == expected

    # 2. the same trip with every arrow delivered a byte at a time, a full
    #    poll apart — the split that used to turn ← into 'D' (page 4)
    r, w = os.pipe()
    try:
        kb = _TopKeyboard()
        kb.fd = r
        page, seen = "trade", []
        for arrow in sequence:
            got = ""
            for byte in arrow.encode():
                os.write(w, bytes([byte]))
                got = kb.read_key()
            assert got == arrow, (arrow, got)
            page, _q = _top_page_after_key(page, got)
            seen.append(ui.page_number(page))
        assert seen == expected

        # 4. a lone Esc first: it arrives as Esc after the hold, and the
        #    arrows behind it land on exactly the same pages
        os.write(w, b"\x1b")
        assert kb.read_key() == ""
        time.sleep(ESC_HOLD_SECONDS + 0.02)
        assert kb.read_key() == "\x1b"
        assert not _is_arrow("\x1b")
        assert _top_page_after_key("trade", "\x1b") == ("trade", False)
        page, seen = "trade", []
        for arrow in sequence:
            os.write(w, arrow.encode())
            page, _q = _top_page_after_key(page, kb.read_key())
            seen.append(ui.page_number(page))
        assert seen == expected
    finally:
        os.close(r)
        os.close(w)

    # 3. a book cursor is active: the arrow never reaches the cursor, and
    #    a fixed destination does not care where the cursor sits — starting
    #    from the far end of the row gives the identical page numbers
    for arrow in sequence:
        assert _book_cursor_after_key(7, arrow, 40) is None, arrow
    assert trip(sequence, start="bags") == expected
    assert trip(sequence, start="flow") == expected

    # 5. the `/` search line is open: its branch drops every key that is
    #    not printable, so an arrow that ever reached it would vanish.
    #    That is why the guard runs first — pinned here as the reason.
    for arrow in sequence:
        assert len(arrow) > 1 and not arrow.isprintable(), arrow


def test_watch_trade_action_keys_parse_buy_and_fractional_sells():
    from memehound.app import _watch_trade_action_after_key

    assert _watch_trade_action_after_key("trade", False, "b") == (
        ("buy", None, ""), False, True)
    assert _watch_trade_action_after_key("trade", False, "s") == (
        None, True, True)
    assert _watch_trade_action_after_key("trade", True, "1") == (
        ("sell", 0.25, "25"), False, True)
    assert _watch_trade_action_after_key("trade", True, "2") == (
        ("sell", 0.50, "50"), False, True)
    assert _watch_trade_action_after_key("trade", True, "3") == (
        ("sell", 1.0, "100"), False, True)
    assert _watch_trade_action_after_key("trade", True, "a") == (
        ("sell", 1.0, "ALL"), False, True)
    assert _watch_trade_action_after_key("intel", False, "b") == (
        None, False, False)


def test_manual_buy_top_uses_best_radar_token_in_paper_mode(cfg):
    import asyncio
    from memehound.app import App

    opened = []

    class Trader:
        executor = None
        positions = {}

        async def open(self, tok, sol, reason, leader, sol_price):
            opened.append((tok.mint, sol, reason, leader, sol_price))
            self.positions[tok.mint] = object()

    app = App.__new__(App)
    app.cfg = cfg
    app.trader = Trader()
    app.ranked = [
        Token(mint="M1", symbol="FIRST", price_usd=0.01),
        Token(mint="M2", symbol="SECOND", price_usd=0.02),
    ]
    app.sol = 101.0
    app.log = lambda *_: None
    app._sync_pool_subs = lambda: None

    assert asyncio.run(app.manual_buy_top())
    assert opened == [("M1", cfg.copy.base_sol, "manual-ui", "", 101.0)]


def test_manual_sell_selected_position_uses_requested_fraction(cfg):
    import asyncio
    from memehound.app import App

    closed = []

    class Trader:
        executor = None
        positions = {
            "M1": Position(mint="M1", symbol="FIRST", entry_price=1.0,
                           qty=10.0, sol_in=0.1, usd_in=10.0,
                           opened=0.0, reason="manual-ui"),
        }

        async def close(self, mint, price, why, sol_price, fraction,
                        force=False):
            closed.append((mint, price, why, sol_price, fraction, force))
            return True

    app = App.__new__(App)
    app.cfg = cfg
    app.trader = Trader()
    app.prices = {"M1": 1.25}
    app.sol = 102.0
    app.position_cursor = 0
    app.log = lambda *_: None
    app._sync_pool_subs = lambda: None

    assert asyncio.run(app.manual_sell_selected(0.25, "25"))
    assert closed == [("M1", 1.25, "manual-25", 102.0, 0.25, False)]


def test_manual_sell_mint_uses_command_mint_instead_of_cursor(cfg):
    import asyncio
    from memehound.app import App

    closed = []

    class Trader:
        executor = None
        positions = {
            "M1": Position(mint="M1", symbol="FIRST", entry_price=1.0,
                           qty=10.0, sol_in=0.1, usd_in=10.0,
                           opened=0.0, reason="manual-ui"),
            "M2": Position(mint="M2", symbol="SECOND", entry_price=2.0,
                           qty=10.0, sol_in=0.1, usd_in=10.0,
                           opened=0.0, reason="manual-ui"),
        }

        async def close(self, mint, price, why, sol_price, fraction,
                        force=False):
            closed.append((mint, price, why, sol_price, fraction, force))
            return True

    app = App.__new__(App)
    app.cfg = cfg
    app.trader = Trader()
    app.prices = {"M1": 1.25, "M2": 2.25}
    app.sol = 102.0
    app.position_cursor = 0
    app.log = lambda *_: None
    app._sync_pool_subs = lambda: None

    assert asyncio.run(app.manual_sell_mint("M2", 0.5, "50"))
    assert closed == [("M2", 2.25, "manual-50", 102.0, 0.5, False)]


def test_position_cursor_uses_live_pnl_order(cfg):
    from memehound.app import App

    class Trader:
        positions = {
            "LOW": Position(mint="LOW", symbol="LOW", entry_price=1.0,
                            qty=10.0, sol_in=0.1, usd_in=10.0,
                            opened=0.0, reason="manual-ui"),
            "HIGH": Position(mint="HIGH", symbol="HIGH", entry_price=1.0,
                             qty=10.0, sol_in=0.1, usd_in=10.0,
                             opened=0.0, reason="manual-ui"),
            "MID": Position(mint="MID", symbol="MID", entry_price=1.0,
                            qty=10.0, sol_in=0.1, usd_in=10.0,
                            opened=0.0, reason="manual-ui"),
        }

    app = App.__new__(App)
    app.trader = Trader()
    app.prices = {"LOW": 1.05, "HIGH": 1.80, "MID": 1.30}
    app.position_cursor = 0
    app.position_scroll = 0

    assert app.selected_position_mint() == "HIGH"
    app.move_position_cursor(1)
    assert app.selected_position_mint() == "MID"


def test_top_dashboard_refreshes_at_ten_fps():
    from memehound.app import TOP_REFRESH_PER_SECOND

    assert TOP_REFRESH_PER_SECOND == 10


def test_top_intel_reads_deeper_log_tail_for_sparse_memehound_events():
    from memehound.app import _top_tail_line_count

    assert _top_tail_line_count("trade", 0, 0) == 40
    assert _top_tail_line_count("intel", 0, 0) == 40
    assert _top_tail_line_count("flow", 0, 0) >= 5000
    assert _top_tail_line_count("flow", 10, 20) > _top_tail_line_count(
        "flow", 0, 0)


def test_top_feed_scroll_keys_leave_arrow_navigation_to_page_router():
    from memehound.app import _top_feed_scroll_after_key

    assert _top_feed_scroll_after_key("intel", 2, "\x1b[5~") == (2, False)
    assert _top_feed_scroll_after_key("intel", 12, "\x1b[6~") == (12, False)
    assert _top_feed_scroll_after_key("flow", 0, "\x1b[A") == (0, False)
    assert _top_feed_scroll_after_key("flow", 2, "\x1b[5~") == (12, True)
    assert _top_feed_scroll_after_key("flow", 12, "\x1b[6~") == (2, True)
    assert _top_feed_scroll_after_key("trade", 0, "\x1b[A") == (0, False)


def test_top_feed_scroll_accepts_mouse_wheel_on_scrollable_tape_pages():
    from memehound.app import _mouse_wheel_delta, _top_feed_scroll_after_key

    assert _mouse_wheel_delta("\x1b[<64;20;10M") == 1
    assert _mouse_wheel_delta("\x1b[<65;20;10M") == -1
    assert _mouse_wheel_delta("\x1b[<0;20;10M") is None
    assert _top_feed_scroll_after_key("intel", 0, "\x1b[<64;20;10M") == (0, False)
    assert _top_feed_scroll_after_key("flow", 0, "\x1b[<64;20;10M") == (1, True)
    assert _top_feed_scroll_after_key("flow", 4, "\x1b[<65;20;10M") == (3, True)
    assert _top_feed_scroll_after_key("trade", 0, "\x1b[<64;20;10M") == (0, False)


def test_trade_mouse_clicks_select_position_and_buttons():
    from memehound.app import _mouse_click_event, _trade_mouse_action_after_key

    assert _mouse_click_event("\x1b[<0;120;21M") == (120, 21)
    assert _mouse_click_event("\x1b[<0;120;21m") is None
    assert _mouse_click_event("\x1b[<64;120;21M") is None

    assert _trade_mouse_action_after_key(
        "trade", "\x1b[<0;118;21M", 160, 36, 2) == (
            ("buy", None, ""), True)
    assert _trade_mouse_action_after_key(
        "trade", "\x1b[<0;132;21M", 160, 36, 2) == (
            ("sell", 0.25, "25"), True)
    assert _trade_mouse_action_after_key(
        "trade", "\x1b[<0;140;21M", 160, 36, 2) == (
            ("sell", 0.50, "50"), True)
    assert _trade_mouse_action_after_key(
        "trade", "\x1b[<0;148;21M", 160, 36, 2) == (
            ("sell", 1.0, "100"), True)
    assert _trade_mouse_action_after_key(
        "trade", "\x1b[<0;156;21M", 160, 36, 2) == (
            ("sell", 1.0, "ALL"), True)
    assert _trade_mouse_action_after_key(
        "trade", "\x1b[<0;10;25M", 160, 36, 2) == (
            ("select", 0, ""), True)
    assert _trade_mouse_action_after_key(
        "trade", "\x1b[<0;10;26M", 160, 36, 8,
        position_scroll=4) == (
            ("select", 5, ""), True)
    assert _trade_mouse_action_after_key(
        "trade", "\x1b[<0;10;26M", 160, 36, 2) == (
            ("select", 1, ""), True)
    assert _trade_mouse_action_after_key(
        "intel", "\x1b[<0;118;21M", 160, 36, 2) == (None, False)


def test_trade_mouse_clicks_match_rendered_controls_across_widths():
    from memehound.app import _trade_mouse_action_after_key

    class Shadow:
        def recent_hit_rate(self):
            return (0.5, 1)

    class Trader:
        conv_scores = {f"M{i}": 80 for i in range(5)}
        positions = {}
        closed = []
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "open_banked_usd": 0.0,
                "open_total_usd": 0.0,
                "total_pnl_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 1.0,
                "open": 5,
                "closed": 0,
                "shadow": {},
            }

    prices = {}
    for i in range(5):
        mint = f"M{i}"
        Trader.positions[mint] = Position(
            mint=mint, symbol=f"TOK{i}", entry_price=1.0, qty=10.0,
            sol_in=0.1, usd_in=10.0, opened=0.0, reason="copy:leader")
        prices[mint] = 1.0 + i / 10

    expected = {
        "[BUY]": ("buy", None, ""),
        "[25]": ("sell", 0.25, "25"),
        "[50]": ("sell", 0.5, "50"),
        "[100]": ("sell", 1.0, "100"),
        "[ALL]": ("sell", 1.0, "ALL"),
    }
    for width in (100, 160):
        console = Console(record=True, width=width, height=25)
        console.print(ui.build(
            console, mode=None, daemon=True, ws_live=None, pushes=0,
            sol=1, scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[],
            trader=Trader(), prices=prices, feed=[], n_wallets=0,
            breaker="", attach_mode=True, page="trade"))
        lines = console.export_text().splitlines()
        for label, action in expected.items():
            y, x = next(
                (row, line.index(label) + 1)
                for row, line in enumerate(lines, 1)
                if label in line)
            key = f"\x1b[<0;{x};{y}M"
            assert _trade_mouse_action_after_key(
                "trade", key, width, 25, 5) == (action, True)


def test_trade_mouse_clicks_match_rendered_position_rows_narrow_width():
    from memehound.app import _trade_mouse_action_after_key

    class Shadow:
        def recent_hit_rate(self):
            return (0.5, 1)

    class Trader:
        conv_scores = {f"M{i}": 80 for i in range(5)}
        positions = {}
        closed = []
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "open_banked_usd": 0.0,
                "open_total_usd": 0.0,
                "total_pnl_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 1.0,
                "open": 5,
                "closed": 0,
                "shadow": {},
            }

    prices = {}
    for i in range(5):
        mint = f"M{i}"
        Trader.positions[mint] = Position(
            mint=mint, symbol=f"TOK{i}", entry_price=1.0, qty=10.0,
            sol_in=0.1, usd_in=10.0, opened=0.0, reason="copy:leader")
        prices[mint] = 1.0 + i / 10

    console = Console(record=True, width=100, height=25)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=1, scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[],
        trader=Trader(), prices=prices, feed=[], n_wallets=0,
        breaker="", attach_mode=True, page="trade"))
    lines = console.export_text().splitlines()
    y, x = next(
        (row, line.index(">TOK4") + 1)
        for row, line in enumerate(lines, 1)
        if ">TOK4" in line)
    key = f"\x1b[<0;{x};{y}M"

    assert _trade_mouse_action_after_key("trade", key, 100, 25, 5) == (
        ("select", 0, ""), True)


def test_top_trade_button_commands_target_selected_mint():
    from memehound.app import _ui_command_for_trade_action

    assert _ui_command_for_trade_action(
        ("buy", None, ""), selected_mint="M1") == {"kind": "buy"}
    assert _ui_command_for_trade_action(
        ("sell", 0.25, "25"), selected_mint="M2") == {
            "kind": "sell", "mint": "M2", "fraction": 0.25, "label": "25"}
    assert _ui_command_for_trade_action(
        ("sell", 0.25, "25"), selected_mint=None) is None
    assert _ui_command_for_trade_action(
        ("select", 0, ""), selected_mint="M1") is None


def test_ui_command_file_reads_only_new_valid_commands(tmp_path):
    import os
    from memehound.app import (UI_COMMANDS_FILE, _read_ui_commands_since,
                               append_ui_command)

    path = tmp_path / UI_COMMANDS_FILE
    append_ui_command(str(tmp_path), {"kind": "buy"}, now=100.0)
    old_offset = os.path.getsize(path)
    append_ui_command(str(tmp_path), {
        "kind": "sell", "mint": "M2", "fraction": 0.5, "label": "50",
    }, now=101.0)
    with open(path, "a", encoding="utf-8") as f:
        f.write("not-json\n")
        f.write('{"kind":"sell","mint":"","fraction":0.25,"label":"25"}\n')

    new_offset, commands = _read_ui_commands_since(str(path), old_offset)

    assert new_offset > old_offset
    assert len(commands) == 1
    assert commands[0]["kind"] == "sell"
    assert commands[0]["mint"] == "M2"
    assert commands[0]["fraction"] == 0.5
    assert commands[0]["label"] == "50"


def test_flow_mouse_wheel_scrolls_each_long_panel_independently():
    from memehound.app import _top_flow_scrolls_after_key

    scrolls = (0, 0, 0, 0)
    assert _top_flow_scrolls_after_key(
        "intel", scrolls, "\x1b[<64;20;8M", 120, 40) == (scrolls, False)
    assert _top_flow_scrolls_after_key(
        "flow", scrolls, "\x1b[<64;20;8M", 120, 40) == ((1, 0, 0, 0), True)
    assert _top_flow_scrolls_after_key(
        "flow", scrolls, "\x1b[<64;95;8M", 120, 40) == ((0, 1, 0, 0), True)
    assert _top_flow_scrolls_after_key(
        "flow", scrolls, "\x1b[<64;20;30M", 120, 40) == ((0, 0, 1, 0), True)
    assert _top_flow_scrolls_after_key(
        "flow", scrolls, "\x1b[<64;95;30M", 120, 40) == ((0, 0, 0, 1), True)
    assert _top_flow_scrolls_after_key(
        "flow", (2, 3, 4, 5), "\x1b[<65;95;30M", 120, 40) == (
            (2, 3, 4, 4), True)


def test_top_intel_keyboard_arrows_do_not_steal_page_navigation():
    from memehound.app import _top_flow_scrolls_after_key

    assert _top_flow_scrolls_after_key(
        "intel", (0, 1, 2, 3), "\x1b[A", 120, 40) == ((0, 1, 2, 3), False)
    assert _top_flow_scrolls_after_key(
        "intel", (1, 2, 3, 4), "\x1b[B", 120, 40) == ((1, 2, 3, 4), False)
    assert _top_flow_scrolls_after_key(
        "flow", (1, 2, 3, 4), "\x1b[A", 120, 40) == ((1, 2, 3, 4), False)


def test_mouse_reporting_helper_writes_terminal_modes():
    import io

    from memehound.app import _set_mouse_reporting

    out = io.StringIO()

    _set_mouse_reporting(out, True)
    _set_mouse_reporting(out, False)

    assert "\x1b[?1007s" in out.getvalue()
    assert "\x1b[?1007l" in out.getvalue()
    assert "\x1b[?1007r" in out.getvalue()
    assert "\x1b[?1006h" in out.getvalue()
    assert "\x1b[?1006l" in out.getvalue()


def test_top_keyboard_mouse_reporting_uses_original_stdout(monkeypatch):
    import io
    import sys

    import memehound.app as app_mod

    class TtyOut(io.StringIO):
        def isatty(self):
            return True

    original = TtyOut()
    redirected = TtyOut()
    monkeypatch.setattr(sys, "stdout", original)

    keys = app_mod._TopKeyboard(stream=io.StringIO())
    with keys:
        monkeypatch.setattr(sys, "stdout", redirected)
        keys.enable_mouse()
    assert "\x1b[?1006h" in original.getvalue()
    assert "\x1b[?1006h" not in redirected.getvalue()
    assert "\x1b[?1006l" in original.getvalue()
    assert "\x1b[?1006l" not in redirected.getvalue()


def test_diag_page_key_and_label():
    assert ui.page_key("2") == "positions"
    assert ui.page_key("positions") == "positions"
    assert ui.page_key("p") == "positions"
    assert ui.page_label("positions") == "page 2/8 positions"
    assert ui.page_key("8") == "flow"
    assert ui.page_key("flow") == "flow"
    assert ui.page_key("feed") == "flow"
    assert ui.page_key("f") == "flow"
    assert ui.page_label("flow") == "page 8/8 flow"
    assert ui.page_key("7") == "bags"
    assert ui.page_key("bags") == "bags"
    assert ui.page_key("tails") == "bags"
    assert ui.page_key("g") == "bags"
    assert ui.page_label("bags") == "page 7/8 bags"
    assert ui.page_key("4") == "diag"
    assert ui.page_key("diag") == "diag"
    assert ui.page_key("diagnostics") == "diag"
    assert ui.page_label("diag") == "page 4/8 diag"


def test_gmgn_cell_summarizes_relevant_signals():
    tok = Token(mint="M", symbol="GM", sources={"gmgn-trending-5m"},
                gmgn_smart_degen_count=3, gmgn_renowned_count=1,
                gmgn_hot_level=2, gmgn_signal_types={12, 7},
                gmgn_kline_trend_pct=18.4)

    full = ui.gmgn_cell(tok).plain
    compact = ui.gmgn_cell(tok, compact=True).plain

    assert "SM3" in full
    assert "K1" in full
    assert "sig:" not in full
    assert "K+18%" not in full
    assert "G3/1" in compact


def test_gmgn_cell_prioritizes_actual_buy_flow():
    tok = Token(mint="M", symbol="FLOW", sources={"gmgn-smartmoney"},
                gmgn_smart_buyers=2, gmgn_smart_buy_count=3,
                gmgn_smart_buy_usd=3500,
                gmgn_kol_buyers=1, gmgn_kol_buy_usd=750,
                gmgn_hot_level=5, gmgn_signal_types={12})

    full = ui.gmgn_cell(tok).plain

    assert "SM2 $3.5k" in full
    assert "K1 $750" in full
    assert "H5" not in full
    assert "sig:" not in full


def test_radar_table_shows_trade_windows_without_gmgn_noise():
    tok = Token(mint="M", symbol="FLOW", score=82, safety=90, momentum=70,
                liquidity_usd=45_000, fdv=1_250_000,
                market_cap_usd=1_200_000, vol_m5=12_000,
                chg_m5=5.0,
                chg_m30=18.0, chg_h1=44.0, gmgn_smart_buyers=2,
                gmgn_smart_buy_usd=3500, sources={"gmgn-smartmoney"})
    console = Console(record=True, width=160)

    console.print(ui.radar_table([tok], wide=True, max_rows=1))
    out = console.export_text()

    assert "5m" in out
    assert "30m" in out
    assert "1h" in out
    assert "mcap" in out
    assert "1.2M" in out


def test_radar_table_spaces_smart_buyer_badge():
    tok = Token(mint="M", symbol="BRAIN", score=82, safety=90, momentum=70,
                liquidity_usd=45_000, market_cap_usd=1_200_000,
                vol_m5=12_000, chg_m5=5.0, chg_m30=18.0, chg_h1=44.0,
                smart_buyers={"W1", "W2", "W3"})
    console = Console(record=True, width=160)

    # no width hint: squeezed-wide keeps the compact badge on the token
    console.print(ui.radar_table([tok], wide=True, max_rows=1))
    out = console.export_text()

    assert "BRAIN 🧠3" in out
    assert "gmgn flow" not in out
    assert "SM2" not in out

    # true wide (>= SMART_COL_AT): words column, no glyph at all
    console = Console(record=True, width=160)
    console.print(ui.radar_table([tok], wide=True, max_rows=1, width=160))
    out = console.export_text()

    assert "smart 3" in out
    assert "🧠" not in out


def test_radar_table_keeps_smart_badge_count_for_long_token_name():
    tok = Token(mint="M", symbol="BULLIONAIRE", score=82, safety=90,
                momentum=70, liquidity_usd=45_000,
                market_cap_usd=1_200_000, vol_m5=12_000,
                chg_m5=5.0, chg_m30=18.0, chg_h1=44.0,
                smart_buyers={"W1"})
    console = Console(record=True, width=128)

    console.print(ui.radar_table([tok], wide=False, max_rows=1))
    out = console.export_text()

    assert "🧠1" in out
    assert "🧠…" not in out


def test_radar_table_restores_per_token_sparkline_graph():
    tok = Token(mint="M", symbol="FLOW", score=82, trend=4.0,
                spark="▁▂▃▄▅▆▇█", chg_m5=5.0,
                chg_m30=18.0, chg_h1=44.0, liquidity_usd=45_000,
                market_cap_usd=1_200_000, vol_m5=12_000)
    console = Console(record=True, width=160)

    console.print(ui.radar_table([tok], wide=True, max_rows=1))
    out = console.export_text()

    assert "spark" in out
    assert "▃▄▅▆▇█↗" in out
    assert "●" in out


def test_trade_feed_lines_keep_only_buys_and_sells():
    lines = [
        "00:01:00 📡 scan #1: 10 on radar",
        "00:01:01 🚀 launch: DOG… dev buy 1.00 SOL",
        "00:01:02 👁 WALLET… BUY DOG 1.00 SOL",
        "00:01:03 🟩 PAPER BUY DOG 0.100 SOL",
        "00:01:04 🟥 PAPER SELL DOG 100% @ $0.1",
        "00:01:05 👁 WALLET… SELL DOG 1.00 SOL",
        "00:01:06 💀 veto DOG…: dev sold",
    ]

    out = ui.trade_feed_lines(lines)

    assert out == lines[2:6]


def test_trade_feed_lines_split_memehound_and_smart_wallets():
    lines = [
        "00:01:00 📡 scan #1: 10 on radar",
        "00:01:01 👁 WALLET… BUY DOG 1.00 SOL",
        "00:01:02 🟩 PAPER BUY DOG 0.100 SOL",
        "00:01:03 🟥 PAPER SELL DOG 100% @ $0.1",
        "00:01:04 👁 WALLET… SELL DOG 1.00 SOL",
        "00:01:05 🟩 LIVE BUY CAT 0.050 SOL",
        "00:01:06 💀 veto DOG…: dev sold",
    ]

    assert ui.memehound_trade_lines(lines) == [lines[2], lines[3], lines[5]]
    assert ui.smart_wallet_trade_lines(lines) == [lines[1], lines[4]]


def test_compact_memehound_trade_lines_remove_redundant_mode_word():
    lines = [
        "00:01:02 🟩 PAPER BUY DOG 0.100 SOL",
        "00:01:03 🟥 PAPER SELL DOG 100% @ $0.1",
        "00:01:04 🟩 LIVE BUY CAT 0.050 SOL",
    ]

    assert ui.compact_memehound_trade_lines(lines) == [
        "00:01:02 🟩 DOG buy 0.100",
        "00:01:03 🟥 DOG sell100",
        "00:01:04 🟩 CAT buy 0.050",
    ]


def test_compact_memehound_trade_lines_summarize_price_heavy_rows():
    lines = [
        "14:42:12 🟩 PAPER BUY Soba 0.140 SOL @ $0.00007377 (copy:6rgFNk)",
        "14:43:15 🟥 PAPER SELL Soba 50% @ $0.00017575 (+138%, take-profit-half) pnl ",
        "15:01:19 🟥 PAPER SELL CUBE 100% @ $0.00001152 (-80%, stop-loss) pnl $-8.03",
    ]

    assert ui.compact_memehound_trade_lines(lines) == [
        "14:42:12 🟩 Soba buy 0.140",
        "14:43:15 🟥 Soba sell50 +138 profit",
        "15:01:19 🟥 CUBE sell100 -80 stop $-8.03",
    ]


def test_compact_memehound_trade_lines_remain_feed_panel_rows():
    lines = [
        "00:01:02 🟩 PAPER BUY DOG 0.100 SOL",
        "00:01:03 🟥 PAPER SELL DOG 100% @ $0.1",
    ]

    txt = ui.feed_panel(ui.compact_memehound_trade_lines(lines), 2, 80).plain

    rendered = txt.splitlines()
    assert "00:01:02" in rendered[0]
    assert "🟩 DOG buy 0.100" in rendered[0]
    assert "00:01:03" in rendered[1]
    assert "🟥 DOG sell100" in rendered[1]


def test_memehound_tape_panel_uses_readable_buy_sell_columns():
    lines = [
        "14:42:12 🟩 PAPER BUY Soba 0.140 SOL @ $0.00007377 (copy:6rgFNk)",
        "14:43:15 🟥 PAPER SELL Soba 50% @ $0.00017575 (+138%, take-profit-half) pnl ",
        "15:01:19 🟥 PAPER SELL CUBE 100% @ $0.00001152 (-80%, stop-loss) pnl $-8.03",
    ]
    console = Console(record=True, width=92)

    console.print(ui.memehound_tape_panel(lines, max_rows=4, scroll=0))
    out = console.export_text()

    assert "time" in out and "side" in out and "token" in out
    assert "size" in out and "px" in out and "move" in out
    assert "why" in out and "pnl" in out
    assert "BUY" in out and "SELL" in out
    assert "Soba" in out and "CUBE" in out
    assert "0.140" in out and "50%" in out and "100%" in out
    assert "0.0₄7377" in out
    assert "+138%" in out and "profit" in out
    assert "-80%" in out and "stop" in out and "$-8.03" in out


def test_memehound_tape_buy_rows_leave_move_blank():
    lines = [
        "15:19:53 🟩 PAPER BUY SAPIJIJU 0.123 SOL @ $0.00020239 (copy:HwoUch)",
    ]
    console = Console(record=True, width=120)

    console.print(ui.memehound_tape_panel(lines, max_rows=1, scroll=0))
    out = console.export_text()

    assert "copy:HwoUch" in out
    assert "·   copy:HwoUch" not in out


def test_memehound_tape_backfills_blank_pnl_from_close_ledger():
    lines = [
        "16:51:00 🟥 PAPER SELL SENDIT 50% @ $0.00005548 (+107%, take-profit-half) pnl ",
    ]
    ledger_closes = [{
        "kind": "close",
        "symbol": "SENDIT",
        "fraction": 0.5,
        "price": 5.5479204796113494e-05,
        "pnl_usd": 4.73,
        "reason": "take-profit-half",
    }]

    rows = ui.memehound_tape_rows(lines, ledger_closes=ledger_closes)
    console = Console(record=True, width=92)
    console.print(ui.memehound_tape_panel(
        lines, max_rows=2, scroll=0, ledger_closes=ledger_closes))
    out = console.export_text()

    assert rows[0]["move"] == "+107%"
    assert rows[0]["pnl"] == "$+4.73"
    assert "+107%" in out
    assert "$+4.73" in out


def test_flow_page_memehound_tape_uses_ledger_pnl_backfill():
    class Shadow:
        marks = []

        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = []
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 0.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    feed = [
        "16:51:00 🟥 PAPER SELL SENDIT 50% @ $0.00005548 (+107%, take-profit-half) pnl ",
    ]
    ledger_closes = [{
        "kind": "close",
        "symbol": "SENDIT",
        "fraction": 0.5,
        "price": 5.5479204796113494e-05,
        "pnl_usd": 4.73,
        "reason": "take-profit-half",
    }]
    console = Console(record=True, width=180, height=36)

    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[],
        trader=Trader(), prices={}, feed=feed, n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="flow", ledger_closes=ledger_closes))
    out = console.export_text()

    assert "SENDIT" in out
    assert "+107%" in out
    assert "$+4.73" in out


def test_feed_panel_scroll_offset_shows_older_rows():
    lines = [f"00:00:0{i} 🟩 PAPER BUY DOG{i} 0.1 SOL" for i in range(6)]

    latest = ui.feed_panel(lines, max_rows=3, width=80).plain
    older = ui.feed_panel(lines, max_rows=3, width=80, scroll=2).plain

    assert "DOG5" in latest and "DOG2" not in latest
    assert "DOG1" in older and "DOG3" in older
    assert "DOG5" not in older


def test_feed_panel_preserves_detail_when_width_allows():
    long_line = (
        "00:01:00 🚀 launch: COMPUTATIONAL_SUPERCYCLE dev buy 11.85 SOL "
        "(watching 309)"
    )

    out = ui.feed_panel(
        [long_line],
        max_rows=1,
        width=ui.cell_len(long_line),
    ).plain

    assert "COMPUTATIONAL_SUPERCYCLE" in out
    assert "(watching 309)" in out
    assert "…" not in out


def test_spark_trace_keeps_classic_tiny_sparkline():
    assert ui.spark_trace("▁▂▃▄▅▆▇█") == "▃▄▅▆▇█"
    assert ui.spark_trace("█▇▆▅▄▃▂▁") == "▆▅▄▃▂▁"
    assert ui.spark_trace("x▄x▄x▄x▄") == "▄▄▄▄"


def test_intel_table_shows_gmgn_context_and_trade_windows():
    tok = Token(mint="M", symbol="FLOW", score=82, fdv=1_250_000,
                market_cap_usd=1_200_000,
                chg_m5=5.0,
                chg_m30=18.0, chg_h1=44.0, gmgn_smart_buyers=2,
                gmgn_smart_buy_usd=3500, gmgn_renowned_count=1,
                gmgn_hot_level=3, gmgn_signal_types={12},
                sources={"gmgn-smartmoney", "gmgn-hot"})
    console = Console(record=True, width=180)

    console.print(ui.intel_table([tok], wide=True, max_rows=1))
    out = console.export_text()

    assert "gmgn flow" in out
    assert "mcap" in out
    assert "1.2M" in out
    assert "30m" in out
    assert "SM2 $3.5k" in out
    assert "K1" in out
    assert "H3" in out


def test_intel_table_keeps_compact_values_readable_at_dashboard_width():
    tok = Token(mint="M", symbol="Miku", score=96.7,
                market_cap_usd=146_074, fdv=146_074,
                chg_m5=8.57, chg_m30=464.8, chg_h1=341.0,
                gmgn_smart_buyers=2, gmgn_kol_buyers=1,
                gmgn_smart_buy_usd=119.18, gmgn_kol_buy_usd=159.26,
                gmgn_smart_degen_count=5, gmgn_renowned_count=2,
                gmgn_holder_count=1079, gmgn_hot_level=3,
                gmgn_signal_types={11, 12, 13})
    tok.sources = {"gmgn-smartmoney", "gmgn-kol", "gmgn-signal"}
    rug = Token(mint="R", symbol="LongTokenName", score=71.2,
                market_cap_usd=0.0, fdv=4_700_000,
                chg_m5=24.0, chg_m30=None, chg_h1=33.0,
                gmgn_signal_types={12, 13}, gmgn_hot_level=2,
                gmgn_holder_count=386, rug_score=62)
    visits = Token(mint="V", symbol="Visits", score=83.1,
                   market_cap_usd=0.0, fdv=5_100_000_000,
                   chg_m5=19.0, chg_m30=None, chg_h1=25095.0,
                   gmgn_smart_buyers=3, gmgn_smart_buy_usd=230,
                   gmgn_kol_buyers=1, gmgn_kol_buy_usd=1200,
                   gmgn_signal_types={7, 11},
                   gmgn_visiting_count=114, rug_score=61)

    console = Console(record=True, width=84)
    console.print(ui.intel_table([tok, rug, visits], wide=False, max_rows=3))
    out = console.export_text()

    assert "…" not in out
    assert "146.1k" in out
    assert "+9/+465/+341" in out
    assert "S2:119 K1:159" in out
    assert "S5/K2 H1.1k" in out
    assert "H3 CTO/SM" in out
    assert "fdv 4.7M" in out
    assert "H2 SM/CALL" in out
    assert "S3:230 K1:1k" in out
    assert "V114 ATH/CTO" in out
    assert "rug62" in out
    assert "rug61" in out


def test_ops_page_replaces_intel_table_at_wide_width():
    class Shadow:
        def recent_hit_rate(self):
            return (0.33, 12)

    class Trader:
        positions = {}
        closed = []
        equity = []
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 0.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    tok = Token(mint="V", symbol="AEONN", score=95.0,
                market_cap_usd=92_700, fdv=92_700,
                chg_m5=15.0, chg_m30=80.0, chg_h1=78.0,
                gmgn_smart_buyers=3, gmgn_smart_buy_usd=230,
                gmgn_kol_buyers=1, gmgn_kol_buy_usd=1200,
                gmgn_smart_degen_count=12, gmgn_renowned_count=2,
                gmgn_holder_count=521, gmgn_signal_types={7, 11},
                gmgn_visiting_count=103,
                sources={"gmgn-hot", "gmgn-kol", "gmgn-signal",
                         "gmgn-smartmoney"})

    console = Console(record=True, width=196, height=40)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=7.0, scan_age=35.0, tokens=[tok],
        trader=Trader(), prices={}, feed=[], n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="3"))
    out = console.export_text()
    # page 2 is now the ops view (positions + launches + happenings), not the
    # old intelligence table which merely duplicated page 1's radar signals.
    assert "page 3/8 ops" in out
    assert "GROWTH BOARD" in out
    assert "TRADE LEDGER" not in out
    assert "HAPPENINGS" not in out
    assert "INTELLIGENCE" not in out


def test_mcap_column_does_not_fallback_to_fdv():
    tok = Token(mint="M", symbol="VIRT", score=82, fdv=8_524_338_020,
                market_cap_usd=0.0, liquidity_usd=167_000,
                vol_m5=80_000)
    console = Console(record=True, width=160)

    console.print(ui.radar_table([tok], wide=True, max_rows=1))
    out = console.export_text()

    assert "fdv 8.5B" in out


def test_window_change_pct_requires_full_window():
    now = 10_000.0

    assert window_change_pct([(now - 1800, 1.0), (now, 1.5)], 30) == 50.0
    assert window_change_pct([(now - 2000, 1.0), (now, 1.5)], 30) == 50.0
    assert window_change_pct([(now - 600, 1.0), (now, 1.5)], 30) is None
    assert window_change_pct([(100.0, 1.0), (7300.0, 2.0)], 30) is None


def test_note_price_sample_updates_30m_from_runtime_history():
    hist = {}
    tok = Token(mint="M", symbol="FLOW", price_usd=1.0)

    note_price_sample(hist, tok, 10_000.0)
    assert tok.chg_m30 is None

    tok.price_usd = 1.4
    note_price_sample(hist, tok, 11_800.0)
    assert tok.chg_m30 == 40.0


def test_build_renders_trade_and_intel_pages():
    from memehound.diagnostics import DiagnosticRow, DiagnosticSnapshot

    class Shadow:
        marks = []

        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = []
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": -50.0,
                "unrealized_usd": -15.0,
                "day_realized_usd": -3.25,
                "overall_spent_sol": 1.2345,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    tok = Token(mint="M", symbol="FLOW", score=82, chg_m5=5.0,
                chg_m30=18.0, chg_h1=44.0, gmgn_smart_buyers=2,
                gmgn_smart_buy_usd=3500, sources={"gmgn-smartmoney"})

    trade_console = Console(record=True, width=160, height=36)
    trade_console.print(ui.build(
        trade_console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[tok],
        trader=Trader(), prices={}, feed=[], n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="trade"))
    trade = trade_console.export_text()

    intel_console = Console(record=True, width=160, height=36)
    intel_console.print(ui.build(
        intel_console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[tok],
        trader=Trader(), prices={}, feed=[], n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="3"))
    intel = intel_console.export_text()

    diag_console = Console(record=True, width=160, height=36)
    diag_console.print(ui.build(
        diag_console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[tok],
        trader=Trader(), prices={}, feed=[], n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="4",
        diagnostics=DiagnosticSnapshot(
            generated_at=10.0,
            rows=[DiagnosticRow("providers", "main rpc", "OK", "slot 123")],
        )))
    diag = diag_console.export_text()

    assert "page 1/8 trade" in trade
    assert "made today -$3.25" in trade      # MONEY strip, the one day number
    assert "day pnl" not in trade            # was the same variable twice
    assert "total pnl $-65.00" in trade
    assert "unrl pnl" not in trade           # strip up/down is the open move
    assert "open net $-15.00" not in trade
    assert "invested" not in trade           # turnover read as money lost
    assert "overall $-65.00" not in trade
    assert "where we are" not in trade
    assert "signals:" not in trade
    assert "5m" in trade and "30m" in trade and "1h" in trade
    assert "gmgn flow" not in trade
    assert "page 3/8 ops" in intel
    assert "GROWTH BOARD" in intel
    assert "TRADE LEDGER" not in intel
    assert "HAPPENINGS" not in intel
    assert "SMART WALLETS" not in intel
    assert "page 4/8 diag" in diag
    assert "DIAGNOSTICS" in diag
    assert "main rpc" in diag


def test_diag_page_replaces_positions_with_api_diagnostic_sections():
    from memehound.diagnostics import DiagnosticRow, DiagnosticSnapshot

    class Shadow:
        marks = []

        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = []
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 0.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    diagnostics = DiagnosticSnapshot(
        generated_at=10.0,
        rows=[
            DiagnosticRow("providers", "main rpc", "OK", "slot 123", 12.0),
            DiagnosticRow("providers", "jupiter sol", "WARN", "no price"),
            DiagnosticRow("runtime", "radar", "OK", "scan #9"),
            DiagnosticRow("data", "sqlite", "OK", "12 events"),
        ],
    )
    console = Console(record=True, width=160, height=36)

    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=9, scan_s=12.0, scan_age=2.0, tokens=[],
        trader=Trader(), prices={}, feed=["00:00:01 📡 scan #9"],
        n_wallets=0, breaker="", attach_mode=True, roster={}, page="4",
        diagnostics=diagnostics))
    out = console.export_text()

    assert "page 4/8 diag" in out
    assert "API" in out
    assert "main rpc" in out
    assert "jupiter sol" in out
    assert "SYSTEM" in out
    assert "radar" in out
    assert "sqlite" in out
    assert "POSITIONS" not in out
    assert "FEED" not in out
    assert "no open positions" not in out


def test_flow_page_trade_panel_shows_trade_events_only():
    class Shadow:
        marks = []

        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = []
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 0.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    feed = [
        "00:01:00 📡 scan #1: 10 on radar",
        "00:01:01 🚀 launch: DOG… dev buy 1.00 SOL",
        "00:01:02 👁 WALLET… BUY DOG 1.00 SOL",
        "00:01:03 🟩 PAPER BUY DOG 0.100 SOL",
        "00:01:04 🟥 PAPER SELL DOG 100% @ $0.1",
        "00:01:05 💀 veto DOG…: dev sold",
    ]
    console = Console(record=True, width=160, height=36)

    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[],
        trader=Trader(), prices={}, feed=feed, n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="flow"))
    out = console.export_text()
    top_row = out[:out.find("MEMEHOUND")]
    feed_text = "\n".join(
        line.split("││", 1)[1]
        for line in top_row.splitlines()
        if "││" in line
    )

    assert "TRADES" in top_row
    assert "PAPER BUY DOG" in feed_text
    assert "PAPER SELL DOG" in feed_text
    assert "WALLET… BUY DOG" in feed_text
    assert "scan #1" not in feed_text
    assert "launch: DOG" not in feed_text
    assert "veto DOG" not in feed_text


def test_ops_page_shows_happenings_not_flow_panels():
    class Shadow:
        marks = []

        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = []
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 0.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    feed = [
        "00:01:00 📡 scan #1: 10 on radar",
        "00:01:01 👁 WALLET… BUY DOG 1.00 SOL",
        "00:01:02 🟩 PAPER BUY DOG 0.100 SOL",
        "00:01:03 🟥 PAPER SELL DOG 100% @ $0.1",
        "00:01:04 👁 WALLET… SELL DOG 1.00 SOL",
    ]
    roster = {
        "BhZ8abcdefghijklmnopLqUk": {
            "label": "scout:B 75% wr, +0.9 SOL, 12 trades",
            "strikes": 0,
        },
        "6rgFxxxxxxxxxxxxxxxxk5RS": {
            "label": "scout:A 60% wr, +8.9 SOL, 5 trades",
            "strikes": 1,
        },
    }
    console = Console(record=True, width=180, height=36)

    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[],
        trader=Trader(), prices={}, feed=feed, n_wallets=0, breaker="",
        attach_mode=True, roster=roster, page="3"))
    out = console.export_text()

    # page 2 is the GROWTH BOARD alone now
    assert "GROWTH BOARD" in out
    assert "HAPPENINGS" not in out
    assert "TRADE LEDGER" not in out
    assert "INTELLIGENCE" not in out
    assert "MEMEHOUND" not in out
    assert "SMART WALLETS" not in out


def test_flow_page_shows_independent_scroll_offsets():
    class Shadow:
        marks = []

        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = []
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 0.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    feed = [
        "00:01:00 👁 WALLET… BUY DOG 1.00 SOL",
        "00:01:01 🟩 PAPER BUY DOG 0.100 SOL",
        "00:01:02 👁 WALLET… SELL DOG 1.00 SOL",
        "00:01:03 🟥 PAPER SELL DOG 100% @ $0.1",
    ]
    console = Console(record=True, width=180, height=36)

    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[],
        trader=Trader(), prices={}, feed=feed, n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="flow", feed_scroll=1,
        trades_scroll=2, memehound_scroll=3, wallets_scroll=4))
    out = console.export_text()

    assert "FEED radar/event stream · ↑1" in out
    assert "TRADES external buy/sell only · ↑2" in out
    assert "MEMEHOUND bot tape: buy/sell% move reason · ↑3" in out
    assert "SMART WALLETS ranked 0 · ↓4" in out


def test_flow_page_shows_feed_and_smart_wallets_with_room():
    class Shadow:
        marks = []

        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = []
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 0.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    wallet = "walletA111111111111111111111111111111"
    nick = ui.wallet_nickname(wallet)
    roster = {
        wallet: {
            "label": "scout:B💰 14% wr, +12.3 SOL, 7 trades",
            "win_rate": 0.14,
            "net_sol": 12.3,
            "closed_trades": 7,
            "strikes": 1,
        },
        "walletB222222222222222222222222222222": {
            "label": "scout:A🧠 60% wr, +8.0 SOL, 5 trades",
            "win_rate": 0.60,
            "net_sol": 8.0,
            "closed_trades": 5,
        },
    }
    console = Console(record=True, width=150, height=28)

    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[],
        trader=Trader(), prices={},
        feed=["00:01:00 📡 scan #1", "00:01:01 🚀 launch: DOG"],
        n_wallets=0, breaker="", attach_mode=True, roster=roster,
        page="flow"))
    out = console.export_text()

    assert "page 8/8 flow" in out
    assert "FEED" in out
    assert "scan #1" in out
    assert "TRADES" in out
    assert "MEMEHOUND" in out
    assert any("FEED" in line and "TRADES" in line
               for line in out.splitlines())
    assert any("MEMEHOUND" in line and "SMART WALLETS" in line
               for line in out.splitlines())
    assert nick in out
    assert "+12.3" in out
    assert "wallet" in out and "tier" in out and "SOL" in out
    assert "tx" in out and "!" in out


def test_ops_page_renders_at_live_terminal_width():
    class Shadow:
        marks = []

        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = []
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": -50.0,
                "unrealized_usd": 2.0,
                "day_realized_usd": 1.0,
                "overall_spent_sol": 1.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    tok = Token(mint="M", symbol="FLOW", score=82, chg_m5=5.0,
                chg_m30=18.0, chg_h1=44.0,
                gmgn_smart_buyers=2, gmgn_smart_buy_usd=3500,
                gmgn_holder_count=1300, gmgn_hot_level=3,
                gmgn_signal_types={6, 11},
                sources={"gmgn-smartmoney", "gmgn-hot"})
    console = Console(record=True, width=145, height=33)

    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[tok],
        trader=Trader(), prices={}, feed=[], n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="3"))
    out = console.export_text()

    assert "page 3/8 ops" in out
    assert "GROWTH BOARD" in out
    assert "TRADE LEDGER" not in out
    assert "HAPPENINGS" not in out
    assert "INTELLIGENCE" not in out


def test_trade_page_does_not_render_unrequested_chart_row():
    class Shadow:
        def recent_hit_rate(self):
            return (0.5, 10)

    class Trader:
        positions = {}
        closed = []
        equity = [[1, -4.0], [2, -1.0], [3, 2.5]]
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": -2.0,
                "unrealized_usd": 4.5,
                "day_realized_usd": 1.25,
                "overall_spent_sol": 1.0,
                "open": 0,
                "closed": 0,
                "shadow": {},
            }

    tok = Token(mint="M", symbol="FLOW", score=82, chg_m5=5.0,
                chg_m30=18.0, chg_h1=44.0)
    console = Console(record=True, width=145, height=33)

    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=12.0, scan_age=2.0, tokens=[tok],
        trader=Trader(), prices={}, feed=[], n_wallets=0, breaker="",
        attach_mode=True, roster={}, page="trade",
        charts={"token": ("FLOW", [1.0, 1.5, 2.0])}))
    out = console.export_text()

    assert "EQUITY" not in out
    assert "paper equity" not in out
    assert "TOP TOKEN" not in out
    assert "FLOW" in out


def test_header_keeps_money_metrics_visible_before_sensor_tail():
    class Shadow:
        def recent_hit_rate(self):
            return (0.08, 12)

    class Trader:
        positions = {}
        closed = []
        equity = []
        conv_scores = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": -59.98,
                "unrealized_usd": 1.13,
                "day_realized_usd": -14.65,
                "overall_spent_sol": 19.0253,
                "open": 5,
                "closed": 200,
                "shadow": {},
            }

    tokens = [
        Token(mint=f"M{i}", symbol="AEONN", score=95.0, chg_m5=12.0,
              chg_m30=-11.0, chg_h1=-30.0, liquidity_usd=15_600,
              market_cap_usd=40_300, vol_m5=846)
        for i in range(15)
    ]
    console = Console(record=True, width=160, height=36)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1277, scan_s=13.0, scan_age=6.0,
        tokens=tokens, trader=Trader(), prices={}, feed=[],
        n_wallets=34, breaker="", attach_mode=True,
        db={"proven": 99, "promising": 181, "graded": 2283},
        roster={}, page="trade"))
    out = console.export_text()

    assert "made today -$14.65" in out       # MONEY strip owns the day number
    assert "day pnl" not in out
    assert "total pnl $-58.85" in out
    assert "unrl pnl" not in out
    assert "invested" not in out


def test_positions_panel_does_not_mix_closed_rows_with_open_positions():
    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {
            "OPEN": Position(mint="OPEN", symbol="OPENCOIN",
                             entry_price=1.0, qty=10.0, sol_in=0.12,
                             usd_in=10.0, opened=0.0,
                             reason="copy:leader")
        }
        closed = [
            Position(mint="CLOSED", symbol="CLOSEDROW", entry_price=1.0,
                     qty=10.0, sol_in=0.12, usd_in=10.0, opened=0.0,
                     reason="copy:leader", closed=1.0, exit_price=0.7,
                     exit_reason="stop-loss", realized_usd=-3.0)
        ]

    console = Console(record=True, width=140)
    console.print(ui.positions_panel(Trader(), {"OPEN": 1.1}))
    out = console.export_text()

    assert "OPENCOIN" in out
    assert "CLOSEDROW" not in out
    assert "stop-loss" not in out


def test_positions_panel_labels_row_pnl_and_includes_banked_profit():
    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {
            "OPEN": Position(mint="OPEN", symbol="OPENCOIN",
                             entry_price=1.0, qty=10.0, sol_in=0.12,
                             usd_in=10.0, opened=0.0,
                             reason="copy:leader", realized_usd=1.5)
        }
        closed = []

    console = Console(record=True, width=140)
    console.print(ui.positions_panel(Trader(), {"OPEN": 1.1}, now=3600))
    out = console.export_text()

    assert "net$" in out
    assert "+2.50" in out


def test_positions_panel_shows_remaining_size_after_partial_sell():
    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {
            "OPEN": Position(mint="OPEN", symbol="OPENCOIN",
                             entry_price=1.0, qty=5.0, sol_in=0.12,
                             usd_in=10.0, opened=0.0,
                             reason="copy:leader", realized_usd=1.5)
        }
        closed = []

    console = Console(record=True, width=140)
    console.print(ui.positions_panel(
        Trader(), {"OPEN": 1.1}, now=3600, selected_mint="OPEN"))
    out = console.export_text()

    assert "left 50%" in out
    assert "0.06" in out
    assert "0.12" not in out


def test_positions_panel_shows_buy_sell_action_buttons():
    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {
            "OPEN": Position(mint="OPEN", symbol="OPENCOIN",
                             entry_price=1.0, qty=10.0, sol_in=0.12,
                             usd_in=10.0, opened=0.0,
                             reason="copy:leader", realized_usd=1.5)
        }
        closed = []

    console = Console(record=True, width=160)
    console.print(ui.positions_panel(Trader(), {"OPEN": 1.1}, now=3600))
    out = console.export_text()

    assert "selected" in out
    assert "OPENCOIN" in out
    assert "profit" in out
    assert "+2.50" in out
    assert "BUY" in out
    assert "SELL" in out
    assert "[BUY]" in out
    assert "[25]" in out
    assert "[50]" in out
    assert "[100]" in out
    assert "[ALL]" in out
    assert "actions" not in out


def test_positions_panel_keeps_controls_in_corner_strip():
    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {
            "OPEN": Position(mint="OPEN", symbol="OPENCOIN",
                             entry_price=1.0, qty=10.0, sol_in=0.12,
                             usd_in=10.0, opened=0.0,
                             reason="copy:leader", realized_usd=1.5)
        }
        closed = []

    console = Console(record=True, width=140)
    console.print(ui.positions_panel(
        Trader(), {"OPEN": 1.1}, now=3600, selected_mint="OPEN"))
    lines = console.export_text().splitlines()
    control = next(line for line in lines if "selected" in line)

    assert "profit" in control
    assert "[BUY]" in control
    assert "[25]" in control
    assert "[ALL]" in control
    assert not any(line.strip() == "BUY      [BUY]" for line in lines)
    assert not any(line.strip().startswith("SELL     [25]") for line in lines)


def test_positions_panel_windows_rows_and_shows_scroll_range():
    now = 10_000.0

    class Trader:
        conv_scores = {f"M{i}": 80 for i in range(8)}
        positions = {}
        closed = []

    prices = {}
    for i in range(8):
        mint = f"M{i}"
        Trader.positions[mint] = Position(
            mint=mint, symbol=f"TOK{i}", entry_price=1.0, qty=10.0,
            sol_in=0.1, usd_in=10.0, opened=now - 60,
            reason="copy:leader")
        prices[mint] = 1.0 + i / 100

    console = Console(record=True, width=140)
    console.print(ui.positions_panel(
        Trader(), prices, now=now, selected_mint="M5", max_rows=4))
    out = console.export_text()

    assert "rows 1-4/8" in out
    assert "TOK7" in out
    assert "TOK6" in out
    assert "TOK5" in out
    assert "TOK4" in out
    assert "TOK0" not in out
    assert "TOK1" not in out


def test_positions_panel_orders_tokens_by_live_pnl():
    now = 10_000.0

    class Trader:
        conv_scores = {"LOW": 80, "HIGH": 80, "MID": 80}
        positions = {
            "LOW": Position(mint="LOW", symbol="LOW", entry_price=1.0,
                            qty=10.0, sol_in=0.1, usd_in=10.0,
                            opened=now - 60, reason="copy:leader"),
            "HIGH": Position(mint="HIGH", symbol="HIGH", entry_price=1.0,
                             qty=10.0, sol_in=0.1, usd_in=10.0,
                             opened=now - 60, reason="copy:leader"),
            "MID": Position(mint="MID", symbol="MID", entry_price=1.0,
                            qty=10.0, sol_in=0.1, usd_in=10.0,
                            opened=now - 60, reason="copy:leader"),
        }
        closed = []

    console = Console(record=True, width=140)
    console.print(ui.positions_panel(
        Trader(), {"LOW": 1.05, "HIGH": 1.80, "MID": 1.30}, now=now))
    out = console.export_text()

    assert out.index("HIGH") < out.index("MID") < out.index("LOW")


def test_trade_build_windows_positions_to_visible_height():
    class Shadow:
        def recent_hit_rate(self):
            return (0.5, 1)

    class Trader:
        conv_scores = {f"M{i}": 80 for i in range(10)}
        positions = {}
        closed = []
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "open_banked_usd": 0.0,
                "open_total_usd": 0.0,
                "total_pnl_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 1.0,
                "open": 10,
                "closed": 0,
                "shadow": {},
            }

    prices = {}
    for i in range(10):
        mint = f"M{i}"
        Trader.positions[mint] = Position(
            mint=mint, symbol=f"TOK{i}", entry_price=1.0, qty=10.0,
            sol_in=0.1, usd_in=10.0, opened=0.0, reason="copy:leader")
        prices[mint] = 1.0 + i / 10

    console = Console(record=True, width=160, height=25)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0, sol=1,
        scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[], trader=Trader(),
        prices=prices, feed=[], n_wallets=0, breaker="", attach_mode=True,
        page="trade", selected_position_mint="M7", position_scroll=4))
    out = console.export_text()

    assert "rows 3-7/10" in out
    assert ">TOK7" in out
    assert "TOK6" in out
    assert "TOK3" in out
    assert "TOK8" not in out
    assert "TOK2" not in out


def test_trade_build_removes_footer_and_expands_positions():
    class Shadow:
        def recent_hit_rate(self):
            return (0.5, 1)

    class Trader:
        conv_scores = {f"M{i}": 80 for i in range(10)}
        positions = {}
        closed = []
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 0.0,
                "unrealized_usd": 0.0,
                "open_banked_usd": 0.0,
                "open_total_usd": 0.0,
                "total_pnl_usd": 0.0,
                "day_realized_usd": 0.0,
                "overall_spent_sol": 1.0,
                "open": 10,
                "closed": 0,
                "shadow": {},
            }

    prices = {}
    for i in range(10):
        mint = f"M{i}"
        Trader.positions[mint] = Position(
            mint=mint, symbol=f"TOK{i}", entry_price=1.0, qty=10.0,
            sol_in=0.1, usd_in=10.0, opened=0.0, reason="copy:leader")
        prices[mint] = 1.0 + i / 10

    console = Console(record=True, width=160, height=25)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0, sol=1,
        scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[], trader=Trader(),
        prices=prices, feed=[], n_wallets=0, breaker="", attach_mode=True,
        page="trade"))
    out = console.export_text()

    assert "keys:" not in out
    assert "TOK9" in out and "TOK5" in out


def test_positions_panel_shows_trade_controls_without_open_positions():
    class Trader:
        conv_scores = {}
        positions = {}
        closed = []

    console = Console(record=True, width=120)
    console.print(ui.positions_panel(Trader(), {}, now=3600))
    out = console.export_text()

    assert "no open" in out
    assert "positions" in out
    assert "selected" in out
    assert "none" in out
    assert "BUY" in out
    assert "SELL" in out
    assert "[BUY]" in out
    assert "[25]" in out
    assert "[50]" in out
    assert "[100]" in out
    assert "[ALL]" in out
    assert "actions" not in out


def test_positions_panel_marks_selected_action_row():
    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {
            "OPEN": Position(mint="OPEN", symbol="OPENCOIN",
                             entry_price=1.0, qty=10.0, sol_in=0.12,
                             usd_in=10.0, opened=0.0,
                             reason="copy:leader")
        }
        closed = []

    console = Console(record=True, width=160)
    console.print(ui.positions_panel(
        Trader(), {"OPEN": 1.1}, now=3600, selected_mint="OPEN"))
    out = console.export_text()

    assert ">OPENCOIN" in out


def test_position_via_resolves_copy_prefix_to_wallet_nickname():
    wallet = "7cVyqNK6fEq6EGAw1UoyKLy8ni84BanEKkdfj5FvZQBh"
    roster = {wallet: {"label": "scout:A 80% wr, +4.2 SOL, 9 trades"}}

    assert ui.position_via("copy:7cVyqN", roster) == ui.wallet_nickname(wallet)


def test_positions_panel_via_shows_lane_and_short_wallet():
    # the via reads lane + shortened leader wallet ('copy 7cVy…ZQBh'),
    # not a nickname the operator can't map back to an address
    wallet = "7cVyqNK6fEq6EGAw1UoyKLy8ni84BanEKkdfj5FvZQBh"

    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {
            "OPEN": Position(mint="OPEN", symbol="OPENCOIN",
                             entry_price=1.0, qty=10.0, sol_in=0.12,
                             usd_in=10.0, opened=0.0,
                             reason="copy:7cVyqN")
        }
        closed = []

    console = Console(record=True, width=140)
    console.print(ui.positions_panel(
        Trader(), {"OPEN": 1.1}, now=3600,
        roster={wallet: {"label": "scout:A 80% wr, +4.2 SOL, 9 trades"}}))
    out = console.export_text()

    assert "copy 7cVy…ZQBh" in out


def test_dashboard_labels_total_open_net_unrealized_and_banked_pnl():
    class Shadow:
        def recent_hit_rate(self):
            return 0.5, 0

    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {
            "OPEN": Position(mint="OPEN", symbol="OPENCOIN",
                             entry_price=1.0, qty=10.0, sol_in=0.12,
                             usd_in=10.0, opened=0.0,
                             reason="copy:leader", realized_usd=1.5)
        }
        closed = []
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 1.5,
                "unrealized_usd": 1.0,
                "open_banked_usd": 1.5,
                "open_total_usd": 2.5,
                "total_pnl_usd": 2.5,
                "day_realized_usd": 1.5,
                "overall_spent_sol": 0.12,
                "open": 1,
                "closed": 0,
                "shadow": {},
            }

    console = Console(record=True, width=160, height=30)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=80.0, scan_n=1, scan_s=1.0, scan_age=1.0,
        tokens=[], trader=Trader(), prices={"OPEN": 1.1}, feed=[],
        n_wallets=0, breaker="", attach_mode=True, page="trade"))
    out = console.export_text()

    assert "total pnl $+2.50" in out
    assert "unrl pnl" not in out             # strip up/down covers the open move
    assert "open net $+2.50" not in out
    assert "banked $+1.50" in out
    assert "net$" in out
    assert "+2.50" in out


def test_report_prints_open_net_unrealized_banked_and_mint(monkeypatch):
    import asyncio
    from memehound import app as app_mod

    async def jup_prices(_mints):
        return {"OPENMINT": 1.1}

    class Shadow:
        def pending_mints(self):
            return []

        def fill(self, _prices):
            pass

        def stats(self):
            return {}

    class Trader:
        positions = {
            "OPENMINT": Position(mint="OPENMINT", symbol="OPENCOIN",
                                 entry_price=1.0, qty=10.0, sol_in=0.12,
                                 usd_in=10.0, opened=0.0,
                                 reason="copy:leader", realized_usd=1.5)
        }
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {
                "realized_usd": 1.5,
                "unrealized_usd": 1.0,
                "open_banked_usd": 1.5,
                "open_total_usd": 2.5,
                "total_pnl_usd": 2.5,
                "day_realized_usd": 1.5,
                "day_spent_sol": 0.12,
                "open": 1,
                "closed": 0,
                "win_rate": None,
                "shadow": {},
            }

    class Store:
        graded = {}

    class TraderDB:
        def counts(self):
            return {}

    class App:
        trader = Trader()
        store = Store()
        traderdb = TraderDB()
        prices = {}
        cfg = config.load("/no/such/config.yaml")

    console = Console(record=True, width=120)
    monkeypatch.setattr(app_mod.S, "jup_prices", jup_prices)
    monkeypatch.setattr(app_mod, "console", console)

    asyncio.run(app_mod.cmd_report(App()))
    out = console.export_text()

    assert "open: OPENCOIN@OPENMINT" in out
    assert "net $+2.50" in out
    assert "unrl $+1.00" in out
    assert "banked $+1.50" in out
    assert "open net $+2.50" in out
    assert "total pnl $+2.50" in out
    assert "earning lanes" in out
    assert "experiment lanes" in out


def test_positions_panel_marks_open_rug_risk_position():
    pos = Position(mint="OPEN", symbol="MEMES",
                   entry_price=1.0, qty=10.0, sol_in=0.12,
                   usd_in=10.0, opened=0.0, reason="copy:leader")
    pos.risk_flags = ["gmgn-rug-ratio"]

    class Trader:
        conv_scores = {"OPEN": 80}
        positions = {"OPEN": pos}
        closed = []

    console = Console(record=True, width=140)
    console.print(ui.positions_panel(Trader(), {"OPEN": 1.1}, now=3600))
    out = console.export_text()

    assert "RUG" in out
    assert "+1.00" in out


def test_positions_panel_keeps_numbers_readable_at_dashboard_width():
    now = 10_000.0

    class Trader:
        conv_scores = {f"M{i}": score for i, score in enumerate(
            [74, 88, 66, 82, 72, 78])}
        positions = {}
        closed = []

    rows = [
        ("ESCHATAIL", 0.00009998, 0.00009167, 0.1202),
        ("Rich", 0.000002684, 0.000002799, 0.0577),
        ("IGGY", 0.000008862, 0.00001137, 0.0886),
        ("whitegold", 0.000002596, 0.000002999, 0.1160),
        ("RICH", 0.00001821, 0.00002041, 0.0135),
        ("NATSUKI", 0.000002704, 0.00000338, 0.0255),
    ]
    prices = {}
    for i, (symbol, entry, price, sol) in enumerate(rows):
        mint = f"M{i}"
        Trader.positions[mint] = Position(
            mint=mint, symbol=symbol, entry_price=entry, qty=100_000.0,
            sol_in=sol, usd_in=10.0, opened=now - 3700,
            reason="copy:2NuAgV")
        prices[mint] = price

    console = Console(record=True, width=88)
    console.print(ui.positions_panel(Trader(), prices, now=now))
    out = console.export_text()

    assert "0.12" in out
    assert "0.0₄9998" in out
    assert "0.0₄9167" in out
    assert "▲ 28%" in out
    assert "1h2m" in out
    assert "…" not in out


def test_positions_panel_keeps_pnl_readable_in_live_split_width():
    now = 10_000.0

    class Trader:
        conv_scores = {"M0": 74, "M1": 88, "M2": 66}
        positions = {
            "M0": Position(mint="M0", symbol="wif",
                           entry_price=0.00002436, qty=100_000.0,
                           sol_in=0.1202, usd_in=10.0,
                           opened=now - 19_440, reason="copy:FbpPyc"),
            "M1": Position(mint="M1", symbol="pSOQ",
                           entry_price=0.00003402, qty=100_000.0,
                           sol_in=0.0577, usd_in=10.0,
                           opened=now - 7_680, reason="copy:5uez"),
            "M2": Position(mint="M2", symbol="MEMES",
                           entry_price=0.00008617, qty=100_000.0,
                           sol_in=0.0886, usd_in=10.0,
                           opened=now - 600, reason="copy:g5Hc"),
        }
        closed = []

    prices = {"M0": 0.00002547, "M1": 0.00003102,
              "M2": 0.00031243}
    console = Console(record=True, width=82)

    console.print(ui.positions_panel(Trader(), prices, now=now))
    out = console.export_text()

    assert "0.12" in out
    assert "0.0₄2436" in out
    assert "0.0₄2547" in out
    assert "▼ 9%" in out
    assert "▲ 263%" in out
    assert "+22.63" in out
    assert "…" not in out


def test_positions_panel_shows_full_conviction_score_100():
    now = 10_000.0

    class Trader:
        conv_scores = {"M": 100}
        positions = {
            "M": Position(mint="M", symbol="HUNDRED",
                          entry_price=0.00009998, qty=100_000.0,
                          sol_in=0.1202, usd_in=10.0,
                          opened=now - 3700, reason="copy:2NuAgV")
        }
        closed = []

    console = Console(record=True, width=88)
    console.print(ui.positions_panel(Trader(), {"M": 0.00009167}, now=now))
    out = console.export_text()

    assert "▰▰▰▰ 100" in out
    assert "▰▰▰▰ 1…" not in out


def test_wallets_panel_uses_available_width_for_full_label():
    wallets = {
        "BhZ8abcdefghijklmnopLqUk": {
            "label": "scout:B💰 75% wr, +0.9 SOL, 12 trades",
            "strikes": 0,
        }
    }
    console = Console(record=True, width=100)

    console.print(ui.wallets_panel(wallets, max_rows=1))
    out = console.export_text()

    assert "12 trades" in out
    assert "12 trad " not in out


def test_wallets_intel_panel_ranks_wallets_with_stable_nicknames():
    wallets = {
        "BhZ8abcdefghijklmnopLqUk": {
            "label": "scout:B 75% wr, +0.9 SOL, 12 trades",
            "strikes": 0,
        },
        "6rgFxxxxxxxxxxxxxxxxk5RS": {
            "label": "scout:A 60% wr, +8.9 SOL, 5 trades",
            "strikes": 1,
        },
    }
    nick = ui.wallet_nickname("6rgFxxxxxxxxxxxxxxxxk5RS")
    console = Console(record=True, width=80)

    console.print(ui.wallets_intel_panel(wallets, max_rows=2))
    out = console.export_text()

    assert nick in out
    assert "+8.9" in out and "+0.9" in out
    assert out.find("+8.9") < out.find("+0.9")
    assert "6rgF" not in out
    assert "BhZ8" not in out
    assert ui.wallet_nickname("6rgFxxxxxxxxxxxxxxxxk5RS") == nick


def test_wallets_intel_panel_adds_gap_between_tier_and_tag():
    wallets = {
        "BhZ8abcdefghijklmnopLqUk": {
            "label": "scout:B💰 75% wr, +0.9 SOL, 12 trades",
            "strikes": 0,
        }
    }
    console = Console(record=True, width=38)

    console.print(ui.wallets_intel_panel(wallets, max_rows=1))
    out = console.export_text()

    assert "B 💰" in out
    assert "B💰" not in out


def test_wallets_intel_panel_prefers_stored_stats_over_label_text():
    wallets = {
        "BhZ8abcdefghijklmnopLqUk": {
            "label": "scout:B 75% wr, +0.9 SOL, 12 trades",
            "win_rate": 0.75,
            "net_sol": 9.4,
            "closed_trades": 12,
        },
        "6rgFxxxxxxxxxxxxxxxxk5RS": {
            "label": "scout:A 60% wr, +8.9 SOL, 5 trades",
            "win_rate": 0.60,
            "net_sol": 1.2,
            "closed_trades": 5,
        },
    }
    console = Console(record=True, width=80)

    console.print(ui.wallets_intel_panel(wallets, max_rows=2))
    out = console.export_text()

    assert "+9.4" in out and "+1.2" in out
    assert out.find("+9.4") < out.find("+1.2")


def test_radar_dump_load_preserves_gmgn_ui_fields(tmp_path):
    from memehound.app import dump_radar, load_radar
    tok = Token(mint="M", symbol="GM", fdv=1_250_000,
                market_cap_usd=1_200_000, sources={"gmgn-kol"},
                gmgn_renowned_count=2, gmgn_signal_types={13},
                gmgn_rug_ratio=0.05, gmgn_kol_buyers=1,
                gmgn_kol_buy_usd=750, chg_m5=6.0, chg_m30=21.0,
                chg_h1=48.0, pair_address="PAIR", dex="meteora")
    tok.seen_at = 1234.5
    path = tmp_path / "radar.json"

    dump_radar(str(path), [tok], scans=1, scan_s=2.0)
    loaded, _meta = load_radar(str(path))

    assert loaded[0].gmgn_renowned_count == 2
    assert loaded[0].gmgn_kol_buyers == 1
    assert loaded[0].gmgn_kol_buy_usd == 750
    assert loaded[0].gmgn_signal_types == {13}
    assert loaded[0].gmgn_rug_ratio == 0.05
    assert loaded[0].fdv == 1_250_000
    assert loaded[0].market_cap_usd == 1_200_000
    assert loaded[0].chg_m5 == 6.0
    assert loaded[0].chg_m30 == 21.0
    assert loaded[0].chg_h1 == 48.0
    assert loaded[0].pair_address == "PAIR"
    assert loaded[0].dex == "meteora"
    assert loaded[0].seen_at == 1234.5
    assert "gmgn-kol" in loaded[0].sources


def test_radar_dump_load_is_not_capped_at_fifteen(tmp_path):
    from memehound.app import dump_radar, load_radar
    toks = [Token(mint=f"M{i}", symbol=f"T{i}", score=100 - i)
            for i in range(20)]
    path = tmp_path / "radar.json"

    dump_radar(str(path), toks, scans=1, scan_s=2.0)
    loaded, _meta = load_radar(str(path))

    assert len(loaded) == 20
    assert loaded[-1].mint == "M19"


def test_config_defaults_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMEHOUND_RPC_URL", raising=False)
    monkeypatch.delenv("MEMEHOUND_GRADE_RPC_URL", raising=False)
    monkeypatch.delenv("MEMEHOUND_HELIUS_KEY", raising=False)
    monkeypatch.delenv("MEMEHOUND_GMGN_KEY", raising=False)
    monkeypatch.delenv("GMGN_API_KEY", raising=False)
    c = config.load(str(tmp_path / "none.yaml"))
    assert c.scan_timeout_s == 120
    assert c.copy.max_sol_per_trade == 0.25
    assert c.copy.daily_sol_budget == 1.5
    assert c.copy.paper_daily_sol_budget == 25.0
    assert c.copy.min_regime_samples == 6
    assert c.copy.strategy_timeout_s == 20
    assert c.scout.max_sensors == 20
    assert c.audit.enabled is True
    assert c.audit.file == "decisions.jsonl"
    assert c.audit.db_enabled is True
    assert c.audit.db_file == "memehound.db"
    assert c.event_bus.enabled is True
    assert c.event_bus.subscriber_queue == 5000
    assert c.event_bus.raw_archive_enabled is True
    assert c.event_bus.raw_archive_dir == "raw"
    assert c.pricing.jupiter_cache_ttl_s == 30
    assert c.pricing.jupiter_miss_ttl_s == 15
    assert c.pricing.sol_cache_ttl_s == 60
    assert c.pricing.sol_failure_retry_s == 15
    assert c.pricing.max_fill_mints_per_scan == 40
    assert c.pricing.shadow_fill_mints_per_scan == 10
    assert c.launch.min_regime_samples == 10
    assert c.launch.tape_when_parked is False
    assert c.exits.follow_leader_sell == "soft"
    assert c.gmgn.enabled is False
    assert c.gmgn.rate_per_s == 4.0
    assert c.gmgn.burst == 8
    assert c.gmgn.min_call_interval_s == 0.35
    assert c.gmgn.market_ttl_s == 300
    assert c.gmgn.deep_max_per_scan == 2
    assert c.gmgn.trending_intervals == ["1m", "5m", "1h", "6h", "24h"]
    assert c.gmgn.holders_enabled is False
    assert c.gmgn.traders_enabled is False
    assert c.grade.rpc_url == ""
    assert c.grade.wallet_timeout_s == 75
    assert c.grade.wallet_retry_timeout_s == 180
    assert c.grade.timeout_retries == 1
    assert c.grade.tx_batch_size == 5
    monkeypatch.setenv("MEMEHOUND_HELIUS_KEY", "k123")
    monkeypatch.setenv("MEMEHOUND_GRADE_RPC_URL",
                       "https://solana-mainnet.g.alchemy.com/v2/a123")
    monkeypatch.setenv("MEMEHOUND_GMGN_KEY", "gmgn123")
    c2 = config.load(str(tmp_path / "none.yaml"))
    assert "k123" in c2.rpc_url
    assert c2.grade.rpc_url.endswith("/a123")
    assert c2.gmgn_key == "gmgn123"


def test_jupiter_prices_reuse_recent_cache(monkeypatch):
    import asyncio
    import importlib

    from memehound import sources as S

    S = importlib.reload(S)
    S.JUP_PRICE_TTL_S = 60
    S._jup_price_cache.clear()
    calls = []

    async def get_json(url, **_kw):
        calls.append(url)
        return {"M1": {"usdPrice": 0.0123}}

    monkeypatch.setattr(S.HTTP, "get_json", get_json)

    first = asyncio.run(S.jup_prices(["M1"]))
    second = asyncio.run(S.jup_prices(["M1"]))

    assert first == {"M1": 0.0123}
    assert second == {"M1": 0.0123}
    assert len(calls) == 1


def test_jupiter_prices_briefly_cache_failed_mints(monkeypatch):
    import asyncio
    import importlib

    from memehound import sources as S

    S = importlib.reload(S)
    S.JUP_PRICE_MISS_TTL_S = 60
    S._jup_price_miss_cache.clear()
    calls = []

    async def get_json(url, **_kw):
        calls.append(url)
        return None

    monkeypatch.setattr(S.HTTP, "get_json", get_json)

    assert asyncio.run(S.jup_prices(["M1"])) == {}
    assert asyncio.run(S.jup_prices(["M1"])) == {}
    assert len(calls) == 1


def test_sol_price_failure_uses_retry_backoff(monkeypatch):
    import asyncio
    import importlib

    from memehound import sources as S

    S = importlib.reload(S)
    S._sol_price_cache = (0.0, 0.0)
    S._sol_price_retry_at = 0.0
    calls = []

    async def jup_prices(mints):
        calls.append(list(mints))
        return {}

    monkeypatch.setattr(S, "jup_prices", jup_prices)

    assert asyncio.run(S.sol_price()) == 0.0
    assert asyncio.run(S.sol_price()) == 0.0
    assert calls == [[S.SOL_MINT]]


def test_scan_cycle_reuses_scan_sol_price(cfg, monkeypatch):
    import asyncio
    from collections import deque

    from memehound.app import App
    from memehound.audit import NullAudit

    calls = 0

    async def sol_price():
        nonlocal calls
        calls += 1
        return 100.0

    async def jup_prices(_mints):
        return {}

    monkeypatch.setattr("memehound.sources.sol_price", sol_price)
    monkeypatch.setattr("memehound.sources.jup_prices", jup_prices)

    class Scanner:
        scans = 1
        last_scan_s = 0.1
        tokens = {}
        price_hist = {}

        async def scan(self):
            return []

    class Shadow:
        marks = []

        def pending_mints(self):
            return set()

    class Trader:
        persist = True
        positions = {}
        shadow = Shadow()

        async def refresh(self, _prices, _tokens, solp):
            self.solp = solp

        def save(self):
            pass

    app = App.__new__(App)
    app.cfg = cfg
    app.headless = False
    app.loglines = deque(maxlen=30)
    app.audit = NullAudit()
    app.scanner = Scanner()
    app.trader = Trader()
    app.ws = None
    app.poolfeed = None
    app._alerted = set()
    app._inflow_alerted = set()
    app.ranked = []
    app.prices = {}
    app.sol = 0.0

    asyncio.run(app.scan_cycle())

    assert calls == 1
    assert app.trader.solp == 100.0


def test_price_fill_prioritizes_positions_and_caps_due_shadow(cfg, monkeypatch):
    import asyncio
    import time
    from collections import deque

    from memehound.app import App
    from memehound.audit import NullAudit

    cfg._d.setdefault("pricing", {})["max_fill_mints_per_scan"] = 2
    cfg._d["pricing"]["shadow_fill_mints_per_scan"] = 1
    seen = []

    async def sol_price():
        return 100.0

    async def jup_prices(mints):
        seen.append(list(mints))
        return {m: 0.01 for m in mints}

    monkeypatch.setattr("memehound.sources.sol_price", sol_price)
    monkeypatch.setattr("memehound.sources.jup_prices", jup_prices)

    class Scanner:
        scans = 1
        last_scan_s = 0.1
        tokens = {}
        price_hist = {}

        async def scan(self):
            return []

    class Shadow:
        def __init__(self):
            old = time.time() - 3600
            fresh = time.time() - 60
            self.marks = [
                {"mint": "S1", "t0": old, "p15": None, "p60": None,
                 "p240": None},
                {"mint": "S2", "t0": old, "p15": None, "p60": None,
                 "p240": None},
                {"mint": "FRESH", "t0": fresh, "p15": None, "p60": None,
                 "p240": None},
            ]

        def pending_mints(self):
            return {m["mint"] for m in self.marks}

    class Trader:
        persist = True
        positions = {"P1": object()}
        shadow = Shadow()

        async def refresh(self, prices, _tokens, _solp):
            self.prices = prices

        def save(self):
            pass

    app = App.__new__(App)
    app.cfg = cfg
    app.headless = False
    app.loglines = deque(maxlen=30)
    app.audit = NullAudit()
    app.scanner = Scanner()
    app.trader = Trader()
    app.ws = None
    app.poolfeed = None
    app._alerted = set()
    app._inflow_alerted = set()
    app.ranked = []
    app.prices = {}
    app.sol = 0.0

    asyncio.run(app.scan_cycle())

    assert seen == [["P1", "S1"]]
    assert "P1" in app.trader.prices
    assert "S1" in app.trader.prices
    assert "S2" not in app.trader.prices
    assert "FRESH" not in app.trader.prices


def test_legacy_scan_reserves_shadow_allowance_when_open_book_exceeds_limit(cfg):
    from types import SimpleNamespace

    from memehound.app import App

    cfg._d.setdefault("pricing", {})["max_fill_mints_per_scan"] = 40
    cfg._d["pricing"]["shadow_fill_mints_per_scan"] = 10
    app = App.__new__(App)
    app.cfg = cfg
    audit_rows = []
    app.audit = SimpleNamespace(
        write=lambda *_args, **kwargs: audit_rows.append(kwargs["evidence"]))
    app.trader = SimpleNamespace(
        positions={f"P{i:03d}": object() for i in range(100)},
        micro_bags={}, ghost=None,
        shadow=SimpleNamespace(marks=[
            {"mint": f"S{i:03d}", "t0": 1.0,
             "p15": None, "p60": None, "p240": None}
            for i in range(25)
        ]),
    )

    got = app._price_fill_mints({}, now=10_000.0)

    assert len([mint for mint in got if mint.startswith("P")]) == 100
    assert len([mint for mint in got if mint.startswith("S")]) == 10
    assert audit_rows == [{
        "open": 100, "shadow_due": 25, "requested": 110, "skipped": 15,
        "shadow_allowance": 10, "shadow_requested": 10,
    }]


def test_shadow_due_excludes_terminal_unknown_but_includes_pending():
    import time

    from memehound.app import App

    now = time.time()

    class Shadow:
        marks = [
            {"mint": "UNKNOWN", "t0": now - 3600, "p15": None,
             "p60": None, "p240": None, "outcomes": {
                 "p15": {"status": "unknown", "source": "scanner",
                         "observed_at": now},
                 "p60": {"status": "unknown", "source": "scanner",
                         "observed_at": now},
                 "p240": {"status": "unknown", "source": "scanner",
                          "observed_at": now},
             }},
            {"mint": "PENDING", "t0": now - 3600, "p15": None,
             "p60": None, "p240": None, "outcomes": {
                 "p15": {"status": "pending", "source": "",
                         "observed_at": 0.0},
                 "p60": {"status": "pending", "source": "",
                         "observed_at": 0.0},
                 "p240": {"status": "pending", "source": "",
                          "observed_at": 0.0},
             }},
        ]

    class Trader:
        shadow = Shadow()

    app = App.__new__(App)
    app.trader = Trader()
    assert app._shadow_mints_due_for_price({}, now) == ["PENDING"]


def test_price_fill_revalidates_ranked_open_position(cfg, monkeypatch):
    import asyncio
    import time
    from collections import deque

    from memehound.app import App
    from memehound.audit import NullAudit

    seen = []

    async def sol_price():
        return 100.0

    async def jup_prices(mints):
        seen.append(list(mints))
        return {m: 0.01 for m in mints}

    monkeypatch.setattr("memehound.sources.sol_price", sol_price)
    monkeypatch.setattr("memehound.sources.jup_prices", jup_prices)

    tok = Token(mint="P1", symbol="P", price_usd=1.5)
    tok.seen_at = time.time()

    class Scanner:
        scans = 1
        last_scan_s = 0.1
        tokens = {"P1": tok}
        price_hist = {}

        async def scan(self):
            return [tok]

    class Trader:
        persist = True
        positions = {"P1": object()}

        class Shadow:
            marks = []

        shadow = Shadow()

        async def refresh(self, prices, _tokens, _solp):
            self.prices = prices

        def save(self):
            pass

    app = App.__new__(App)
    app.cfg = cfg
    app.headless = False
    app.loglines = deque(maxlen=30)
    app.audit = NullAudit()
    app.scanner = Scanner()
    app.trader = Trader()
    app.ws = None
    app.poolfeed = None
    app._alerted = set()
    app._inflow_alerted = set()
    app.ranked = []
    app.prices = {}
    app.sol = 0.0

    asyncio.run(app.scan_cycle())

    assert seen == [["P1"]]
    assert app.trader.prices["P1"] == 0.01


def test_config_user_overrides(tmp_path):
    p = tmp_path / "u.yaml"
    p.write_text("copy:\n  base_sol: 0.5\nexits:\n  stop_loss_pct: -20\n")
    c = config.load(str(p))
    assert c.copy.base_sol == 0.5
    assert c.exits.stop_loss_pct == -20
    assert c.exits.take_profit_pct == 100     # untouched default survives


def test_activity_summary_counts_current_daemon_run(tmp_path):
    from memehound.app import activity_summary
    (tmp_path / "watch.log").write_text(
        "00:00:00 📡 scan #old\n"
        "00:00:01 state saved. bye.\n"
        "00:01:00 📡 scan #1: 10 on radar\n"
        "00:01:01 🚀 launch: DOG… dev buy 1.00 SOL\n"
        "00:01:02 🚀 qualifier: DOG… 2.0 SOL/min\n"
        "00:01:03 💀 veto DOG…: dev sold\n"
        "00:01:04 👁 [watch:scou] WALLET… BUY DOG 1.00 SOL\n"
        "00:01:05 🟩 PAPER BUY DOG 0.100 SOL\n"
        "00:01:06 🟥 PAPER SELL DOG 100% @ $0.1\n"
        "00:01:07 🔭 auto-scout sweep… winners: none\n"
        "00:01:08 👁 sensor wallet added (watch only): W\n",
        encoding="utf-8")
    out = activity_summary(str(tmp_path))
    assert out["scans"] == 1
    assert out["launches"] == 1
    assert out["qualifiers"] == 1
    assert out["vetoes"] == 1
    assert out["wallet_events"] == 1
    assert out["paper_buys"] == 1 and out["paper_sells"] == 1
    assert out["scout_sweeps"] == 1 and out["new_sensors"] == 1


def test_watch_cmdline_rejects_shell_wrapper_false_positive():
    from memehound.app import _watch_cmdline
    assert _watch_cmdline(["/x/.venv/bin/python", "run.py", "watch", "--headless"])
    assert _watch_cmdline(["python3", "/home/user/f2/memehound/run.py", "watch"])
    assert not _watch_cmdline(["/bin/bash", "-lc", "pgrep -af python.*run.py watch"])
    assert not _watch_cmdline(["/x/.venv/bin/python", "run.py", "status"])


def test_tail_file_lines_reads_recent_lines(tmp_path):
    from memehound.app import tail_file_lines

    path = tmp_path / "watch.log"
    path.write_text("".join(f"line {i}\n" for i in range(200)),
                    encoding="utf-8")

    assert tail_file_lines(str(path), 3) == ["line 197", "line 198",
                                             "line 199"]


def test_scan_cycle_times_out_slow_strategy_and_publishes_radar(cfg, monkeypatch):
    import asyncio
    import json
    import os
    from collections import deque

    from memehound.app import App
    from memehound.audit import AuditTrail

    async def sol_price():
        return 100.0

    monkeypatch.setattr("memehound.sources.sol_price", sol_price)
    cfg.copy._d["strategy_timeout_s"] = 0.01
    tok = Token(mint="M", symbol="SLOW", price_usd=0.01,
                liquidity_usd=20_000, vol_m5=5_000, score=65,
                verdict="🟢")

    class Scanner:
        scans = 1
        last_scan_s = 1.2
        tokens = {"M": tok}
        price_hist = {}

        async def scan(self):
            return [tok]

    class Shadow:
        def mark(self, *_):
            pass

        def pending_mints(self):
            return set()

    class Trader:
        persist = True
        positions = {}
        shadow = Shadow()

        async def maybe_fresh_green(self, *_):
            await asyncio.sleep(60)

        async def maybe_re_look(self, *_):
            pass

        async def maybe_smart_inflow(self, *_):
            raise AssertionError("not expected")

        async def refresh(self, *_):
            self.refreshed = True

        def save(self):
            self.saved = True

    app = App.__new__(App)
    app.cfg = cfg
    app.headless = False
    app.loglines = deque(maxlen=30)
    app.audit = AuditTrail(cfg)
    app.scanner = Scanner()
    app.trader = Trader()
    app.ws = None
    app.poolfeed = None
    app._alerted = set()
    app._inflow_alerted = set()
    app.ranked = []
    app.prices = {}
    app.sol = 0.0

    asyncio.run(app.scan_cycle())
    app.audit.close()

    with open(os.path.join(cfg.data_dir, "radar.json"),
              encoding="utf-8") as f:
        radar = json.load(f)
    assert radar["scans"] == 1
    assert radar["rows"][0]["mint"] == "M"
    assert app.trader.refreshed is True
    assert app.trader.saved is True

    with open(os.path.join(cfg.data_dir, "decisions.jsonl"),
              encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    timeout = [r for r in rows if r.get("reason") == "entry-timeout"]
    assert timeout[-1]["stage"] == "strategy"
    assert timeout[-1]["action"] == "fresh-green"


def test_event_bus_status_reports_drops_and_errors():
    from memehound.app import event_bus_status
    from memehound.eventbus import EventBus

    def fail(_batch):
        raise RuntimeError("boom")

    bus = EventBus()
    bus.subscribe("bad", fail, max_queue=1)
    bus.publish({"stage": "x", "action": "y"})
    bus.flush(timeout=2)
    line, problem = event_bus_status(bus)
    bus.close()

    assert "bad" in line
    assert problem == "event bus issues"


def test_trade_watchdog_detects_recent_open(cfg, monkeypatch):
    import json
    import os

    from memehound import app as app_mod

    os.makedirs(cfg.data_dir, exist_ok=True)
    monkeypatch.setattr(app_mod, "daemon_pid", lambda _data: 123)
    monkeypatch.setattr(app_mod, "audit_status",
                        lambda _cfg: ("audit      ✓ decisions", None))
    with open(os.path.join(cfg.data_dir, "ledger.jsonl"), "w",
              encoding="utf-8") as f:
        f.write(json.dumps({"t": 50, "kind": "open", "symbol": "OLD"}) + "\n")
        f.write(json.dumps({"t": 950, "kind": "open", "symbol": "DOG",
                            "mint": "M", "reason": "fresh-green",
                            "mode": "PAPER"}) + "\n")

    report = app_mod.trade_watchdog_report(cfg, interval_min=15, now=1000)

    assert report["open_count"] == 1
    assert report["opens"][0]["symbol"] == "DOG"


def test_trade_watchdog_writes_no_trade_changelog_note(cfg, tmp_path,
                                                       monkeypatch):
    import json
    import os

    from memehound import app as app_mod

    os.makedirs(cfg.data_dir, exist_ok=True)
    monkeypatch.setattr(app_mod, "daemon_pid", lambda _data: 123)
    monkeypatch.setattr(app_mod, "audit_status",
                        lambda _cfg: ("audit      ✓ decisions", None))
    rows = [
        {"t": 920, "stage": "wallet", "action": "event", "side": "BUY"},
        {"t": 930, "stage": "radar", "action": "candidate",
         "decision": "green"},
        {"t": 940, "stage": "strategy", "action": "fresh-green",
         "decision": "skip", "reason": "size-too-small"},
        {"t": 945, "stage": "copy", "action": "skip",
         "decision": "skip", "reason": "size-too-small"},
        {"t": 950, "stage": "launch", "action": "outcome",
         "decision": "reject", "reason": "low-velocity"},
    ]
    with open(os.path.join(cfg.data_dir, "decisions.jsonl"), "w",
              encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    with open(os.path.join(cfg.data_dir, "trader_state.json"), "w",
              encoding="utf-8") as f:
        json.dump({"positions": {},
                   "day_spent_sol": cfg.copy.paper_daily_sol_budget}, f)

    report = app_mod.trade_watchdog_report(cfg, interval_min=15, now=1000)
    note = app_mod.format_trade_watchdog_note(report)
    wrote = app_mod.append_changelog_note(note, root=str(tmp_path), now=1000)

    text = (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    assert wrote is True
    assert "Trade watchdog" in text
    assert "daily-budget-exhausted" in text
    assert "wallet buys 1" in text
    assert "copy:size-too-small x1" in text


def test_trade_watchdog_flags_breaker_skip_reasons(cfg, monkeypatch):
    import json
    import os

    from memehound import app as app_mod

    os.makedirs(cfg.data_dir, exist_ok=True)
    monkeypatch.setattr(app_mod, "daemon_pid", lambda _data: 123)
    monkeypatch.setattr(app_mod, "audit_status",
                        lambda _cfg: ("audit      ✓ decisions", None))
    rows = [
        {"t": 930, "stage": "copy", "action": "skip",
         "decision": "skip", "reason": "daily loss limit hit"},
        {"t": 940, "stage": "strategy", "action": "smart-inflow",
         "decision": "skip", "reason": "breaker"},
    ]
    with open(os.path.join(cfg.data_dir, "decisions.jsonl"), "w",
              encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    with open(os.path.join(cfg.data_dir, "trader_state.json"), "w",
              encoding="utf-8") as f:
        json.dump({"positions": {}, "day_spent_sol": 1.0}, f)

    report = app_mod.trade_watchdog_report(cfg, interval_min=15, now=1000)
    note = app_mod.format_trade_watchdog_note(report)

    assert "paper-live-risk-daily-loss" in report["flags"]
    assert "entry-breaker-skips" in report["flags"]
    assert "paper-live-risk-daily-loss" in note


def test_make_passive_disables_all_paper_lanes_and_ghost(cfg):
    from memehound.app import App
    app = App(cfg)
    app.trader.ghost.enabled = True            # pretend config armed it
    app.make_passive()
    c = app.cfg.copy
    assert not c.enabled and not c.fresh_green_paper
    assert not c.smart_inflow_paper and not c.whale_fomo_paper
    assert app.trader.persist is False
    assert app.trader.ghost.enabled is False   # no ghost writes either


def test_position_via_shows_leader_tier_and_hands():
    # a diamond S-tier leader named in the via renders "copy:XXXX S💎"
    from memehound.models import leader_badge
    assert leader_badge({"net_sol": 200.0, "win_rate": 0.75,
                         "hands": "diamond"}) == "S💎"
    assert leader_badge({"net_sol": 5.0, "win_rate": 0.65,
                         "closed_trades": 6, "best_multiple": 1.4,
                         "bags_held": 0}) == "A🧻"
    assert leader_badge(None) == "?"
    assert leader_badge({"net_sol": 1.0, "win_rate": 0.4}) == "B"


def test_positions_panel_renders_leader_badge_in_via():
    leader = "FLiYfD2zAbCdEf"
    pos = Position(mint="M0", symbol="febu", entry_price=0.001, qty=1000.0,
                   sol_in=0.07, usd_in=10.0, opened=0.0,
                   reason="copy:FLiYfD", leader=leader,
                   leader_hands="diamond")
    trader = _McapTrader({"M0": pos})
    roster = {leader: {"net_sol": 200.0, "win_rate": 0.75,
                       "hands": "diamond"}}
    console = Console(record=True, width=140, height=25)
    console.print(ui.positions_panel(trader, {"M0": 0.0014}, now=0.0,
                                     roster=roster))
    out = console.export_text()
    assert "S💎" in out                       # tier+hands next to the via
    assert "▲ 40%" in out                      # money column still intact


def test_positions_panel_no_badge_without_roster():
    # roster=None (a bare unit render) shows no badge and no "?" noise
    pos = Position(mint="M0", symbol="febu", entry_price=0.001, qty=1000.0,
                   sol_in=0.07, usd_in=10.0, opened=0.0, reason="copy:FLiYfD")
    trader = _McapTrader({"M0": pos})
    console = Console(record=True, width=140, height=25)
    console.print(ui.positions_panel(trader, {"M0": 0.0011}, now=0.0))
    out = console.export_text()
    assert "?" not in out


def test_green_alert_survives_unknown_age(cfg, monkeypatch):
    """A 🟢 token with no birth timestamp (age_min None) must not abort the
    scan cycle — the alert prints 'age ?' and strategy calls still run."""
    import asyncio
    import time
    from collections import deque

    from memehound.app import App
    from memehound.audit import NullAudit

    async def sol_price():
        return 100.0

    async def jup_prices(_mints):
        return {}

    monkeypatch.setattr("memehound.sources.sol_price", sol_price)
    monkeypatch.setattr("memehound.sources.jup_prices", jup_prices)

    tok = Token(mint="M1", symbol="AGELESS", price_usd=0.01)
    tok.verdict = "🟢"
    tok.score = 80.0
    tok.pair_created_ms = 0            # unknown birth → age_min is None
    tok.seen_at = time.time()
    assert tok.age_min is None

    calls = []

    class Scanner:
        scans = 1
        last_scan_s = 0.1
        tokens = {"M1": tok}
        price_hist = {}

        async def scan(self):
            return [tok]

    class Shadow:
        marks = []

        def mark(self, kind, _tok):
            calls.append(("mark", kind))

        def pending_mints(self):
            return set()

    class Trader:
        persist = True
        positions = {}
        shadow = Shadow()

        async def maybe_fresh_green(self, _tok, _solp):
            calls.append(("fresh-green", None))

        async def maybe_re_look(self, _tok, _solp):
            calls.append(("re-look", None))

        async def refresh(self, _prices, _tokens, _solp):
            pass

        def save(self):
            pass

    app = App.__new__(App)
    app.cfg = cfg
    app.headless = False
    app.loglines = deque(maxlen=30)
    app.audit = NullAudit()
    app.scanner = Scanner()
    app.trader = Trader()
    app.ws = None
    app.poolfeed = None
    app._alerted = set()
    app._inflow_alerted = set()
    app.ranked = []
    app.prices = {}
    app.sol = 0.0

    asyncio.run(app.scan_cycle())          # must not raise

    assert ("fresh-green", None) in calls  # cycle survived past the alert
    assert any("age ?" in str(line) for line in app.loglines)


def test_watchdog_notes_target_file_and_float_residue_flag(cfg, tmp_path):
    """Watchdog notes land in a data-dir file (not the repo CHANGELOG) and a
    budget spent to within a penny of the cap still flags exhaustion."""
    import json
    import os

    from memehound import app as app_mod

    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(os.path.join(cfg.data_dir, "decisions.jsonl"), "w",
              encoding="utf-8") as f:
        f.write(json.dumps({"t": 999, "stage": "copy", "action": "skip",
                            "decision": "reject",
                            "reason": "size-too-small"}) + "\n")
    with open(os.path.join(cfg.data_dir, "trader_state.json"), "w",
              encoding="utf-8") as f:
        # float residue: 25 SOL budget spent down to 24.999999999999996
        json.dump({"positions": {},
                   "day_spent_sol":
                   cfg.copy.paper_daily_sol_budget - 4e-15}, f)

    report = app_mod.trade_watchdog_report(cfg, interval_min=15, now=1000)
    assert "daily-budget-exhausted" in report["flags"]

    note = app_mod.format_trade_watchdog_note(report)
    wrote = app_mod.append_changelog_note(
        note, root=str(tmp_path), now=1000,
        filename="trade-watchdog-notes.md")
    assert wrote is True
    assert "Trade watchdog" in (
        tmp_path / "trade-watchdog-notes.md").read_text(encoding="utf-8")
    assert not (tmp_path / "CHANGELOG.md").exists()


def test_event_count_is_cached_between_frames(tmp_path, monkeypatch):
    """The viewer must not re-count the whole events table every frame."""
    import sqlite3

    from memehound import diagnostics as diag

    db = str(tmp_path / "m.db")
    con = sqlite3.connect(db)
    con.execute("create table events (id integer primary key)")
    con.execute("insert into events values (1)")
    con.commit()

    diag._count_cache.clear()
    assert diag._cached_event_count(db) == 1
    con.execute("insert into events values (2)")
    con.commit()
    assert diag._cached_event_count(db) == 1      # within TTL: cached
    t, n = diag._count_cache[db]
    diag._count_cache[db] = (t - 120, n)          # expire it
    assert diag._cached_event_count(db) == 2      # refreshed
    con.close()


def test_signals_strip_in_lanes_snapshot_and_panel(cfg):
    import json
    import os
    import time as _t

    from memehound import ui
    from memehound.app import recent_signals

    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(os.path.join(cfg.data_dir, "mooner-flags.json"), "w",
              encoding="utf-8") as f:
        json.dump({"recent": [{"t": _t.time() - 60, "symbol": "MOON",
                               "trigger": "x-chorus"}]}, f)

    class T:
        def recent_trade_rows(self, _n=60):
            return [{"kind": "open", "t": _t.time() - 30, "symbol": "PILE",
                     "reason": "conviction:abc123"},
                    {"kind": "open", "t": _t.time() - 10, "symbol": "GOLD",
                     "reason": "convergence"},
                    {"kind": "open", "t": _t.time() - 5, "symbol": "COPY",
                     "reason": "copy:xyz"}]

    sigs = recent_signals(cfg, T())
    icons = [s["icon"] for s in sigs]
    assert icons == ["💎", "⚡", "🌕"]        # newest first, copy excluded

    from rich.console import Console
    con = Console(record=True, width=54)
    con.print(ui.lanes_panel({"rows": [], "book": {}, "signals": sigs}))
    text = con.export_text()
    assert "SIGNALS" in text and "MOON" in text and "PILE" in text


def test_trader_log_once_rate_limits(cfg):
    from memehound.trader import Trader

    t = Trader(cfg, cfg.data_dir)
    lines = []
    t.log = lines.append
    t._log_once(("chase", "M1"), "line one")
    t._log_once(("chase", "M1"), "line two")       # same key: suppressed
    t._log_once(("chase", "M2"), "line three")     # other mint: passes
    assert lines == ["line one", "line three"]


def test_page6_pnl_split_panels_and_scroll(cfg):
    import time as _t

    from rich.console import Console

    from memehound import ui

    now = _t.time()
    closes = ([{"t": now - i, "kind": "close", "symbol": f"W{i}",
                "pnl_usd": 1.0 + i, "price": 2.0, "entry_price": 1.0,
                "reason": "trailing-stop"} for i in range(3)]
              + [{"t": now - 10 - i, "kind": "close", "symbol": f"L{i}",
                  "pnl_usd": -2.0, "price": 0.8, "entry_price": 1.0,
                  "reason": "stop-loss"} for i in range(2)])
    wn, wsum, ln_, lsum = ui.pnl_split_totals(closes)
    assert (wn, ln_) == (3, 2) and wsum == 6.0 and lsum == -4.0

    con = Console(record=True, width=70)
    con.print(ui.pnl_split_panel(closes, True, max_rows=10))
    text = con.export_text()
    assert "W0" in text and "L0" not in text          # winners only
    assert "+100%" in text                            # % from entry_price
    # LATEST first, not biggest: W0 is newest but smallest ($1), W2 is
    # oldest but biggest ($3) — the newest coin must sit on top
    assert text.index("W0") < text.index("W1") < text.index("W2")

    con2 = Console(record=True, width=70)
    con2.print(ui.pnl_split_panel(closes, True, max_rows=1, scroll=1))
    t2 = con2.export_text()
    assert "W1" in t2 and "W0" not in t2              # scroll skips latest

    lcon = Console(record=True, width=70)
    lcon.print(ui.pnl_split_panel(closes, False, max_rows=10))
    lt = lcon.export_text()
    assert lt.index("L0") < lt.index("L1")            # losers latest-first too


def test_page6_folds_partial_closes_into_one_coin_row(cfg):
    """RETCATE regression: blow-off half + trail + bag = 3 ledger rows but
    ONE trade — page 6 must show one row with the summed dollars and the
    exit chain, not scatter the coin across the page."""
    import time as _t

    from rich.console import Console

    from memehound import ui

    now = _t.time()
    closes = [
        {"t": now - 300, "kind": "close", "mint": "RC", "symbol": "RETCATE",
         "pnl_usd": 42.57, "price": 4.6e-5, "entry_price": 1.7e-5,
         "reason": "blow-off-bank"},
        {"t": now - 200, "kind": "close", "mint": "RC", "symbol": "RETCATE",
         "pnl_usd": 107.75, "price": 1.0e-4, "entry_price": 1.7e-5,
         "reason": "trailing-stop"},
        {"t": now - 100, "kind": "close", "mint": "RC", "symbol": "RETCATE",
         "pnl_usd": 30.13, "price": 1.9e-4, "entry_price": 1.7e-5,
         "reason": "micro-bag-trail"},
    ]
    coins = ui.pnl_coin_rows(closes)
    assert len(coins) == 1
    c = coins[0]
    assert abs(c["pnl"] - 180.45) < 0.01
    assert c["exits"] == "blowoff+trail+bag" and c["n"] == 3

    con = Console(record=True, width=70)
    con.print(ui.pnl_split_panel(closes, True, max_rows=10))
    text = con.export_text()
    assert text.count("RETCATE") == 1                 # one row, not three
    assert "+180.45" in text and "×3" in text

    # a second trade on the same mint >6h later is its own row
    closes.append({"t": now + 7 * 3600, "kind": "close", "mint": "RC",
                   "symbol": "RETCATE", "pnl_usd": -1.0, "price": 1.0,
                   "entry_price": 2.0, "reason": "stop-loss"})
    assert len(ui.pnl_coin_rows(closes)) == 2
