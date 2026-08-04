"""Revalidation police pool: month-paced spare-key rations + claim labels."""
import json
import os

from memehound import revalpool
from memehound.rpc import Rpc


def _keyring(tmp_path, entries):
    path = tmp_path / "data" / "rpc-keyring.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"keys": entries}))
    return str(path)


def _fresh_pool(cfg, monkeypatch):
    monkeypatch.setattr(revalpool, "_pool", None)
    monkeypatch.setattr(revalpool, "_pool_key", None)
    return revalpool.for_cfg(cfg)


def test_claims_only_unassigned_helius_and_labels_them(cfg, monkeypatch, tmp_path):
    ring = _keyring(tmp_path, {
        "a": {"provider": "helius", "key": "k-a", "status": "alive-helius",
              "assigned_to": None},
        "taken": {"provider": "helius", "key": "k-t", "status": "alive-helius",
                  "assigned_to": "wallet-grader-shadow"},
        "alch": {"provider": "alchemy", "key": "k-x", "assigned_to": None},
        "b": {"provider": "helius", "key": "k-b", "status": "alive-helius",
              "assigned_to": ""},
    })
    cfg._d["grade"]["spare_keys"] = 2
    pool = _fresh_pool(cfg, monkeypatch)
    assert pool is not None and len(pool.rungs) == 2
    names = [n for n, _ in pool.rungs]
    assert names == ["a", "b"]                      # taken + non-helius skipped
    saved = json.loads(open(ring).read())["keys"]
    assert saved["a"]["assigned_to"] == "reval-pool"
    assert saved["b"]["assigned_to"] == "reval-pool"
    assert saved["taken"]["assigned_to"] == "wallet-grader-shadow"


def test_ration_is_month_paced_with_headroom(cfg, monkeypatch, tmp_path):
    _keyring(tmp_path, {"a": {"provider": "helius", "key": "k",
                              "status": "alive-helius", "assigned_to": None}})
    cfg._d["grade"]["spare_keys"] = 1
    pool = _fresh_pool(cfg, monkeypatch)
    assert pool.ration == int(1_000_000 / 31 * 0.80)   # 25,806 — lasts the month
    _, rpc = pool.rungs[0]
    assert rpc.day_call_budget == pool.ration
    assert rpc.fallback_url == ""       # rationed-out rung never rides public


def test_pick_falls_through_and_dries_up(cfg, monkeypatch, tmp_path):
    _keyring(tmp_path, {
        "a": {"provider": "helius", "key": "k-a", "status": "alive-helius",
              "assigned_to": None},
        "b": {"provider": "helius", "key": "k-b", "status": "alive-helius",
              "assigned_to": None},
    })
    cfg._d["grade"]["spare_keys"] = 2
    pool = _fresh_pool(cfg, monkeypatch)
    first = pool.pick()
    assert first is pool.rungs[0][1]
    # exhaust rung a -> pick moves to b; exhaust b -> None (no bursting)
    import time
    for _, rpc in pool.rungs:
        rpc._day = time.gmtime().tm_yday
    pool.rungs[0][1]._day_calls = pool.ration
    assert pool.pick() is pool.rungs[1][1]
    pool.rungs[1][1]._day_calls = pool.ration
    assert pool.pick() is None


def test_relief_valve_stretches_interval(cfg, monkeypatch, tmp_path):
    _keyring(tmp_path, {
        "a": {"provider": "helius", "key": "k-a", "status": "alive-helius",
              "assigned_to": None},
        "b": {"provider": "helius", "key": "k-b", "status": "alive-helius",
              "assigned_to": None},
    })
    cfg._d["grade"]["spare_keys"] = 2
    pool = _fresh_pool(cfg, monkeypatch)
    cap = pool.sustainable_rechecks_per_day()        # 2 x 25,806 / 30 = 1,720
    assert cap == 1720
    assert pool.effective_reval_h(6, 80) == 6.0       # small roster: unchanged
    assert pool.effective_reval_h(6, 500) == 7.0      # 500 roster: 6h -> 7h
    assert pool.effective_reval_h(6, 10_000) == 24.0  # hard ceiling


def test_pool_off_by_default(cfg, monkeypatch, tmp_path):
    _keyring(tmp_path, {"a": {"provider": "helius", "key": "k",
                              "status": "alive-helius", "assigned_to": None}})
    assert _fresh_pool(cfg, monkeypatch) is None      # spare_keys default 0


def test_day_budget_left_peek():
    rpc = Rpc("http://x", fallback_url="", day_call_budget=100)
    assert rpc.day_budget_left() == 100
    import time
    rpc._day = time.gmtime().tm_yday
    rpc._day_calls = 60
    assert rpc.day_budget_left() == 40
    rpc._day_calls = 250
    assert rpc.day_budget_left() == 0
    assert Rpc("http://x").day_budget_left() is None  # unbudgeted


def test_shadow_grader_claim_writes_label(tmp_path):
    from memehound.wallet_grader import load_spare_helius_url
    ring = tmp_path / "ring.json"
    ring.write_text(json.dumps({"keys": {
        "pooled": {"provider": "helius", "key": "k-p",
                   "assigned_to": "reval-pool"},
        "free": {"provider": "helius", "key": "k-f", "assigned_to": None},
    }}))
    url = load_spare_helius_url(str(ring))
    assert "k-f" in url                                # pooled key not stolen
    saved = json.loads(ring.read_text())["keys"]
    assert saved["free"]["assigned_to"] == "wallet-grader-shadow"
    assert saved["pooled"]["assigned_to"] == "reval-pool"
