"""C1 MASTER GRADING GOVERNOR (plan-grader-overhaul-2026-08-11 §7): one
shared 100k/day call budget over every grading line.

Counter persists across restarts (governor, not meter — house rule),
allowance accrues hourly pro-rata through the UTC day, and when the budget
tightens the lines shed in strict reverse priority: miner first, always;
roster re-checks last."""
import asyncio
import calendar
import contextlib
import json
import time

import pytest

from memehound import bench, gradegovernor, revalpool, scout
from memehound.gradegovernor import CUTOFF, PRIORITY, GradeGovernor
from memehound.models import WalletEvent


def _utc(h, m=0, s=0, day="2026-08-12"):
    y, mo, d = (int(x) for x in day.split("-"))
    return calendar.timegm((y, mo, d, h, m, s))


NOON = _utc(12)


def _gov(tmp_path, budget=100_000, shares=None) -> GradeGovernor:
    return GradeGovernor(str(tmp_path / "data"), budget, shares=shares)


# ------------------------------------------------------------ ration shape


def test_allowance_accrues_hourly_pro_rata_with_headstart(tmp_path):
    g = _gov(tmp_path)
    assert g.allowed(_utc(0)) == pytest.approx(100_000 * 3600 / 86400)
    assert g.allowed(NOON) == pytest.approx(100_000 * (12 * 3600 + 3600)
                                            / 86400)
    assert g.allowed(_utc(23, 59, 59)) == pytest.approx(100_000, rel=1e-4)


def test_priority_and_cutoffs_cover_every_plan_line():
    # the plan's shed order, verbatim: roster > bench > watch > lists >
    # hunt > miner (miner sheds FIRST)
    assert PRIORITY == ("roster", "bench", "watch", "lists", "hunt", "miner")
    assert set(CUTOFF) == set(PRIORITY)
    ordered = [CUTOFF[ln] for ln in PRIORITY]
    assert ordered == sorted(ordered, reverse=True)   # strictly graduated
    assert len(set(ordered)) == len(ordered)


# ------------------------------------------------------------ shed order


def test_lines_shed_in_reverse_priority_miner_first_roster_last(tmp_path):
    g = _gov(tmp_path)
    allowed = g.allowed(NOON)
    shed_at = {}
    for spent in range(0, int(allowed) + 1000, 500):
        book = {"day": "2026-08-12", "total": spent, "lines": {}}
        g._write(book)
        for ln in PRIORITY:
            if ln not in shed_at and not g.allow(ln, now=NOON):
                shed_at[ln] = spent
    # every line eventually sheds, in exactly reverse priority order
    assert list(shed_at) == list(reversed(PRIORITY))
    assert shed_at["miner"] < shed_at["hunt"] < shed_at["lists"] \
        < shed_at["watch"] < shed_at["bench"] < shed_at["roster"]


def test_fresh_day_allows_every_line(tmp_path):
    g = _gov(tmp_path)
    for ln in PRIORITY:
        assert g.allow(ln, now=NOON)


def test_unknown_line_sheds_with_the_lowest_priority(tmp_path):
    g = _gov(tmp_path)
    g._write({"day": "2026-08-12", "total": int(g.allowed(NOON) * 0.71),
              "lines": {}})
    assert not g.allow("mystery-new-spender", now=NOON)   # miner cutoff
    assert g.allow("hunt", now=NOON)


# ------------------------------------------------------ restart survival


def test_spend_survives_restart_and_still_refuses(tmp_path):
    g = _gov(tmp_path, budget=1000)
    g.spend("miner", n=690, now=NOON)                # 0.70 * accrued ≈ 379
    assert not g.allow("miner", now=NOON)
    # a "restart": a brand-new instance over the same data_dir
    fresh = _gov(tmp_path, budget=1000)
    assert fresh.spent_today(now=NOON) == 690
    assert fresh.line_spent("miner", now=NOON) == 690
    assert not fresh.allow("miner", now=NOON)        # governor, not meter


def test_new_utc_day_resets_without_refunding_the_old_one(tmp_path):
    g = _gov(tmp_path, budget=1000)
    g.spend("roster", n=900, now=NOON)
    tomorrow = NOON + 86400
    assert g.spent_today(now=tomorrow) == 0
    assert g.allow("roster", now=tomorrow)


def test_corrupt_spent_file_reads_as_empty_never_crashes(tmp_path):
    g = _gov(tmp_path)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / gradegovernor.SPENT_FILE).write_text("{junk")
    assert g.spent_today(now=NOON) == 0
    assert g.allow("roster", now=NOON)


# ---------------------------------------------------------- per-line book


def test_per_line_spend_is_persisted_for_the_brief(tmp_path):
    # Category 3 part 1: spend is explicit calls sent, never an estimate
    g = _gov(tmp_path)
    g.spend("roster", 2, now=NOON)
    g.spend("miner", 1, now=NOON)
    g.spend("miner", 1, now=NOON)
    with open(g.spent_path, encoding="utf-8") as fh:
        book = json.load(fh)
    assert book["lines"] == {"roster": 2, "miner": 2}
    assert book["total"] == 4
    s = g.stats(now=NOON)
    assert s["spent"] == book["total"] and s["day_budget"] == 100_000


def test_hunt_share_cap_binds_even_with_total_headroom(tmp_path):
    g = _gov(tmp_path, budget=100_000, shares={"hunt": 0.15})
    g._write({"day": "2026-08-12", "total": 15_000,
              "lines": {"hunt": 15_000}})
    assert not g.allow("hunt", now=NOON)     # its 15% of the DAY is gone
    assert g.allow("lists", now=NOON)        # the day itself has headroom
    assert g.allow("roster", now=NOON)


# ------------------------------------------------------------ flag wiring


def test_for_cfg_none_while_disarmed_and_defaults(cfg):
    assert cfg.scout.master_grading_governor is False
    assert cfg.scout.grading_day_call_budget == 100_000
    assert cfg.scout.hunt_day_share == 0.15
    assert gradegovernor.for_cfg(cfg) is None


def test_for_cfg_armed_reads_knobs_and_hunt_share(cfg, monkeypatch):
    cfg._d["scout"]["master_grading_governor"] = True
    cfg._d["scout"]["grading_day_call_budget"] = 5000
    cfg._d["scout"]["hunt_day_share"] = 0.2
    monkeypatch.setitem(gradegovernor._instances, cfg.data_dir,
                        None)  # placeholder; replaced below
    gradegovernor._instances.pop(cfg.data_dir, None)
    g = gradegovernor.for_cfg(cfg)
    assert g is not None and g.day_budget == 5000
    assert g.shares == {"hunt": 0.2}
    assert gradegovernor.for_cfg(cfg) is g          # singleton


# ------------------------------------------- consumers stop when refused


class _Refuser:
    """Fake governor: refuses `line` after `grant` allowances."""

    def __init__(self, line, grant):
        self.line, self.grant = line, grant
        self.spent = []

    def allow(self, line, now=None):
        return line != self.line or self.grant > 0

    def spend(self, line, n=None, now=None):
        if line == self.line:
            self.grant -= 1
        self.spent.append(line)

    @contextlib.contextmanager
    def walk(self, line, rpc=None, now=None):
        self.spend(line)
        yield self


def _sell(w, mint, sol_in, sol_out, ts):
    return [WalletEvent(wallet=w, side="BUY", mint=mint, token_amount=1000.0,
                        sol_amount=sol_in, sig=f"b{mint}", ts=ts),
            WalletEvent(wallet=w, side="SELL", mint=mint, token_amount=1000.0,
                        sol_amount=sol_out, sig=f"s{mint}", ts=ts + 600)]


def test_revalidate_stops_at_the_roster_line(cfg, monkeypatch):
    cfg._d["scout"]["revalidate_after_h"] = 0.0001
    walked = []

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        walked.append(w)
        return _sell(w, "m", 1.0, 1.5, time.time() - 3600)

    monkeypatch.setattr(scout, "wallet_history", fake_history)
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: None)
    fake = _Refuser("roster", grant=2)
    monkeypatch.setattr(gradegovernor, "for_cfg", lambda _c: fake)
    store = scout.Store(cfg.data_dir)
    old = time.time() - 7200
    for i in range(5):
        store.wallets[f"W{i}"] = {"revalidated_at": old, "via": "winner",
                                  "net_sol": 5.0, "label": "x"}
    asyncio.run(scout.revalidate(cfg, object(), store))
    assert len(walked) == 2                       # third walk never started
    assert fake.spent == ["roster", "roster"]


def test_bench_sweep_stops_at_the_bench_line(cfg, monkeypatch):
    cfg._d["scout"]["bench_enabled"] = True
    monkeypatch.setitem(bench._instances, cfg.data_dir,
                        bench.Bench(cfg.data_dir))
    walked = []

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        walked.append(w)
        return []

    class _Pool:
        def pick(self):
            return object()

    monkeypatch.setattr(scout, "wallet_history", fake_history)
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: _Pool())
    fake = _Refuser("bench", grant=1)
    monkeypatch.setattr(gradegovernor, "for_cfg", lambda _c: fake)
    b = bench.for_cfg(cfg)
    now = time.time()
    for i in range(3):
        b.add(f"W{i}", "grade", now=now - 10 * 86400)
    store = scout.Store(cfg.data_dir)
    res = asyncio.run(scout.bench_sweep(cfg, store))
    assert res["checked"] == 1 and len(walked) == 1


def test_grade_wallets_sheds_the_rest_of_the_batch(monkeypatch):
    from types import SimpleNamespace
    from memehound import app as app_mod

    walked = []

    async def fake_history(rpc, w, max_swaps, max_tx, max_age_s,
                           tx_chunk_size=20, cache=None):
        walked.append(w)
        return [w]

    monkeypatch.setattr(app_mod, "wallet_history", fake_history)
    monkeypatch.setattr(app_mod.scout_mod, "grade",
                        lambda evs, w: SimpleNamespace(
                            wallet=w, closed_trades=4, win_rate=1.0,
                            net_sol=1.0, as_dict=lambda: {"wallet": w}))
    monkeypatch.setattr(app_mod.scout_mod, "passes", lambda *_: True)
    monkeypatch.setattr(app_mod.scout_mod, "near_miss", lambda *_: False)
    fake = _Refuser("lists", grant=1)
    monkeypatch.setattr(app_mod.gradegovernor, "for_cfg", lambda _c: fake)

    class Store:
        def graded_recently(self, w, ttl):
            return False

        def record(self, *a, **k):
            pass

        def save(self):
            pass

    fake_app = SimpleNamespace(
        cfg=SimpleNamespace(
            scout=SimpleNamespace(regrade_after_h=24, swaps_per_wallet=2),
            grade=SimpleNamespace(wallet_timeout_s=5,
                                  wallet_retry_timeout_s=5,
                                  timeout_retries=0, tx_batch_size=2)),
        rpc=SimpleNamespace(name="live"),
        store=Store())
    stats = asyncio.run(app_mod.grade_wallets(fake_app, ["A", "B", "C"],
                                              rpc=object()))
    assert walked == ["A"]                     # B and C never spent a call
    assert stats["graded"] == 1 and stats["shed"] == 2
