"""Pricing-era split behind every lifetime P&L display (2026-08-05 cut).

Ledger rows stamped pricing_era>=2 booked routed (jup) prices; rows without
the stamp predate the cut. Owner's FINAL display ruling pinned here ("a
terminal, not a timeline"): screens show ONE pnl number — the era-2 running
total, labeled simply `pnl` — and the pre-cut total appears in exactly one
place, page 6's `prior book` line. No date-split phrasing, no narrative,
and .bak trap files are never summed.
"""
import json

import pytest
from rich.console import Console

from memehound import eras, ui


def _write_ledger(d, name="ledger.jsonl", rows=()):
    p = d / name
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return p


def _rows():
    return [
        {"kind": "open", "mint": "A", "price": 1.0},
        {"kind": "close", "mint": "A", "pnl_usd": 100.0},          # pre-era
        {"kind": "close", "mint": "B", "pnl_usd": -25.0},          # pre-era
        {"kind": "close", "mint": "C", "pnl_usd": 3.5,
         "pricing_era": 2},                                        # honest
        {"kind": "close", "mint": "D", "pnl_usd": -1.5,
         "pricing_era": 2},                                        # honest
        {"kind": "copy_rejected", "mint": "E", "pricing_era": 2},  # not a close
    ]


def test_realized_split_splits_on_the_era_stamp(tmp_path):
    _write_ledger(tmp_path, rows=_rows())
    s = eras.realized_split(str(tmp_path))
    # the fee_* keys are a SECOND, independent split of the same closes:
    # `pricing_era == 3` was being read as "this row paid a chain fee" and is
    # 86% wrong for it, so a close now answers from its own exit quote.
    # None of these rows carries one, so every close is fee-free.
    assert s == {"honest_usd": 2.0, "honest_closes": 2,
                 "era2_usd": 2.0, "era2_closes": 2,
                 "exact_route_usd": 0.0, "exact_route_closes": 0,
                 "pre_usd": 75.0, "pre_closes": 2,
                 "fee_usd": 0.0, "fee_closes": 0,
                 "fee_free_usd": 77.0, "fee_free_closes": 4}
    # invariant: the fee split must partition exactly the same book as the
    # era split — same money, same number of closes, counted a second way.
    assert (s["fee_usd"] + s["fee_free_usd"]
            == pytest.approx(s["honest_usd"] + s["pre_usd"]))
    assert (s["fee_closes"] + s["fee_free_closes"]
            == s["honest_closes"] + s["pre_closes"])


def test_realized_split_spans_rotations_but_never_bak_traps(tmp_path):
    _write_ledger(tmp_path, rows=_rows())
    _write_ledger(tmp_path, "ledger.jsonl.202607211219",
                  rows=[{"kind": "close", "mint": "X", "pnl_usd": 10.0}])
    # the 2026-07-28 landmine: .bak copies must NOT be summed
    _write_ledger(tmp_path, "ledger.jsonl.bak-dedup",
                  rows=[{"kind": "close", "mint": "X", "pnl_usd": 999.0}])
    s = eras.realized_split(str(tmp_path))
    assert s["pre_usd"] == 85.0 and s["pre_closes"] == 3
    assert s["honest_usd"] == 2.0


def test_realized_split_absent_ledger_returns_none(tmp_path):
    assert eras.realized_split(str(tmp_path)) is None
    assert eras.realized_split("") is None


BANNED_ON_SCREEN = ("honest", "era", "inflated", "fake", "pricing note",
                    # owner's final ruling: no date-split phrasing either —
                    # "a terminal, not a timeline"
                    "since 08-", "before 08-", "since the cut")


def test_page6_prior_book_line_is_one_bare_number():
    era = {"honest_usd": 2.0, "honest_closes": 2,
           "pre_usd": 75.0, "pre_closes": 2}
    out = ui.prior_book_line(era).plain
    # the pre-cut book, in its ONE allowed place — word "prior", no date,
    # no explanation, and NOT the era-2 number (that lives in the header)
    assert "prior book $+75.00" in out
    assert "$+2.00" not in out and "closes" not in out
    for banned in BANNED_ON_SCREEN:
        assert banned not in out.lower(), banned


def test_page6_prior_book_line_when_split_unavailable():
    out = ui.prior_book_line(None, blended_usd=12.5).plain
    assert "total $+12.50" in out and "prior" not in out


def _header_text(width=220, **over):
    kwargs = dict(mode=None, daemon=True, ws_live=None, pushes=0, sol=81.0,
                  scan_n=44, scan_age=3.0, n_radar=43, n_wallets=36,
                  breaker=None, total_pnl_usd=999.0, regime=None, db=None,
                  page="trade", compact=False, width=width)
    kwargs.update(over)
    console = Console(record=True, width=width)
    console.print(ui.header_bar(**kwargs))
    return console.export_text()


def test_header_shows_one_pnl_number_only():
    era = {"honest_usd": 2.0, "honest_closes": 2,
           "pre_usd": 2457.0, "pre_closes": 5000}
    out = _header_text(era=era)
    # ONE number, the era-2 book, labeled simply `pnl` — no dates, no
    # split, no second figure, no close count (owner: "just show overall
    # profit"; the prior book lives on page 6 alone)
    assert "pnl $+2.00" in out
    assert "total pnl" not in out
    assert "2,457" not in out and "/2" not in out
    for banned in BANNED_ON_SCREEN:
        assert banned not in out.lower(), banned


def test_header_without_era_split_keeps_legacy_total():
    out = _header_text(era=None)
    assert "total pnl $+999.00" in out


def test_header_roster_counts_the_copy_roster_not_every_streamed_wallet():
    """`c 744` incident (owner 2026-08-05): len(tracker.wallets) includes
    the 600-wallet watch tier + sensors + slow — the header's roster count
    must be the copy roster (tracked.json) the operator measures against
    the cap. Label is the word `roster` since 2026-08-04 (r/c misread)."""

    class Shadow:
        def recent_hit_rate(self):
            return None

    class Trader:
        conv_scores = {}
        positions = {}
        closed = []
        micro_bags = {}
        shadow = Shadow()

        def pnl_summary(self, _prices):
            return {"realized_usd": 0.0, "unrealized_usd": 0.0,
                    "open_banked_usd": 0.0, "open_total_usd": 0.0,
                    "total_pnl_usd": 0.0, "day_realized_usd": 0.0,
                    "overall_spent_sol": 0.0, "open": 0, "closed": 0,
                    "shadow": {}}

    roster = {f"W{i}": {"label": "scout:A"} for i in range(103)}
    console = Console(record=True, width=170, height=25)
    console.print(ui.build(
        console, mode=None, daemon=True, ws_live=None, pushes=0,
        sol=1, scan_n=1, scan_s=1.0, scan_age=1.0, tokens=[],
        trader=Trader(), prices={}, feed=[], n_wallets=744,
        roster=roster, breaker="", attach_mode=True, page="trade"))
    out = console.export_text()
    assert "roster 103" in out and "744" not in out


def test_pulse_header_carries_the_era_split(tmp_path):
    from memehound.config import Section
    from memehound.pulse import build_pulse
    _write_ledger(tmp_path, rows=_rows())
    cfg = Section({"data_dir": str(tmp_path),
                   "copy": {"paper_daily_sol_budget": 25.0},
                   "launch": {"tape_mb_per_day": 1000},
                   "tracker": {"ws_mb_per_day": 2000},
                   "rpc_day_call_budget": 150000})
    console = Console(record=True, width=200)
    console.print(build_pulse(str(tmp_path), cfg))
    out = console.export_text()
    # Pulse keeps the era-2 and exact-route rulers separate. There is still no
    # prior book here (page 6 is its one place).
    assert "era2 +2.00$" in out
    assert "exact +0.00$" in out
    assert "+75.00$" not in out and "closes)" not in out
    for banned in ("honest", "inflated", "fake", "pricing note",
                   "since 08-", "before 08-", "prior book"):
        assert banned not in out.lower(), banned


def test_brief_carries_the_era_split(tmp_path, monkeypatch):
    from memehound import brief
    from memehound.config import Section
    _write_ledger(tmp_path, rows=_rows())
    cfg = Section({"data_dir": str(tmp_path),
                   "copy": {}, "launch": {"enabled": False},
                   "scout": {"max_wallets": 1000, "max_sensors": 20}})
    monkeypatch.setattr(brief, "_second_chance", lambda c: [])
    monkeypatch.setattr(brief, "_leader_watch", lambda c: [])
    out = brief.render_brief(cfg, today="2026-08-05")
    assert "**pnl**: $+2.00" in out
    assert "_prior book: $+75.00_" in out
    for banned in ("honest", "inflated", "fake", "pricing note",
                   "since 08-", "before 08-"):
        assert banned not in out.lower(), banned
