"""Page-1 LANES panel: audit-tail reason counts, lane states, rendering,
and the panel-relative mouse hitboxes."""
import json
import time

import pytest
from rich.console import Console

from memehound import config, ui
from memehound.app import (_LaneReasonCache, _trade_mouse_action_after_key,
                           lane_skip_counts, lanes_snapshot)
from memehound.trader import Trader


@pytest.fixture
def cfg(tmp_path):
    c = config.load("nonexistent.yaml")
    c.as_dict()["data_dir"] = str(tmp_path)
    return c


def _audit_row(t, stage, action, decision, reason):
    return json.dumps({"t": t, "stage": stage, "action": action,
                       "decision": decision, "reason": reason})


def test_lane_skip_counts_windows_and_maps_lanes(cfg, tmp_path):
    now = time.time()
    rows = [
        _audit_row(now - 10, "copy", "skip", "skip", "entry-slip"),
        _audit_row(now - 20, "copy", "skip", "skip", "entry-slip"),
        _audit_row(now - 30, "strategy", "fresh-green", "shadow-only",
                   "regime-parked"),
        _audit_row(now - 40, "strategy", "smart-inflow", "shadow-only",
                   "below-proven-quorum"),
        _audit_row(now - 50, "launch", "probe", "shadow-only", "too-hot"),
        _audit_row(now - 60, "launch", "smart-probe", "skip",
                   "no-proven-smart-buyer"),
        # outside the 15m window: ignored
        _audit_row(now - 3600, "copy", "skip", "skip", "chasing-candle"),
        # not a skip decision: ignored
        _audit_row(now - 5, "copy", "skip", "enter", "ok"),
        # unrelated stage: ignored
        _audit_row(now - 5, "radar", "candidate", "reject", "low-liquidity"),
        "not json at all",
    ]
    (tmp_path / "decisions.jsonl").write_text("\n".join(rows) + "\n",
                                              encoding="utf-8")
    counts = lane_skip_counts(cfg, now=now)
    assert counts["copy"].most_common(1) == [("entry-slip", 2)]
    assert counts["fresh-green"]["regime-parked"] == 1
    assert counts["smart-inflow"]["below-proven-quorum"] == 1
    assert counts["launch"]["too-hot"] == 1
    assert counts["launch-smart"]["no-proven-smart-buyer"] == 1
    assert "radar" not in counts


def test_lane_reason_cache_reads_once_per_ttl(cfg, tmp_path):
    now = time.time()
    (tmp_path / "decisions.jsonl").write_text(
        _audit_row(now, "copy", "skip", "skip", "entry-slip") + "\n",
        encoding="utf-8")
    cache = _LaneReasonCache(ttl_s=10.0)
    first = cache.get(cfg, now=now)
    assert first["copy"]["entry-slip"] == 1
    # more rows appear, but within the TTL the cache does not re-read
    (tmp_path / "decisions.jsonl").write_text(
        _audit_row(now, "copy", "skip", "skip", "entry-slip") * 2,
        encoding="utf-8")
    assert cache.get(cfg, now=now + 5) is first
    assert cache.get(cfg, now=now + 11) is not first


def _seed_marks(trader, kind, n, winners=True):
    now = time.time()
    for i in range(n):
        mint = f"{kind}-{'win' if winners else 'loss'}-{i}"
        mark = trader.shadow.mark_price(kind, mint, "s", 1.0)
        price = 2.0 if winners else 0.5
        trader.shadow.force_outcome(mark, "p60", price=price,
                                    observed_at=now + 3600)
        trader.shadow.force_outcome(mark, "p240", price=price,
                                    observed_at=now + 14400)


def test_lanes_snapshot_states(cfg, tmp_path):
    t = Trader(cfg, str(tmp_path))
    reasons = {"fresh-green": __import__("collections").Counter(
        {"regime-parked": 7})}
    # warm-up: too few own-kind samples
    snap = lanes_snapshot(cfg, t, reasons)
    rows = {r["lane"]: r for r in snap["rows"]}
    assert rows["fresh-green"]["state"] == "warmup"
    assert rows["fresh-green"]["block"] == "regime ×7"
    assert rows["copy"]["state"] == "hunting"
    assert snap["book"]["open"] == 0
    # losing own-kind record -> parked; winning -> hunting
    _seed_marks(t, "fresh-green", 8, winners=False)
    snap = lanes_snapshot(cfg, t)
    assert {r["lane"]: r for r in snap["rows"]}["fresh-green"]["state"] == "parked"
    _seed_marks(t, "fresh-green", 8, winners=True)
    snap = lanes_snapshot(cfg, t)
    rows = {r["lane"]: r for r in snap["rows"]}
    assert rows["fresh-green"]["state"] == "hunting"
    # launch lane: enough winning samples -> armed
    _seed_marks(t, "launch", 12, winners=True)
    snap = lanes_snapshot(cfg, t)
    assert {r["lane"]: r for r in snap["rows"]}["launch"]["state"] == "armed"


def test_lanes_panel_renders_states_and_book(cfg, tmp_path):
    t = Trader(cfg, str(tmp_path))
    _seed_marks(t, "fresh-green", 8, winners=True)
    snap = lanes_snapshot(cfg, t)
    console = Console(width=ui.LANES_W, record=True)
    console.print(ui.lanes_panel(snap))
    out = console.export_text()
    assert "fresh-green" in out
    assert "launch-sm" in out
    assert "hunting" in out
    assert "book" in out and "0/40 open" in out


def test_build_shows_lanes_panel_only_when_wide(cfg, tmp_path):
    t = Trader(cfg, str(tmp_path))
    for width, expected in ((160, True), (120, False)):
        console = Console(width=width, height=40, record=True)
        console.print(ui.build(
            console, mode="PAPER", daemon=None, ws_live=None, pushes=0,
            sol=80.0, scan_n=1, scan_s=1.0, scan_age=None, tokens=[],
            trader=t, prices={}, feed=[], n_wallets=0, db=None,
            roster={}, breaker=None, attach_mode=True, page="trade",
            lanes=lanes_snapshot(cfg, t)))
        out = console.export_text()
        assert ("LANES" in out) is expected, width
        assert "POSITIONS" in out


def test_mouse_hitboxes_are_panel_relative_with_lanes():
    width, height = 160, 40
    panel_w = width - ui.trade_lanes_width(width)
    assert panel_w == 160 - ui.LANES_W
    top = 4 + max(5, min(12, height - 18)) + 4
    # a click on the BUY button, measured from the POSITIONS panel edge
    buy_x = max(9, panel_w - 45) + 2
    action, handled = _trade_mouse_action_after_key(
        "trade", f"\x1b[<0;{buy_x};{top + 1}M", width, height, 3,
        panel_width=panel_w)
    assert handled and action == ("buy", None, "")
    # the same click x WITHOUT the panel correction lands on the LANES panel
    lanes_x = max(9, width - 45) + 2
    action, handled = _trade_mouse_action_after_key(
        "trade", f"\x1b[<0;{lanes_x};{top + 1}M", width, height, 3,
        panel_width=panel_w)
    assert not handled and action is None
