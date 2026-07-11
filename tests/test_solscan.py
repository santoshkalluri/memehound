"""Solscan holder-count second source: arming, budget guard, key sharding,
defensive parsing — and the warden mark it feeds (test_positionwarden.py
covers the warden side)."""
import asyncio

from memehound import solscan as sc


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def arm(cfg, key="k1", key2="", enabled=True, **over):
    cfg._d["solscan_key"] = key
    cfg._d["solscan_key_2"] = key2
    cfg._d["solscan"]["enabled"] = enabled
    cfg._d["solscan"].update(over)
    return cfg


# ------------------------------------------------------------ arming

def test_enabled_requires_flag_and_at_least_one_key(cfg):
    assert not sc.enabled(cfg)                        # defaults: all off
    assert not sc.enabled(arm(cfg, key="", enabled=True))
    assert not sc.enabled(arm(cfg, key="k1", enabled=False))
    assert sc.enabled(arm(cfg, key="k1", enabled=True))
    assert sc.enabled(arm(cfg, key="", key2="k2"))    # slot 2 alone counts


def test_flag_off_means_no_http_and_no_budget_spend(cfg, tmp_path,
                                                    monkeypatch):
    calls = []

    async def fake(url, **kw):
        calls.append(url)
        return {}
    monkeypatch.setattr(sc.HTTP, "get_json", fake)
    b = sc.StBudget(str(tmp_path / "b.json"), 10)
    assert run(sc.holder_count(cfg, b, "MINT")) is None
    assert calls == [] and b.calls == 0


def test_budget_spent_refuses_without_http(cfg, tmp_path, monkeypatch):
    arm(cfg)

    async def boom(url, **kw):
        raise AssertionError("must not be called over budget")
    monkeypatch.setattr(sc.HTTP, "get_json", boom)
    b = sc.StBudget(str(tmp_path / "b.json"), 0)
    assert run(sc.holder_count(cfg, b, "MINT")) is None


# ------------------------------------------------------------ holder count

def test_holder_count_url_header_total_and_one_call(cfg, tmp_path,
                                                    monkeypatch):
    arm(cfg)
    seen = {}

    async def fake(url, **kw):
        seen["url"] = url
        seen["headers"] = kw.get("headers")
        return {"success": True, "data": {"total": 1234, "items": []}}
    monkeypatch.setattr(sc.HTTP, "get_json", fake)
    b = sc.StBudget(str(tmp_path / "b.json"), 10)
    assert run(sc.holder_count(cfg, b, "MINTX")) == 1234
    assert "/v2.0/token/holders?address=MINTX" in seen["url"]
    assert seen["headers"] == {"token": "k1"}         # solscan auth header
    assert b.calls == 1


def test_two_keys_shard_calls_between_both_accounts(cfg, tmp_path,
                                                    monkeypatch):
    arm(cfg, key="k1", key2="k2")
    used = []

    async def fake(url, **kw):
        used.append(kw["headers"]["token"])
        return {"total": 7}
    monkeypatch.setattr(sc.HTTP, "get_json", fake)
    b = sc.StBudget(str(tmp_path / "b.json"), 10)
    assert run(sc.holder_count(cfg, b, "M1")) == 7
    assert run(sc.holder_count(cfg, b, "M2")) == 7
    assert sorted(used) == ["k1", "k2"]               # rotation, both spent


def test_holder_total_tolerates_garbage():
    assert sc.holder_total(None) is None
    assert sc.holder_total({}) is None
    assert sc.holder_total({"data": "nope"}) is None
    assert sc.holder_total({"data": {"total": "many"}}) is None
    assert sc.holder_total({"data": {"totalHolders": 5}}) == 5
    assert sc.holder_total({"total": 9.0}) == 9
