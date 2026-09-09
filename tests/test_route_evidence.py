"""Read-only route linkage keeps quotes, marks and probe history distinct."""
import copy
import json
from types import SimpleNamespace

import pytest

from memehound.trader import Trader


MINT = "ROUTE-EVIDENCE"
NOW = 1_800_000_000.0


def reader():
    trader = Trader.__new__(Trader)
    trader.positions = {MINT: SimpleNamespace(qty=10.0, decimals=6)}
    trader.micro_bags = {}
    trader._primed_route_quotes = {
        MINT: (10_000_000, {"outAmount": "100000000"}, NOW - 1)}
    trader._route_px = {MINT: (1.0, NOW - 1)}
    trader.cfg = SimpleNamespace(
        exits=SimpleNamespace(bag_probe_interval_min=10))
    return trader


def test_position_snapshot_is_detached_and_keeps_amount_scope():
    trader = reader()
    before = copy.deepcopy(trader._primed_route_quotes)
    snapshot = trader.route_evidence(MINT, NOW)
    quote = snapshot["position_quote"]
    assert quote["amount_raw"] == 10_000_000
    assert quote["out_amount_raw"] == 100_000_000
    assert quote["output_mint"] == "So11111111111111111111111111111111111111112"
    assert quote["observed_at"] == NOW - 1
    assert quote["age_s"] == 1
    assert quote["provider_at"] is None
    assert quote["current_amount_matches"] is True
    assert quote["fresh"] is True
    assert quote["usable_for_current_amount"] is True
    mark = snapshot["cached_route_mark"]
    assert mark["amount_raw"] is None
    assert mark["size_scope"] == "unknown"
    assert mark["fresh"] is True
    quote["out_amount_raw"] = 3
    assert trader._primed_route_quotes == before
    assert trader.positions[MINT].qty == 10.0
    json.dumps(snapshot, allow_nan=False)


def test_old_quote_and_mark_remain_history_but_are_not_fresh():
    trader = reader()
    trader._primed_route_quotes[MINT] = (
        10_000_000, {"outAmount": "100000000"}, NOW - 61)
    trader._route_px[MINT] = (1.0, NOW - 61)
    snapshot = trader.route_evidence(MINT, NOW)
    assert snapshot["position_quote"]["fresh"] is False
    assert snapshot["position_quote"]["usable_for_current_amount"] is False
    assert snapshot["cached_route_mark"]["fresh"] is False
    assert snapshot["cached_route_mark"]["price_usd"] == 1.0


def test_changed_quantity_never_claims_current_full_position_quote():
    trader = reader()
    trader.positions[MINT].qty = 5.0
    quote = trader.route_evidence(MINT, NOW)["position_quote"]
    assert quote["current_amount_raw"] == 5_000_000
    assert quote["current_amount_matches"] is False
    assert quote["usable_for_current_amount"] is False
    assert quote["amount_raw"] == 10_000_000


@pytest.mark.parametrize("bad", [True, -1, 0, 1.5, "1.0", "-1", "1e9",
                                "9" * 21, 2 ** 64, float("nan")])
def test_invalid_quote_raw_amount_is_not_executable_evidence(bad):
    trader = reader()
    trader._primed_route_quotes[MINT] = (bad, {"outAmount": "1"}, NOW - 1)
    assert "position_quote" not in trader.route_evidence(MINT, NOW)


@pytest.mark.parametrize("bad", [True, -1, 0, 1.5, "0", "NaN", 2 ** 64])
def test_bad_or_zero_quote_output_stays_unknown_never_dead(bad):
    trader = reader()
    trader._primed_route_quotes[MINT] = (
        10_000_000, {"outAmount": bad}, NOW - 1)
    quote = trader.route_evidence(MINT, NOW)["position_quote"]
    assert quote["status"] == "unknown"
    assert quote["out_amount_raw"] is None
    assert quote["usable_for_current_amount"] is False


@pytest.mark.parametrize("bad", [-1, 0, True, NOW + 1,
                                float("nan"), float("inf")])
def test_invalid_observation_time_cannot_be_fresh(bad):
    trader = reader()
    trader._primed_route_quotes[MINT] = (
        10_000_000, {"outAmount": "1"}, bad)
    trader._route_px[MINT] = (1.0, bad)
    snapshot = trader.route_evidence(MINT, NOW)
    for row in snapshot.values():
        assert row["observed_at"] is None
        assert row["age_s"] is None
        assert row["fresh"] is False
    json.dumps(snapshot, allow_nan=False)


def test_legacy_bag_route_and_price_are_not_probe_evidence():
    trader = reader()
    trader.micro_bags[MINT] = {
        "mint": MINT, "route": "alive", "probe_t": NOW - 1,
        "last_px": 5.0, "last_px_t": NOW}
    assert "bag_probe" not in trader.route_evidence(MINT, NOW)


def test_only_currently_held_mints_expose_route_caches():
    trader = reader()
    trader.positions.clear()
    assert trader.route_evidence(MINT, NOW) == {}


def bagged(cfg):
    trader = Trader(cfg, cfg.data_dir)
    trader.micro_bags[MINT] = {
        "mint": MINT, "symbol": "R", "qty": 10.0, "qty_raw": 10_000_000,
        "decimals": 6,
        "entry_price": 1.0, "keep_px": 1.0, "peak": 1.0,
        "last_px": 1.0, "last_px_t": NOW - 10, "t": NOW - 100,
        "from": "test", "kind": "micro", "route": "alive", "probe_t": 0}
    return trader, trader.micro_bags[MINT]


def test_bag_probe_publishes_after_checkpoint_and_survives_normal_save(
        cfg, monkeypatch):
    trader, bag = bagged(cfg)
    original = trader._append_bag_probe_checkpoint

    def checkpoint(value):
        assert "bag_probe" not in trader.route_evidence(MINT, NOW)
        original(value)

    monkeypatch.setattr(trader, "_append_bag_probe_checkpoint", checkpoint)
    monkeypatch.setattr("memehound.trader.time.time", lambda: NOW - 1)
    trader._commit_bag_route_verdict(bag, "alive", 2.0)
    probe = trader.route_evidence(MINT, NOW)["bag_probe"]
    assert probe["status"] == "alive"
    assert probe["price_usd"] == 2.0
    assert probe["source"] == "trader-exit-route-probe"
    assert probe["observed_at"] == NOW - 1
    assert probe["provider_at"] is None
    assert probe["amount_raw"] is None
    assert probe["size_scope"] == "descending-ladder-size-unknown"
    assert probe["fresh"] is True
    trader.save()
    restarted = Trader(cfg, cfg.data_dir)
    assert restarted.route_evidence(MINT, NOW)["bag_probe"] == probe
    assert restarted.route_evidence(MINT, NOW + 601)["bag_probe"]["fresh"] is False


def test_positive_mark_cannot_rewrite_explicit_probe_status(cfg, monkeypatch):
    trader, bag = bagged(cfg)
    monkeypatch.setattr("memehound.trader.time.time", lambda: NOW - 1)
    trader._commit_bag_route_verdict(bag, "dead", 0.0)
    bag.update(route="alive", last_px=3.0, last_px_t=NOW)
    bag.pop("no_route_since", None)
    probe = trader.route_evidence(MINT, NOW)["bag_probe"]
    assert probe["status"] == "dead"
    assert probe["price_usd"] is None


def test_failed_bag_checkpoint_does_not_publish_probe(cfg, monkeypatch):
    trader, bag = bagged(cfg)
    before = copy.deepcopy(bag)

    def fail(_value):
        raise OSError("checkpoint unavailable")

    monkeypatch.setattr(trader, "_append_bag_probe_checkpoint", fail)
    with pytest.raises(OSError, match="checkpoint unavailable"):
        trader._commit_bag_route_verdict(bag, "alive", 2.0)
    assert bag == before
    assert "bag_probe" not in trader.route_evidence(MINT, NOW)


def test_unknown_probe_replaces_old_positive_history_without_false_death(
        cfg, monkeypatch):
    trader, bag = bagged(cfg)
    monkeypatch.setattr("memehound.trader.time.time", lambda: NOW - 2)
    trader._commit_bag_route_verdict(bag, "alive", 2.0)
    monkeypatch.setattr("memehound.trader.time.time", lambda: NOW - 1)
    trader._commit_bag_route_verdict(bag, "unknown", 0.0)
    probe = trader.route_evidence(MINT, NOW)["bag_probe"]
    assert probe["status"] == "unknown"
    assert probe["price_usd"] is None
    assert probe["observed_at"] == NOW - 1
    assert probe["fresh"] is True


@pytest.mark.parametrize("verdict, price", [("alive", 3.0), ("dead", 0.0),
                                           ("unknown", 0.0)])
def test_checkpoint_alone_restores_complete_bag(cfg, monkeypatch, verdict, price):
    trader, bag = bagged(cfg)
    monkeypatch.setattr("memehound.trader.time.time", lambda: NOW - 2)
    trader._commit_bag_route_verdict(bag, "alive", 2.0)
    trader.save()
    monkeypatch.setattr("memehound.trader.time.time", lambda: NOW - 1)
    trader._commit_bag_route_verdict(bag, verdict, price)
    restarted = Trader(cfg, cfg.data_dir)
    assert restarted.micro_bags[MINT] == bag
    assert restarted.route_evidence(MINT, NOW) == trader.route_evidence(MINT, NOW)


def test_legacy_replayed_probe_does_not_make_old_saved_observation_current(
        cfg, monkeypatch):
    trader, bag = bagged(cfg)
    monkeypatch.setattr("memehound.trader.time.time", lambda: NOW - 2)
    trader._commit_bag_route_verdict(bag, "alive", 2.0)
    trader.save()
    # Old journals carry verdict/time without the Category 2 observation.
    with open(trader._bag_probe_checkpoint_path(), "w") as journal:
        journal.write(json.dumps({"v": 1, "mint": MINT, "probe_t": NOW - 1,
                                  "route": "dead", "no_route_since": NOW - 1}) + "\n")
    restarted = Trader(cfg, cfg.data_dir)
    probe = restarted.route_evidence(MINT, NOW)["bag_probe"]
    assert probe["status"] == "alive"
    assert probe["observed_at"] == NOW - 2
    assert probe["superseded"] is True
    assert probe["fresh"] is False
    assert probe["latest_probe_at"] == NOW - 1


def test_corrupt_bag_probe_is_json_safe_and_not_fresh():
    trader = reader()
    trader.micro_bags[MINT] = {
        "category2_route_probe": {
            "status": [], "price_usd": float("inf"),
            "observed_at": float("nan")}}
    probe = trader.route_evidence(MINT, NOW)["bag_probe"]
    assert probe["status"] == "unknown"
    assert probe["fresh"] is False
    json.dumps(probe, allow_nan=False)


def test_probe_timestamp_mismatch_is_history_not_current(cfg, monkeypatch):
    trader, bag = bagged(cfg)
    monkeypatch.setattr("memehound.trader.time.time", lambda: NOW - 1)
    trader._commit_bag_route_verdict(bag, "alive", 2.0)
    bag["probe_t"] = NOW - 2
    probe = trader.route_evidence(MINT, NOW)["bag_probe"]
    assert probe["observed_at"] == NOW - 1
    assert probe["fresh"] is False
    assert probe["probe_timestamp_matches"] is False
