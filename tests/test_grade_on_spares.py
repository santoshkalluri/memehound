"""C2 GRADING OFF THE PAID KEY (plan-grader-overhaul-2026-08-11 §7):
behind scout.grade_on_spares, every grading walk rides the reval-pool
spare Helius keys (gTFA fast path intact) with the Alchemy grader key as
overflow; the paid key is grading's LAST RESORT — roster revalidation
only, never routine. Pool + overflow dry = non-roster work sheds."""
import asyncio
from types import SimpleNamespace

import pytest

from memehound import revalpool, scout


class _Pool:
    def __init__(self, rung=None):
        self.rung = rung
        self.picks = 0

    def pick(self):
        self.picks += 1
        return self.rung


@pytest.fixture()
def walked(monkeypatch):
    """Capture (rpc, wallet) for every grading walk; no network."""
    calls = []

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        calls.append((rpc, w))
        return []

    monkeypatch.setattr(scout, "wallet_history", fake_history)
    return calls


def _run_scout(cfg, store, wallets):
    return asyncio.run(scout.run_scout(
        cfg, SimpleNamespace(name="paid"), [], store,
        launch_buyers=list(wallets)))


def test_flag_defaults_off_and_legacy_routing(cfg, walked, monkeypatch):
    assert cfg.scout.grade_on_spares is False
    seen = []
    monkeypatch.setattr(revalpool, "for_cfg",
                        lambda _c: seen.append(1) or None)
    store = scout.Store(cfg.data_dir)
    _run_scout(cfg, store, ["W1LAUNCHBUYERAAAAAAAAAAAAAAAAAA"])
    # legacy: the walk rides the caller's rpc; the pool is never consulted
    assert [r.name for r, _ in walked] == ["paid"]
    assert not seen


def test_run_scout_walks_ride_the_spare_pool(cfg, walked, monkeypatch):
    cfg._d["scout"]["grade_on_spares"] = True
    rung = SimpleNamespace(name="spare-rung")
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: _Pool(rung))
    store = scout.Store(cfg.data_dir)
    _run_scout(cfg, store, ["W1LAUNCHBUYERAAAAAAAAAAAAAAAAAA"])
    assert [r.name for r, _ in walked] == ["spare-rung"]


def test_run_scout_dry_pool_overflows_to_the_alchemy_grader(cfg, walked,
                                                            monkeypatch):
    cfg._d["scout"]["grade_on_spares"] = True
    cfg._d["alchemy"]["grader_url"] = "https://alchemy.example/v2/KEY"
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: _Pool(None))
    store = scout.Store(cfg.data_dir)
    _run_scout(cfg, store, ["W1LAUNCHBUYERAAAAAAAAAAAAAAAAAA"])
    assert len(walked) == 1
    assert walked[0][0].url == "https://alchemy.example/v2/KEY"


def test_run_scout_sheds_when_pool_and_overflow_are_dry(cfg, walked,
                                                        monkeypatch):
    cfg._d["scout"]["grade_on_spares"] = True
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: _Pool(None))
    store = scout.Store(cfg.data_dir)
    grades = _run_scout(cfg, store, ["W1LAUNCHBUYERAAAAAAAAAAAAAAAAAA"])
    assert walked == []                     # the paid key was NEVER walked
    assert grades == []
    assert "W1LAUNCHBUYERAAAAAAAAAAAAAAAAAA" not in store.graded


# --------------------------------------------------------- grade_wallets


def _fake_app(monkeypatch, cfg, calls):
    from memehound import app as app_mod

    async def fake_history(rpc, w, max_swaps, max_tx, max_age_s,
                           tx_chunk_size=20, cache=None):
        calls.append((rpc, w))
        return [w]

    monkeypatch.setattr(app_mod, "wallet_history", fake_history)
    monkeypatch.setattr(app_mod.scout_mod, "grade",
                        lambda evs, w: SimpleNamespace(
                            wallet=w, closed_trades=4, win_rate=1.0,
                            net_sol=1.0, as_dict=lambda: {"wallet": w}))
    monkeypatch.setattr(app_mod.scout_mod, "passes", lambda *_: True)
    monkeypatch.setattr(app_mod.scout_mod, "near_miss", lambda *_: False)

    class Store:
        def graded_recently(self, w, ttl):
            return False

        def record(self, *a, **k):
            pass

        def save(self):
            pass

    return app_mod, SimpleNamespace(cfg=cfg,
                                    rpc=SimpleNamespace(name="paid"),
                                    store=Store())


def test_grade_wallets_rides_the_pool_then_sheds_dry(cfg, monkeypatch):
    cfg._d["scout"]["grade_on_spares"] = True
    calls = []
    app_mod, fake_app = _fake_app(monkeypatch, cfg, calls)
    rung = SimpleNamespace(name="spare-rung")
    pool = _Pool(rung)
    monkeypatch.setattr(app_mod.revalpool, "for_cfg", lambda _c: pool)

    stats = asyncio.run(app_mod.grade_wallets(
        fake_app, ["A", "B"], rpc=SimpleNamespace(name="paid-grade-url")))
    assert [r.name for r, _ in calls] == ["spare-rung", "spare-rung"]
    assert stats["graded"] == 2 and stats["shed"] == 0

    pool.rung = None                        # every key ration now dry
    calls.clear()
    stats = asyncio.run(app_mod.grade_wallets(
        fake_app, ["C", "D", "E"], rpc=SimpleNamespace(name="paid")))
    assert calls == []                      # the paid key stayed cold
    assert stats["graded"] == 0 and stats["shed"] == 3


def test_grade_wallets_dry_pool_uses_the_alchemy_overflow(cfg, monkeypatch):
    cfg._d["scout"]["grade_on_spares"] = True
    cfg._d["alchemy"]["grader_url"] = "https://alchemy.example/v2/KEY"
    calls = []
    app_mod, fake_app = _fake_app(monkeypatch, cfg, calls)
    monkeypatch.setattr(app_mod.revalpool, "for_cfg", lambda _c: _Pool(None))
    stats = asyncio.run(app_mod.grade_wallets(
        fake_app, ["A"], rpc=SimpleNamespace(name="paid")))
    assert stats["graded"] == 1
    assert calls[0][0].url == "https://alchemy.example/v2/KEY"


def test_grade_wallets_flag_off_keeps_the_caller_rpc(cfg, monkeypatch):
    calls = []
    app_mod, fake_app = _fake_app(monkeypatch, cfg, calls)
    monkeypatch.setattr(app_mod.revalpool, "for_cfg",
                        lambda _c: (_ for _ in ()).throw(
                            AssertionError("pool consulted while off")))
    stats = asyncio.run(app_mod.grade_wallets(
        fake_app, ["A"], rpc=SimpleNamespace(name="grade-url")))
    assert stats["graded"] == 1
    assert calls[0][0].name == "grade-url"
