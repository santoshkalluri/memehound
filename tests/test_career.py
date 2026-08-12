"""B2 CAREER MEMORY (plan-grader-overhaul-2026-08-11 item 2): a wallet whose
stored history shows net >= +10 SOL over >= 30 closed trades lifetime is a
career wallet — failing a re-grade sends it to the BENCH tagged veteran,
never anything harsher. Computed from disk (graded-history.jsonl +
wallet-events.db), zero API cost."""
import asyncio
import json
import os
import time

import pytest

from memehound import bench, career, revalpool, scout
from memehound.models import WalletEvent
from memehound.scout import Store, bench_sweep
from memehound.walletcache import WalletCache

NOW = 1_800_000_000.0
DAY = 86400.0


@pytest.fixture(autouse=True)
def _fresh_career_cache():
    career._cache.clear()
    yield
    career._cache.clear()


def _write_history(cfg, rows):
    os.makedirs(cfg.data_dir, exist_ok=True)
    path = os.path.join(cfg.data_dir, career.HISTORY_FILE)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def _row(w, t, net, closes):
    return {"t": t, "ev": "grade", "wallet": w, "net_sol": net,
            "closed_trades": closes}


# ----------------------------------------------------- history evidence


def test_single_qualifying_window_is_a_career(cfg):
    _write_history(cfg, [_row("VET", NOW, 12.0, 35)])
    assert career.is_career(cfg, "VET") is True


def test_below_either_bar_is_not_a_career(cfg):
    _write_history(cfg, [_row("RICHFEW", NOW, 50.0, 10),      # closes short
                         _row("BUSYPOOR", NOW, 2.0, 80)])     # net short
    assert career.is_career(cfg, "RICHFEW") is False
    assert career.is_career(cfg, "BUSYPOOR") is False


def test_disjoint_windows_add_up_to_a_career(cfg):
    # two grade windows 31 days apart measure disjoint periods: 6+6 SOL
    # over 16+16 closes = a 12/32 lifetime — career
    _write_history(cfg, [_row("STEADY", NOW - 31 * DAY, 6.0, 16),
                         _row("STEADY", NOW, 6.0, 16)])
    assert career.is_career(cfg, "STEADY") is True


def test_overlapping_windows_never_double_count(cfg):
    # the same hot month re-graded daily must not sum into a fake career:
    # rows 1 day apart overlap 29/30 days, so only the first counts
    rows = [_row("ONEMONTH", NOW - i * DAY, 6.0, 16) for i in range(9, -1, -1)]
    _write_history(cfg, rows)
    assert career.is_career(cfg, "ONEMONTH") is False


def test_unknown_wallet_is_not_a_career(cfg):
    assert career.is_career(cfg, "NEVERSEEN") is False


def test_knobs_come_from_config(cfg):
    _write_history(cfg, [_row("SMALL", NOW, 3.0, 12)])
    assert career.is_career(cfg, "SMALL") is False
    cfg._d["scout"]["career_min_net_sol"] = 2.0
    cfg._d["scout"]["career_min_closes"] = 10
    assert career.is_career(cfg, "SMALL") is True


def test_config_defaults(cfg):
    assert cfg.scout.career_min_net_sol == 10.0
    assert cfg.scout.career_min_closes == 30


# ------------------------------------------------- wallet-events.db leg


def _closed_win(w, mint, ts, sol_in=1.0, sol_out=1.5):
    return [{"mint": mint, "side": "BUY", "token_amount": 1000.0,
             "sol_amount": sol_in, "ts": ts},
            {"mint": mint, "side": "SELL", "token_amount": 1000.0,
             "sol_amount": sol_out, "ts": ts + 600}]


def test_cache_lifetime_grade_is_a_career_leg(cfg, tmp_path):
    cache = WalletCache(str(tmp_path / "wallet-events.db"))
    now = time.time()
    for i in range(32):        # 32 closed wins, +0.5 each = +16 SOL
        cache.add_events("VET", f"sig{i}",
                         _closed_win("VET", f"m{i}", now - (i + 1) * 3600))
    assert career.is_career(cfg, "VET", cache=cache) is True
    assert career.is_career(cfg, "THIN", cache=cache) is False
    cache.close()


# ----------------------------------------------- the veteran rule, wired


def _bad_events(w, now):
    # one closed trade bleeding -2 SOL: instant demotion (BLEED_SOL)
    return [WalletEvent(wallet=w, side="BUY", mint="m", token_amount=1000.0,
                        sol_amount=2.5, sig="b", ts=now - 3600),
            WalletEvent(wallet=w, side="SELL", mint="m", token_amount=1000.0,
                        sol_amount=0.5, sig="s", ts=now - 3000)]


def test_demoted_career_wallet_lands_benched_as_veteran(cfg, monkeypatch):
    """Career + fail -> bench with veteran=true, never dropped-and-forgotten
    (the row survives; legacy flag-off behavior deleted every trace)."""
    cfg._d["scout"]["bench_enabled"] = True
    monkeypatch.setitem(bench._instances, cfg.data_dir,
                        bench.Bench(cfg.data_dir))
    _write_history(cfg, [_row("VET", NOW, 12.0, 35)])

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        return _bad_events(w, time.time())

    monkeypatch.setattr(scout, "wallet_history", fake_history)
    store = Store(cfg.data_dir)
    store.wallets["VET"] = {"net_sol": 12.0, "via": "winner",
                            "revalidated_at": 0.0, "graded_at": 0.0}
    out = asyncio.run(scout.revalidate(cfg, None, store))
    assert [(w, a) for w, a, _ in out] == [("VET", "demoted")]
    assert "VET" not in store.wallets
    b = bench.for_cfg(cfg)
    assert b.wallets["VET"]["veteran"] is True
    assert b.wallets["VET"]["from"] == "roster"


def test_bench_fail_tags_a_career_wallet_veteran(cfg, monkeypatch):
    cfg._d["scout"]["bench_enabled"] = True
    monkeypatch.setitem(bench._instances, cfg.data_dir,
                        bench.Bench(cfg.data_dir))
    _write_history(cfg, [_row("VET", NOW, 12.0, 35)])

    class _Pool:
        def pick(self):
            return object()

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        return _bad_events(w, time.time())

    monkeypatch.setattr(scout, "wallet_history", fake_history)
    monkeypatch.setattr(revalpool, "for_cfg", lambda _cfg: _Pool())
    b = bench.for_cfg(cfg)
    b.add("VET", "roster", now=time.time() - 10 * DAY)      # long overdue
    b.add("NOBODY", "grade", now=time.time() - 10 * DAY)
    store = Store(cfg.data_dir)
    res = asyncio.run(bench_sweep(cfg, store))
    assert res["failed"] == 2
    assert b.wallets["VET"]["veteran"] is True              # stays, tagged
    assert b.wallets["NOBODY"]["veteran"] is False          # no career, no tag
    assert b.wallets["VET"]["fails_in_a_row"] == 1          # clock still runs


# ------------------------------------------------------- index hygiene


def test_history_index_refreshes_after_the_floor(cfg, monkeypatch):
    _write_history(cfg, [_row("LATE", NOW, 1.0, 5)])
    assert career.is_career(cfg, "LATE") is False
    _write_history(cfg, [_row("LATE", NOW + 40 * DAY, 12.0, 35)])
    # inside the refresh floor the stale index still answers False…
    assert career.is_career(cfg, "LATE") is False
    # …after the floor, the grown file is re-scanned
    path = os.path.join(cfg.data_dir, career.HISTORY_FILE)
    career._cache[path]["built"] -= career.REFRESH_FLOOR_S + 1
    assert career.is_career(cfg, "LATE") is True
