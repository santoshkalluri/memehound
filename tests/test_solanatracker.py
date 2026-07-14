"""SolanaTracker slow-path intel: monthly budget guard, leaderboard
nomination, first-buyer evidence — and the adoption seam that lets
st-leader passers ride the import channel."""
import asyncio
import json
import os

from memehound import solanatracker as st
from memehound.scout import Store, adopt_import_passers


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def arm(cfg, key="k", enabled=True, **over):
    cfg._d["solanatracker_key"] = key
    cfg._d["solanatracker"]["enabled"] = enabled
    cfg._d["solanatracker"].update(over)
    return cfg


# ------------------------------------------------------------ budget guard

def test_budget_allows_under_cap_and_persists(tmp_path):
    path = str(tmp_path / "st-budget.json")
    b = st.StBudget(path, 10)
    assert b.take(3)
    assert json.load(open(path)) == {"month": b._month, "calls": 3}
    fresh = st.StBudget(path, 10)          # restart: carry file survives
    assert fresh.take(7)
    assert fresh.calls == 10


def test_budget_hard_stops_at_the_monthly_cap_visibly(tmp_path):
    said = []
    b = st.StBudget(str(tmp_path / "b.json"), 2, say=said.append)
    assert b.take() and b.take()
    assert not b.take()
    assert not b.take()                     # still refused, says once
    assert sum("monthly budget" in s for s in said) == 1
    assert b.stats()["spent"]


def test_budget_month_roll_resets_the_counter(tmp_path):
    b = st.StBudget(str(tmp_path / "b.json"), 2)
    now = 1_753_000_000.0                   # some day in 2025-07
    assert b.take(2, now=now) and not b.take(now=now)
    assert b.take(now=now + 35 * 86400)     # next month: fresh budget


def test_daily_ration_blocks_visibly_and_rolls_at_utc_midnight(tmp_path):
    said = []
    b = st.StBudget(str(tmp_path / "b.json"), 100, say=said.append,
                    daily_cap=3)
    now = 1_753_000_000.0
    assert b.take(3, now=now)               # today's ration
    assert not b.take(now=now)              # blocked, month has room
    assert not b.take(now=now)              # still blocked, says once
    assert sum("daily ration" in s for s in said) == 1
    assert b.take(now=now + 86400)          # next UTC day: fresh ration
    assert b.calls == 4                     # monthly counter kept climbing


def test_daily_ration_survives_a_restart(tmp_path):
    path = str(tmp_path / "b.json")
    now = 1_753_000_000.0
    b = st.StBudget(path, 100, daily_cap=3)
    assert b.take(3, now=now)
    fresh = st.StBudget(path, 100, daily_cap=3)      # restart, same day
    assert not fresh.take(now=now)
    assert fresh.day_calls == 3


def test_reserve_keeps_ration_back_for_the_leaderboard(tmp_path):
    b = st.StBudget(str(tmp_path / "b.json"), 100, daily_cap=10)
    now = 1_753_000_000.0
    for _ in range(5):                      # bulk lane: stops at cap-5
        assert b.take(now=now, reserve=5)
    assert not b.take(now=now, reserve=5)
    assert b.take(now=now)                  # unreserved lane still fits
    assert b.day_calls == 6


def test_budget_for_defaults_to_the_dashboard_tier(cfg):
    b = st.budget_for(cfg)
    assert b.monthly_cap == 2250            # 90% of the dashboard's 2.5k/mo
    assert b.daily_cap == 75                # ~1 leaderboard + ~70 first-buyer


# ------------------------------------------------------------ arming

def test_enabled_requires_flag_and_key(cfg):
    assert not st.enabled(cfg)                       # defaults: all off
    assert not st.enabled(arm(cfg, key="", enabled=True))
    assert not st.enabled(arm(cfg, key="k", enabled=False))
    assert st.enabled(arm(cfg, key="k", enabled=True))


def test_flag_off_means_no_http_and_no_budget_spend(cfg, tmp_path,
                                                    monkeypatch):
    calls = []

    async def fake(url, **kw):
        calls.append(url)
        return {}
    monkeypatch.setattr(st.HTTP, "get_json", fake)
    b = st.StBudget(str(tmp_path / "b.json"), 10)
    assert run(st.leaderboard_wallets(cfg, b)) == []
    assert run(st.first_buyers(cfg, b, "MINT")) is None
    assert calls == [] and b.calls == 0


# ------------------------------------------------------------ leaderboard

def test_leaderboard_extracts_wallets_and_spends_one_call(cfg, tmp_path,
                                                          monkeypatch):
    arm(cfg)
    w1, w2 = "A" * 40, "B" * 40
    seen = {}

    async def fake(url, **kw):
        seen["url"] = url
        seen["headers"] = kw.get("headers")
        return {"wallets": [{"wallet": w1}, {"address": w2},
                            {"wallet": w1},            # dupe dropped
                            {"wallet": "short"},       # junk dropped
                            "not-a-dict"]}
    monkeypatch.setattr(st.HTTP, "get_json", fake)
    b = st.StBudget(str(tmp_path / "b.json"), 10)
    assert run(st.leaderboard_wallets(cfg, b)) == [w1, w2]
    assert "/v2/pnl/leaderboard/top" in seen["url"]
    assert seen["headers"] == {"x-api-key": "k"}
    assert b.calls == 1


def test_leaderboard_respects_the_spent_budget(cfg, tmp_path, monkeypatch):
    arm(cfg)

    async def boom(url, **kw):
        raise AssertionError("must not be called over budget")
    monkeypatch.setattr(st.HTTP, "get_json", boom)
    b = st.StBudget(str(tmp_path / "b.json"), 0)
    assert run(st.leaderboard_wallets(cfg, b)) == []


# ------------------------------------------------------------ first buyers

def test_first_buyer_summary_counts_holders_and_exits():
    res = [{"wallet": "W1", "held": 100, "total_buy_amount": 100,
            "total": 12.5},
           {"wallet": "W2", "held": 0, "total_buy_amount": 50,
            "total": -3.0},
           {"wallet": "W3", "held": 1, "total_buy_amount": 1000,
            "total": 40.0}]      # dust remainder <10% counts as sold
    s = st.summarize_first_buyers(res)
    assert s["first_buyers"] == 3
    assert s["holding"] == 1 and s["sold"] == 2
    assert s["sold_pct"] == 66.7
    assert s["realized_usd"] == 49.5


def test_first_buyer_summary_tolerates_garbage():
    assert st.summarize_first_buyers(None) is None
    assert st.summarize_first_buyers({}) is None
    assert st.summarize_first_buyers({"data": "nope"}) is None


def test_first_buyers_endpoint_and_evidence(cfg, tmp_path, monkeypatch):
    arm(cfg)
    seen = {}

    async def fake(url, **kw):
        seen["url"] = url
        return {"buyers": [{"wallet": "W", "held": 5,
                            "total_buy_amount": 5, "total": 1.0}]}
    monkeypatch.setattr(st.HTTP, "get_json", fake)
    b = st.StBudget(str(tmp_path / "b.json"), 10)
    s = run(st.first_buyers(cfg, b, "MINTX"))
    assert "/v2/pnl/tokens/MINTX/first-buyers" in seen["url"]
    assert s == {"first_buyers": 1, "holding": 1, "sold": 0,
                 "sold_pct": 0.0, "realized_usd": 1.0}
    assert b.calls == 1


# ------------------------------------------------------------ adoption seam

def test_st_leader_passers_ride_the_import_adoption_path(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    store = Store(cfg.data_dir)
    store.graded["W" * 40] = {
        "passed": True, "via": "st-leader", "at": 1.0,
        "closed_trades": 10, "wins": 8, "net_sol": 5.0,
        "best_multiple": 3.0, "median_hold_min": 30.0, "swaps_seen": 40}
    adopted = adopt_import_passers(store, cfg.scout)
    assert adopted == 1
    assert "W" * 40 in store.wallets


def test_st_leader_below_a_tier_stays_grade_only(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    store = Store(cfg.data_dir)
    store.graded["X" * 40] = {
        "passed": True, "via": "st-leader", "at": 1.0,
        "closed_trades": 10, "wins": 6, "net_sol": 1.0,   # < 3 SOL: not A
        "best_multiple": 2.0, "median_hold_min": 30.0, "swaps_seen": 40}
    assert adopt_import_passers(store, cfg.scout) == 0
    assert not store.wallets


def test_below_floor_passer_skipped_when_roster_full(cfg):
    # a passer at/below a full roster's net_sol floor would be adopted and
    # instantly cap-evicted by Store.add on EVERY scout run — pure churn
    os.makedirs(cfg.data_dir, exist_ok=True)
    store = Store(cfg.data_dir)
    cfg._d.setdefault("scout", {})["max_wallets"] = 2
    assert cfg.scout.max_wallets == 2
    for i, net in enumerate((20.0, 15.0)):      # full roster, floor 15
        store.wallets[f"R{i}" + "r" * 38] = {"net_sol": net}
    store.graded["L" * 40] = {
        "passed": True, "via": "import", "at": 1.0,
        "closed_trades": 10, "wins": 8, "net_sol": 5.0,   # below floor
        "best_multiple": 3.0, "median_hold_min": 30.0, "swaps_seen": 40}
    store.graded["H" * 40] = {
        "passed": True, "via": "import", "at": 1.0,
        "closed_trades": 10, "wins": 8, "net_sol": 16.0,  # beats floor
        "best_multiple": 3.0, "median_hold_min": 30.0, "swaps_seen": 40}
    assert adopt_import_passers(store, cfg.scout) == 1
    assert "H" * 40 in store.wallets            # outranks: adopted for real
    assert "L" * 40 not in store.wallets        # below floor: never churned
