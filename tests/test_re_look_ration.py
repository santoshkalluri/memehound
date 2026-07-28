"""Re-look hourly ration (2026-07-28): since the daily cap went 8->24 on
07-22, all 24 entries were spent by 06:00-14:00 local every single day
(ledger: last three days burned out by 07:00/09:00/07:00) — the flat cap
made re-look a US-night-only lane. copy.re_look_ration "hourly" accrues
the cap pro-rata through the local day with a 1-hour headstart, mirroring
copy.paper_budget_ration. Legacy "day" keeps the flat cap."""
import time

from memehound.trader import Trader


def lt(hour, minute=0):
    """A local struct_time at hour:minute (only hour/min are read)."""
    base = list(time.localtime())
    base[3], base[4] = hour, minute
    return time.struct_time(base)


def make(cfg, ration=None, per_day=24):
    cfg.copy._d["re_look_per_day"] = per_day
    if ration is not None:
        cfg.copy._d["re_look_ration"] = ration
    return Trader(cfg, cfg.data_dir)


def test_legacy_day_ration_is_flat(cfg):
    t = make(cfg)                                # code default = "day"
    assert t._re_look_allowance(lt(0, 0)) == 24
    assert t._re_look_allowance(lt(23, 59)) == 24


def test_hourly_accrual_with_headstart(cfg):
    t = make(cfg, ration="hourly")
    assert t._re_look_allowance(lt(0, 0)) == 1   # headstart hour
    assert t._re_look_allowance(lt(5, 0)) == 6   # 6/24 of the day accrued
    assert t._re_look_allowance(lt(11, 0)) == 12
    assert t._re_look_allowance(lt(23, 0)) == 24  # full cap by the last hour


def test_hourly_never_exceeds_cap(cfg):
    t = make(cfg, ration="hourly")
    assert t._re_look_allowance(lt(23, 59)) == 24


def test_partial_hours_accrue(cfg):
    t = make(cfg, ration="hourly")
    # 2:30 + 1h headstart = 3.5/24 of 24 = 3.5 -> floor 3
    assert t._re_look_allowance(lt(2, 30)) == 3


def test_spent_counter_blocks_until_more_accrues(cfg):
    t = make(cfg, ration="hourly")
    t.relook_count = 6
    assert t.relook_count >= t._re_look_allowance(lt(5, 0))    # capped now
    assert t.relook_count < t._re_look_allowance(lt(8, 0))     # re-accrued
