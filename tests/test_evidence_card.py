"""Evidence card (2026-07-14): everything the bot knew at entry, stamped on
the position, rendered red-flags-first. The csdncijsnd post-mortem rule —
the kill list must be readable, not buried in logs."""
import asyncio

from memehound.models import (Position, Token, evidence_card,
                              evidence_compact, evidence_flags)
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok(**kw):
    base = dict(mint="MINT1", symbol="T", price_usd=1.0,
                liquidity_usd=50_000, vol_m5=10_000, score=80.0, safety=80,
                momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                mint_renounced=True, freeze_renounced=True)
    base.update(kw)
    return base


def killer_tok():
    """csdncijsnd's shape: every red flag lit at entry time."""
    t = Token(**tok())
    t.phase = "distribution"
    t.tape_organic = 30.0
    t.smart_buyers = {"w1"}                 # quorum 1/2
    t.first_seen_price = 0.2                # entry 1.0 -> 5x above first sight
    t.st_first_buyers = 100
    t.st_first_buyers_holding = 0
    t.st_first_buyers_sold_pct = 100.0
    return t


def pos_with(evidence, **kw):
    base = dict(mint="M", symbol="X", entry_price=1.0, qty=10.0, sol_in=0.1,
                usd_in=10.0, opened=0.0, reason="whale-fomo")
    base.update(kw)
    return Position(**base, evidence=evidence)


# ------------------------------------------------------------- blob stamp
def test_open_stamps_evidence_blob(cfg):
    t = Trader(cfg, cfg.data_dir)
    assert run(t.open(killer_tok(), 0.1, "whale-fomo", "", 80.0))
    ev = t.positions["MINT1"].evidence
    assert ev["phase"] == "distribution"
    assert ev["quorum"] == 1
    assert ev["organic"] == 30.0
    assert ev["first_seen_px"] == 0.2
    assert ev["fb_total"] == 100 and ev["fb_holding"] == 0


def test_evidence_survives_restart(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.persist = True
    assert run(t.open(killer_tok(), 0.1, "whale-fomo", "", 80.0))
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    ev = t2.positions["MINT1"].evidence
    assert ev["phase"] == "distribution" and ev["fb_holding"] == 0


def test_old_positions_without_blob_still_load():
    p = Position.from_dict({"mint": "M", "symbol": "X", "entry_price": 1.0,
                            "qty": 1.0, "sol_in": 0.1, "usd_in": 10.0,
                            "opened": 0.0, "reason": "copy:w"})
    assert p.evidence == {}
    assert evidence_compact(p) == "evidence ·unknown"
    assert evidence_card(p)                # renders, never crashes


# ------------------------------------------------------------- formatter
def test_flags_red_first_and_ordered():
    p = pos_with({"phase": "distribution", "organic": 30.0, "quorum": 1,
                  "first_seen_px": 0.2, "fb_total": 100, "fb_holding": 0})
    flags = evidence_flags(p)
    assert flags == ["phase: distribution", "buyers-in 0/100", "quorum 1/2",
                     "entry 5.0x above first sight", "organic 30<40"]
    card = evidence_card(p, price=0.57)
    assert card[0].startswith("⚠")
    assert "now -43%" in card[2]
    assert evidence_compact(p).startswith("⚠")


def test_all_unknown_renders_unknown_not_fine():
    p = pos_with({"phase": None, "organic": None, "quorum": None,
                  "first_seen_px": None, "age_min": None,
                  "fb_total": None, "fb_holding": None})
    assert evidence_flags(p) == []
    assert evidence_compact(p) == "evidence ·unknown"
    card = evidence_card(p)
    assert "·unknown" in card[2]


def test_no_flags_case_needs_known_evidence():
    p = pos_with({"phase": "markup", "organic": 80.0, "quorum": 2,
                  "first_seen_px": 0.9, "age_min": 65.0,
                  "fb_total": 100, "fb_holding": 80})
    assert evidence_flags(p) == []
    assert evidence_compact(p) == "✓ no flags at entry"
    assert "in 80/100" in evidence_card(p)[2]


def test_formatter_reads_state_dicts_too():
    # the discord pusher reads trader_state.json — plain dicts, same card
    p = pos_with({"quorum": 1}).as_dict()
    assert isinstance(p, dict)
    assert "quorum 1/2" in evidence_compact(p)
    assert "lane whale-fomo" in evidence_card(p)[1]


def test_unknowns_never_flag():
    # quorum None (unknown) is not quorum 0 — no flag, no clearance
    p = pos_with({"quorum": None, "fb_total": None, "fb_holding": None,
                  "organic": 90.0})
    assert evidence_flags(p) == []
    assert evidence_compact(p) == "✓ no flags at entry"


# ------------------------------------------------------------- top viewer
class _PanelTrader:
    def __init__(self, positions):
        self.positions = positions
        self.conv_scores = {}


def test_positions_panel_renders_selected_evidence_card():
    from rich.console import Console
    from memehound import ui
    p = pos_with({"phase": "distribution", "organic": 65.0, "quorum": 1,
                  "first_seen_px": 0.2, "age_min": 41.0,
                  "fb_total": 100, "fb_holding": 0},
                 mint="M0", symbol="csdn")
    console = Console(record=True, width=140, height=30)
    console.print(ui.positions_panel(_PanelTrader({"M0": p}), {"M0": 0.57},
                                     now=0.0, roster={}))
    out = console.export_text()
    assert "⚠" in out and "quorum 1/2" in out       # red flags lead
    assert "buyers-in 0/100" in out
    assert "lane whale-fomo" in out


def test_positions_panel_old_position_shows_no_card():
    # a pre-evidence position renders NO card (keeps the full row budget) and
    # never crashes — the card is for positions that actually carry evidence
    from rich.console import Console
    from memehound import ui
    p = Position.from_dict({"mint": "M0", "symbol": "old", "entry_price": 1.0,
                            "qty": 10.0, "sol_in": 0.1, "usd_in": 10.0,
                            "opened": 0.0, "reason": "copy:w"})
    console = Console(record=True, width=140, height=30)
    console.print(ui.positions_panel(_PanelTrader({"M0": p}), {"M0": 1.1},
                                     now=0.0, roster={}))
    out = console.export_text()
    assert "evidence" not in out and "⚠" not in out


def test_positions_panel_no_positions_no_card():
    from rich.console import Console
    from memehound import ui
    console = Console(record=True, width=140, height=30)
    console.print(ui.positions_panel(_PanelTrader({}), {}, now=0.0))
    out = console.export_text()
    assert "evidence" not in out and "⚠" not in out
