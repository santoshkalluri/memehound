"""Midday ration ease (2026-07-28): with copy.paper_budget_ration "hourly"
the paper lane rode the pro-rata allowance line PINNED all morning (slack
0.1-1.2 SOL from 00:00 through 12:00 local on 07-28, 165 size-too-small
skips, morning stakes ~half the evening's) while the DAY finished at only
58/75 SOL — a smoothing problem, not a total-budget shortage. The fix lets
the hourly accrual borrow copy.paper_ration_borrow_h hours ahead inside the
SAME daily total: allowance = budget * (elapsed_h + 1 + borrow_h) / 24,
clamped at the full budget. 0 = legacy headstart-only. Live mode and ration
"none" are untouched."""
import time as _t

from memehound.trader import Trader


def _at(monkeypatch, hh, mm):
    lt = _t.struct_time((2026, 7, 28, hh, mm, 0, 1, 209, -1))
    monkeypatch.setattr("memehound.trader.time.localtime", lambda: lt)


def test_legacy_default_keeps_one_hour_headstart(cfg, monkeypatch):
    cfg._d["copy"]["paper_budget_ration"] = "hourly"
    t = Trader(cfg, cfg.data_dir)
    _at(monkeypatch, 6, 30)
    want = cfg.copy.paper_daily_sol_budget * (6.5 + 1.0) / 24
    assert abs(t._day_budget_allowance() - want) < 1e-6


def test_borrow_hours_extend_the_accrual(cfg, monkeypatch):
    cfg._d["copy"]["paper_budget_ration"] = "hourly"
    cfg._d["copy"]["paper_ration_borrow_h"] = 2
    t = Trader(cfg, cfg.data_dir)
    _at(monkeypatch, 6, 30)
    want = cfg.copy.paper_daily_sol_budget * (6.5 + 1.0 + 2.0) / 24
    assert abs(t._day_budget_allowance() - want) < 1e-6


def test_borrow_never_exceeds_the_day_budget(cfg, monkeypatch):
    # day boundary: 23:30 + 1h headstart + 2h borrow would be 26.5/24 —
    # the clamp holds the SAME 75-SOL daily total, only smoothed
    cfg._d["copy"]["paper_budget_ration"] = "hourly"
    cfg._d["copy"]["paper_ration_borrow_h"] = 2
    t = Trader(cfg, cfg.data_dir)
    _at(monkeypatch, 23, 30)
    assert t._day_budget_allowance() == cfg.copy.paper_daily_sol_budget
    _at(monkeypatch, 21, 0)          # first clamped minute: (21+1+2)/24 = 1.0
    assert t._day_budget_allowance() == cfg.copy.paper_daily_sol_budget


def test_midnight_restarts_the_accrual(cfg, monkeypatch):
    # after the local-day rollover the allowance drops back to the small
    # early-morning ration (borrow included) — no carry-over of yesterday
    cfg._d["copy"]["paper_budget_ration"] = "hourly"
    cfg._d["copy"]["paper_ration_borrow_h"] = 2
    t = Trader(cfg, cfg.data_dir)
    _at(monkeypatch, 0, 0)
    want = cfg.copy.paper_daily_sol_budget * 3.0 / 24
    assert abs(t._day_budget_allowance() - want) < 1e-6


def test_ration_none_ignores_borrow(cfg, monkeypatch):
    cfg._d["copy"]["paper_ration_borrow_h"] = 2
    t = Trader(cfg, cfg.data_dir)          # default ration "none"
    _at(monkeypatch, 0, 30)
    assert t._day_budget_allowance() == cfg.copy.paper_daily_sol_budget


def test_live_mode_keeps_the_flat_live_cap(cfg, monkeypatch):
    cfg._d["copy"]["paper_budget_ration"] = "hourly"
    cfg._d["copy"]["paper_ration_borrow_h"] = 2

    class Executor:
        pass

    t = Trader(cfg, cfg.data_dir, executor=Executor())
    _at(monkeypatch, 0, 30)
    assert t._day_budget_allowance() == cfg.copy.daily_sol_budget
