"""Local observation contract: bounded evidence, honest gaps and freshness."""
import json

import pytest


def history(tmp_path, **kwargs):
    from memehound.opportunity_history import OpportunityHistory
    return OpportunityHistory(tmp_path, **kwargs)


def tick(price=10.0, receipt=100.5, event=None, **extra):
    return {"price_usd": price, "received_at": receipt,
            "event_at": receipt if event is None else event,
            "block_number": 10, "source": "fomo-prices-fast", **extra}


def bar(second=100, price=10.0, **extra):
    return {"mint": "A", "second": second, "open": price, "high": price,
            "low": price, "close": price, "observations": 1,
            "first_received_at": second + .1, "last_received_at": second + .1,
            "first_event_at": second + .1, "last_event_at": second + .1,
            "first_block": 10, "last_block": 10, "volume_usd": None,
            "source": "fomo-prices-fast", **extra}


def payload(observations=None, bars=None, **extra):
    result = {"updated_at": 101.0, "status": "connected",
              "subscriptions": ["A"], "observations": observations or {}, **extra}
    if bars is not None:
        result["second_bars"] = bars
    return result


def rows(tmp_path):
    path = tmp_path / "opportunity-observations.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_latest_immediate_dedup_and_missing_health(tmp_path):
    h = history(tmp_path)
    p = payload({"A": tick(), "B": tick(999)}, stats={"connected_sockets": 2,
                "acks_pending": 0, "auth": "DO-NOT-RETAIN"})
    first = h.ingest(p, {"A", "C"}, now=101)
    assert set(first) == {"A", "C"}
    assert first["A"]["price_usd"] == 10
    assert first["A"]["status"] == "fresh"
    assert first["A"]["coverage"] == "sampled-latest"
    assert first["C"]["status"] == "unavailable"
    again = h.ingest(p, {"A", "C"}, now=102)
    assert again["A"]["generation"] == first["A"]["generation"]
    assert again["A"]["reasons"] == []
    assert len(rows(tmp_path)) == 1
    assert rows(tmp_path)[0]["volume_usd"] is None
    info = h.health(now=120)
    assert (info["fresh"], info["stale"], info["missing"]) == (0, 1, 1)
    assert info["connected_sockets"] == 2
    assert info["acks_pending"] == 0
    assert "DO-NOT-RETAIN" not in json.dumps(info)


@pytest.mark.parametrize("bad", [
    tick(float("nan")), tick(float("inf")), tick(-1), tick(True),
    tick(receipt=102), tick(receipt=100, event=102),
    tick(receipt=100, event=1), tick(receipt=1),
])
def test_invalid_latest_cannot_refresh_or_contaminate(tmp_path, bad):
    h = history(tmp_path)
    h.ingest(payload({"A": tick(10, 99)}), {"A"}, now=100)
    view = h.ingest(payload({"A": bad}, updated_at=101), {"A"}, now=101)["A"]
    assert view["price_usd"] == 10
    assert view["received_at"] == 99
    assert h.health(now=101)["invalid"] == 1


def test_finalized_bars_restart_dedup_and_price_only_archive(tmp_path):
    h = history(tmp_path)
    b = bar(high=18, low=8, observations=4, last_received_at=100.8,
            last_event_at=100.8, volume_usd=999, auth="DO-NOT-RETAIN")
    p = payload({"A": tick(10, 100.8)}, [b])
    view = h.ingest(p, {"A"}, now=101)["A"]
    assert (view["high_120s"], view["low_120s"]) == (18, 8)
    assert view["coverage"] == "receipt-second-bars"
    h.ingest(p, {"A"}, now=102)
    assert len(rows(tmp_path)) == 1
    record = rows(tmp_path)[0]
    assert record["volume_usd"] is None
    assert record["observations"] == 4
    assert "DO-NOT-RETAIN" not in json.dumps(record)
    restarted = history(tmp_path)
    view = restarted.ingest(p, {"A"}, now=103)["A"]
    assert len(rows(tmp_path)) == 1
    assert view["restart_gap"] is True
    assert view["change_30s_pct"] is None


@pytest.mark.parametrize("change", [
    {"high": 9}, {"low": 11}, {"close": 0}, {"observations": 0},
    {"observations": 1.2}, {"second": 101},
    {"first_received_at": 100.9, "last_received_at": 100.1},
    {"last_received_at": 101.1}, {"last_event_at": 1},
    {"first_block": 11, "last_block": 10}, {"high": float("inf")},
])
def test_invalid_whole_bar_is_rejected(tmp_path, change):
    h = history(tmp_path)
    view = h.ingest(payload(bars=[bar(**change)]), {"A"}, now=101)["A"]
    assert view["status"] == "unavailable"
    assert not rows(tmp_path)
    assert h.health(now=101)["invalid"] == 1


def test_continuous_30_seconds_then_explicit_gap_and_120_second_expiry(tmp_path):
    h = history(tmp_path)
    for second in range(100, 132):
        view = h.ingest(payload(bars=[bar(second, second - 90)]), {"A"}, now=second + 1)["A"]
    assert view["change_30s_pct"] == pytest.approx((41 / 11 - 1) * 100)
    assert view["gaps_120s"] == []
    view = h.ingest(payload(bars=[bar(134, 40)]), {"A"}, now=135)["A"]
    assert view["change_30s_pct"] is None
    assert view["gaps_120s"] == [[132, 133]]
    view = h.ingest(payload(), {"A"}, now=300)["A"]
    assert view["high_120s"] is None
    assert view["low_120s"] is None
    assert view["status"] == "stale"


def test_sampled_history_never_claims_exact_30_second_return(tmp_path):
    h = history(tmp_path)
    for second in range(100, 132):
        view = h.ingest(payload({"A": tick(second, second + .1)}), {"A"}, now=second + .5)["A"]
    assert view["coverage"] == "sampled-latest"
    assert view["change_30s_pct"] is None
    assert all(row["coverage"] == "sampled-latest" for row in rows(tmp_path))


def test_move_and_resume_reasons_once_per_distinct_fresh_evidence(tmp_path):
    h = history(tmp_path)
    assert h.ingest(payload({"A": tick(10, 100)}), {"A"}, now=100)["A"]["reasons"] == []
    p = payload({"A": tick(12, 101)})
    view = h.ingest(p, {"A"}, now=101)["A"]
    assert "price-move" in view["reasons"]
    assert "range-expansion" in view["reasons"]
    assert h.ingest(p, {"A"}, now=102)["A"]["reasons"] == []
    view = h.ingest(payload({"A": tick(12, 120)}), {"A"}, now=120)["A"]
    assert view["reasons"] == ["activity-resumed"]
    view = h.ingest(payload({"A": tick(999, 110)}), {"A"}, now=121)["A"]
    assert view["price_usd"] == 12
    assert view["reasons"] == []


def test_memory_and_archive_caps_forget_keeps_archive(tmp_path):
    h = history(tmp_path, max_bytes=4000)
    for second in range(100, 135):
        h.ingest(payload(bars=[bar(second)]), {"A"}, now=second + 1)
    files = list(tmp_path.glob("opportunity-observations.jsonl*"))
    assert len(files) <= 2
    assert sum(path.stat().st_size for path in files) <= 4000
    before = {path.name: path.read_bytes() for path in files}
    view = h.ingest(payload(), {f"M{i}" for i in range(220)}, now=135)
    assert len(view) == 200
    h.forget(set())
    assert h.health(now=135)["watched"] == 0
    assert {path.name: path.read_bytes() for path in files} == before
    assert (tmp_path / "opportunity-history-cursor.json").stat().st_size < 128000


def test_disk_failure_is_counted_without_losing_fast_view(tmp_path):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("occupied")
    h = history(blocked)
    view = h.ingest(payload(bars=[bar()]), {"A"}, now=101)["A"]
    assert view["status"] == "fresh"
    assert h.health(now=101)["archive_write_errors"] >= 1


def test_health_absent_connection_is_unknown_not_zero(tmp_path):
    h = history(tmp_path)
    h.ingest(payload(stats={"connected_sockets": "TOKEN", "acks_pending": None}), {"A"}, now=101)
    info = h.health(now=101)
    assert info["connected_sockets"] is None
    assert info["acks_pending"] is None
    assert "TOKEN" not in json.dumps(info)


def test_backfilled_bar_does_not_reverse_latest_or_emit_backward_move(tmp_path):
    h = history(tmp_path)
    h.ingest(payload({"A": tick(20, 101.5)}, []), {"A"}, now=101.5)
    view = h.ingest(payload({"A": tick(20, 101.5)}, [bar(100, 10)]), {"A"}, now=102)["A"]
    assert view["price_usd"] == 20
    assert "price-move" not in view["reasons"]
    assert "activity-resumed" not in view["reasons"]
    assert h.health(now=102)["invalid"] == 0
    assert len(rows(tmp_path)) == 1


def test_single_observation_bar_cannot_claim_unobserved_range(tmp_path):
    h = history(tmp_path)
    h.ingest(payload(bars=[bar(high=999)]), {"A"}, now=101)
    assert rows(tmp_path) == []
    assert h.health(now=101)["invalid"] == 1


def test_missing_cursor_with_existing_archive_is_visible(tmp_path):
    h = history(tmp_path)
    h.ingest(payload(bars=[bar()]), {"A"}, now=101)
    (tmp_path / "opportunity-history-cursor.json").unlink()
    restarted = history(tmp_path)
    assert restarted.health(now=102)["cursor_read_errors"] == 1


@pytest.mark.parametrize("count", [2, 3])
def test_bar_count_must_support_its_open_close_and_two_extremes(tmp_path, count):
    h = history(tmp_path)
    h.ingest(payload(bars=[bar(high=18, low=8, observations=count)]), {"A"}, now=101)
    assert rows(tmp_path) == []
    assert h.health(now=101)["invalid"] == 1
