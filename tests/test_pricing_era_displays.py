"""Honest-pricing era split on every lifetime P&L display (2026-08-05 cut).

Ledger rows stamped pricing_era>=2 booked routed (jup) prices; rows without
the stamp predate the cut and their P&L is inflated. Doctrine pinned here:
the HONEST era is the headline, the pre-era total is demoted + labeled,
never hidden, and .bak trap files are never summed.
"""
import json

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
    assert s == {"honest_usd": 2.0, "honest_closes": 2,
                 "pre_usd": 75.0, "pre_closes": 2}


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


def test_page6_era_strip_is_a_terse_date_split():
    era = {"honest_usd": 2.0, "honest_closes": 2,
           "pre_usd": 75.0, "pre_closes": 2}
    out = ui.era_money_strip(era).plain
    assert "since 08-05: $+2.00 (2 closes)" in out
    # the before-cut number is present and labeled — never hidden
    assert "before 08-05: $+75.00" in out
    # owner ruling 2026-08-05: zero narrative on screen
    for banned in ("honest", "era", "inflated", "fake", "pricing note"):
        assert banned not in out.lower(), banned


def test_page6_era_strip_says_when_split_unavailable():
    out = ui.era_money_strip(None, blended_usd=12.5).plain
    assert "no split" in out and "$+12.50" in out


def _header_text(width=220, **over):
    kwargs = dict(mode=None, daemon=True, ws_live=None, pushes=0, sol=81.0,
                  scan_n=44, scan_age=3.0, n_radar=43, n_wallets=36,
                  breaker=None, total_pnl_usd=999.0, regime=None, db=None,
                  page="trade", compact=False, width=width)
    kwargs.update(over)
    console = Console(record=True, width=width)
    console.print(ui.header_bar(**kwargs))
    return console.export_text()


def test_header_headlines_since_cut_and_demotes_before():
    era = {"honest_usd": 2.0, "honest_closes": 2,
           "pre_usd": 2457.0, "pre_closes": 5000}
    out = _header_text(era=era)
    assert "since 08-05 $+2.00/2" in out
    assert "before 08-05 $+2,457" in out
    # the blended total must NOT headline anymore; zero narrative on screen
    assert "total pnl" not in out
    for banned in ("honest", "era", "inflated", "fake"):
        assert banned not in out.lower(), banned


def test_header_without_era_split_keeps_legacy_total():
    out = _header_text(era=None)
    assert "total pnl $+999.00" in out


def test_header_c_counts_the_copy_roster_not_every_streamed_wallet():
    """`c 744` incident (owner 2026-08-05): len(tracker.wallets) includes
    the 600-wallet watch tier + sensors + slow — the header's c must be
    the copy roster (tracked.json) the operator measures against the cap."""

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
    assert "c103" in out and "c744" not in out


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
    assert "since 08-05: +2.00$" in out and "(2 closes)" in out
    assert "before 08-05: +75.00$" in out
    for banned in ("honest", "inflated", "fake", "pricing note"):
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
    assert "**P&L**: since 08-05: $+2.00 (2 closes)" in out
    assert "before 08-05: $+75.00" in out
    for banned in ("honest", "inflated", "fake", "pricing note"):
        assert banned not in out.lower(), banned
