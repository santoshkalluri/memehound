"""UI polish regressions: adaptive header, compact bot tape, TRADES-panel
address shortening (2026-07-07 page sweep)."""
from rich.console import Console

from memehound import ui


def _header_text(width: int, **over) -> str:
    kwargs = dict(mode=None, daemon=True, ws_live=None, pushes=0, sol=81.0,
                  scan_n=44, scan_age=3.0, n_radar=43, n_wallets=36,
                  breaker=None, total_pnl_usd=-64.02,
                  regime=(0.33, 12), db={"proven": 103, "promising": 216,
                                         "graded": 2545},
                  page="trade", compact=False, width=width)
    kwargs.update(over)
    console = Console(record=True, width=width)
    console.print(ui.header_bar(**kwargs))
    return console.export_text()


def test_header_money_never_falls_off_the_right_edge():
    # 100 cols: clock + sensors drop so total pnl survives
    out = _header_text(100)
    assert "total pnl $-64.02" in out
    assert "sensors" not in out
    # plenty of room: everything renders
    out = _header_text(220)
    assert "total pnl $-64.02" in out
    assert "sensors 103✓ 216≈ of 2545" in out


def test_header_counts_wear_words_not_letters():
    # `r43 | c36` was misread twice by the owner (r-as-roster) — the
    # header speaks short words now: `radar 43 · roster 36`, and the bar
    # never wraps: the drop ladder sheds clock → sensors → radar count
    for width in (208, 170, 120, 100):
        out = _header_text(width)
        assert "roster 36" in out, width
        assert "r43" not in out and "c36" not in out, width
        assert "total pnl $-64.02" in out, width  # money still on screen
        # panel renders as exactly border/content/border — no wrap
        assert len(out.rstrip("\n").split("\n")) == 3, width
        if width >= 120:
            assert "radar 43" in out, width
    # 100 cols: the radar count is the sacrifice, never the money. (The
    # word "radar" still appears as page 1's NAME — `page 1/5 radar` — so
    # this checks the COUNT `radar 43` is gone, not the page title.)
    assert "radar 43" not in _header_text(100)
    # compact bar keeps the radar count, worded
    out = _header_text(120, compact=True)
    assert "radar 43" in out and "r43" not in out


def test_header_shows_watchers_and_sheds_them_before_roster():
    # "show watchers" (owner 2026-08-04): `watch 600` rides beside roster.
    # On tight bars it sheds BEFORE roster — the capped copy-roster number
    # is the one the operator tracks; watch is capacity context.
    for width in (208, 170, 120):
        out = _header_text(width, n_watch=600)
        assert "roster 36 · watch 600" in out, width
        assert "total pnl $-64.02" in out, width
        assert len(out.rstrip("\n").split("\n")) == 3, width   # no wrap
    # 100 cols: watch and the radar count both yield, roster + money stay
    out = _header_text(100, n_watch=600)
    assert "roster 36" in out
    assert "watch" not in out
    assert "total pnl $-64.02" in out
    assert len(out.rstrip("\n").split("\n")) == 3
    # no watch tier configured: the segment simply isn't there
    assert "watch" not in _header_text(220)


def test_header_carries_only_the_lifetime_money_number():
    # one concept = one number on screen (operator 2026-07-28): day pnl was
    # the strip's 'made today' twice, unrl was the strip's up/down minus
    # bags, invested was recycled lifetime turnover read as money committed
    out = _header_text(220)
    assert "day pnl" not in out
    assert "unrl pnl" not in out
    assert "invested" not in out
    assert "total pnl $-64.02" in out


def test_memehound_tape_panel_compact_keeps_verbs_and_pnl():
    lines = [
        "14:42:12 🟩 PAPER BUY Soba 0.140 SOL @ $0.00007377 (copy:6rgFNk)",
        "15:01:19 🟥 PAPER SELL CUBE 100% @ $0.00001152 (-80%, stop-loss) pnl $-8.03",
    ]
    console = Console(record=True, width=70)
    console.print(ui.memehound_tape_panel(lines, max_rows=4, scroll=0,
                                          width=70))
    out = console.export_text()
    assert "BUY" in out and "SELL" in out          # verbs intact
    assert "14:42:12" in out and "15:01:19" in out  # full timestamps
    assert "Soba" in out and "CUBE" in out
    assert "-80%" in out and "stop" in out and "$-8.03" in out
    assert "px" not in out                          # size/px dropped
    # wide panels keep the full column set
    console = Console(record=True, width=120)
    console.print(ui.memehound_tape_panel(lines, max_rows=4, scroll=0,
                                          width=120))
    assert "px" in console.export_text()


def test_shorten_addresses_compacts_base58_only():
    line = ("👁 watch:scout:A💰 33R1j9WmMmE6fVHUYYFU8J9MrHdXohgKgvKnhCFmoZiC "
            "BUY GWDGhkjJ9fETk1zviaG59xYc7pP8TMxrwEJh92t8ShJa 0.12 SOL")
    out = ui.shorten_addresses(line)
    assert "33R1…oZiC" in out and "GWDG…ShJa" in out
    assert "BUY" in out and "0.12 SOL" in out
    assert ui.shorten_addresses("no addresses here 123") == \
        "no addresses here 123"


def test_mirror_feed_fans_out_and_reads_from_primary():
    from memehound.ws import MirrorFeed, WsFeed

    a = WsFeed("https://p/x", lambda *a: None, lambda *a: None, name="p")
    b = WsFeed("https://m/x", lambda *a: None, lambda *a: None, name="m")
    m = MirrorFeed(a, b)
    m.want("W1", priority=5)
    assert "W1" in a.wanted and "W1" in b.wanted
    assert a.priority["W1"] == b.priority["W1"] == 5
    m.unwant("W1")
    assert "W1" not in a.wanted and "W1" not in b.wanted
    a.bytes_in = 123
    assert m.bytes_in == 123          # budgets meter the primary only


def test_pulse_lifetime_reads_full_ledger_not_200_window(tmp_path):
    import json as _json
    from memehound.pulse import _lifetime_realized
    rows = [{"kind": "close", "pnl_usd": 1.0} for _ in range(300)]
    (tmp_path / "ledger.jsonl.1700000000").write_text(
        "".join(_json.dumps(r) + "\n" for r in rows[:100]))
    (tmp_path / "ledger.jsonl").write_text(
        "".join(_json.dumps(r) + "\n" for r in rows[100:]))
    assert _lifetime_realized(str(tmp_path), ttl=0.0) == 300.0
