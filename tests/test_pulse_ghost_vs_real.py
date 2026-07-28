"""GHOST VS REAL honest ruler (2026-07-27): the panel compared a capped
window against a capped window with mixed accounting — ghost side read
ghost_state.json (housekeeping drops closed records past 400: ~$693 of old
losses silently gone) plus unrealized MTM, real side read trader_state's
last-200 closes, realized only. Panel said ghost +$60 ahead; matched
measurement said ghost -$613 over 7d.

Under test: both sides now use the same ruler — ghost booked = ghost-ledger
final=True rows only (running-pnl rows double-count), real booked = close
pnl_usd on the SAME mints the ghost mirrored, riding shown separately for
both sides — and the ledger parses are (mtime,size)-cached, never re-parsed
per frame (the 47% CPU lesson)."""
import json

from rich.console import Console

from memehound import pulse


def write_ghost_ledger(tmp_path):
    rows = [
        {"t": 1.0, "ev": "open", "mint": "AAA", "symbol": "A",
         "price": 1.0, "usd": 10.0},
        # running-pnl rows: summing these double-counts the lifetime
        {"t": 2.0, "ev": "trail-close", "mint": "AAA", "price": 2.0,
         "pnl": 5.0},
        {"t": 3.0, "ev": "dust-sweep", "mint": "AAA", "final": True,
         "pnl": 6.0},
        {"t": 4.0, "ev": "open", "mint": "BBB", "symbol": "B",
         "price": 1.0, "usd": 10.0},
        {"t": 5.0, "ev": "mirror-close", "mint": "BBB", "final": True,
         "pnl": -4.0},
        # still-riding position: open row, no final row yet
        {"t": 6.0, "ev": "open", "mint": "CCC", "symbol": "C",
         "price": 1.0, "usd": 10.0},
        {"t": 7.0, "ev": "ladder-bank", "mint": "CCC", "pnl": 3.0},
    ]
    with open(tmp_path / "ghost-ledger.jsonl", "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def write_real_ledger(tmp_path):
    rows = [
        {"t": 1.5, "kind": "open", "mint": "AAA", "sol": 0.1},
        {"t": 2.5, "kind": "close", "mint": "AAA", "pnl_usd": 2.0},
        {"t": 2.6, "kind": "close", "mint": "AAA", "pnl_usd": 1.5},
        {"t": 3.5, "kind": "close", "mint": "BBB", "pnl_usd": -3.0},
        # never ghost-mirrored: whole-book noise the matched sum must skip
        {"t": 4.5, "kind": "close", "mint": "XXX", "pnl_usd": 50.0},
    ]
    with open(tmp_path / "ledger.jsonl", "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def ghost_pos():
    return {"CCC": {"mint": "CCC", "state": "open", "invested": 10.0,
                    "banked": 3.0, "tokens": 7.0, "last_px": 2.0,
                    "opened": 6.0},
            "BBB": {"mint": "BBB", "state": "closed", "invested": 10.0,
                    "banked": 6.0, "tokens": 0.0, "last_px": 0.6,
                    "opened": 4.0}}


def real_state():
    return {"positions": {"CCC": {"mint": "CCC", "entry_price": 1.0,
                                  "qty": 10.0}},
            "closed": []}


def test_booked_sums_final_only_and_matched_mints_only(tmp_path):
    write_ghost_ledger(tmp_path)
    write_real_ledger(tmp_path)
    n = pulse._gvr_numbers(str(tmp_path), real_state(), ghost_pos())
    assert n["ghost_booked"] == 2.0          # 6.0 + -4.0, never 5.0/3.0
    assert n["real_booked"] == 0.5           # AAA 2.0+1.5, BBB -3.0; XXX out
    assert n["shared"] == 3                  # AAA/BBB/CCC ever mirrored


def test_riding_is_separate_and_both_sides(tmp_path):
    write_ghost_ledger(tmp_path)
    write_real_ledger(tmp_path)
    n = pulse._gvr_numbers(str(tmp_path), real_state(), ghost_pos())
    # ghost live position CCC: banked 3 + 7*2.0 MTM - 10 invested
    assert n["ghost_riding"] == 7.0
    # real open CCC marked at the ghost's last_px: (2.0 - 1.0) * 10
    assert n["real_riding"] == 10.0
    # riding never leaks into the booked lines
    assert n["ghost_booked"] == 2.0 and n["real_booked"] == 0.5


def test_unchanged_files_never_reparse(tmp_path, monkeypatch):
    write_ghost_ledger(tmp_path)
    write_real_ledger(tmp_path)
    pulse._gvr_numbers(str(tmp_path), real_state(), ghost_pos())  # warm
    calls = {"n": 0}
    real_loads = json.loads

    def counting(s, *a, **kw):
        calls["n"] += 1
        return real_loads(s, *a, **kw)

    monkeypatch.setattr(pulse.json, "loads", counting)
    n = pulse._gvr_numbers(str(tmp_path), real_state(), ghost_pos())
    assert calls["n"] == 0                   # cache hit: zero line parses
    assert n["ghost_booked"] == 2.0 and n["real_booked"] == 0.5


def test_panel_says_what_it_compares(tmp_path):
    write_ghost_ledger(tmp_path)
    write_real_ledger(tmp_path)
    (tmp_path / "trader_state.json").write_text(json.dumps(real_state()))
    (tmp_path / "ghost_state.json").write_text(
        json.dumps({"pos": ghost_pos()}))
    console = Console(record=True, width=60)
    console.print(pulse._ghost(str(tmp_path)))
    out = console.export_text()
    assert "same coins" in out and "booked" in out
    assert "riding" in out                   # paper marks labeled apart


def test_panel_renders_with_no_ledgers(tmp_path):
    console = Console(record=True, width=60)
    console.print(pulse._ghost(str(tmp_path)))
    assert "GHOST VS REAL" in console.export_text()
