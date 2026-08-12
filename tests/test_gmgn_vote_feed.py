import hashlib
import json

from memehound.gmgn_vote_feed import (
    CrossFeedVoteDedupe,
    VoteFeedHealthState,
    feed_silence_reason,
    health_reason,
)


def _wallet_hash(wallets):
    return hashlib.sha256("\0".join(wallets).encode()).hexdigest()


def _health(wallets, now):
    return {
        "generated_at_ms": int(now * 1000),
        "wallet_count": len(wallets),
        "wallet_hash": _wallet_hash(wallets),
        "wallets_never_covered": 0,
        "coverage_status": "ok",
        "request_failures": 0,
        "membership_violations": 0,
    }


def test_health_accepts_exact_fresh_fully_covered_export(tmp_path):
    wallets = ["W1", "W2"]
    path = tmp_path / "health.json"
    path.write_text(json.dumps(_health(wallets, 1000)))

    assert health_reason(path, wallets, now=1010, stale_s=900) is None


def test_health_fails_closed_on_stale_partial_or_wrong_membership(tmp_path):
    wallets = ["W1", "W2"]
    path = tmp_path / "health.json"

    path.write_text(json.dumps(_health(wallets, 1000)))
    assert "stale" in health_reason(path, wallets, now=1901, stale_s=900)

    partial = _health(wallets, 1000)
    partial["wallets_never_covered"] = 1
    path.write_text(json.dumps(partial))
    assert "not covered" in health_reason(path, wallets, now=1010, stale_s=900)

    wrong = _health(["W1", "OTHER"], 1000)
    path.write_text(json.dumps(wrong))
    assert "membership" in health_reason(path, wallets, now=1010, stale_s=900)


def test_health_fails_closed_on_errors_corruption_and_empty_export(tmp_path):
    wallets = ["W1"]
    path = tmp_path / "health.json"
    failed = _health(wallets, 1000)
    failed["request_failures"] = 1
    path.write_text(json.dumps(failed))
    assert "request failures" in health_reason(
        path, wallets, now=1010, stale_s=900)

    path.write_text("{")
    assert "unreadable" in health_reason(path, wallets, now=1010, stale_s=900)
    assert "empty" in health_reason(path, [], now=1010, stale_s=900)


def test_feed_silence_alarm_starts_only_after_fifteen_minutes():
    assert feed_silence_reason(
        last_event_at=1000, now=1899, silent_s=900) is None
    assert "silent" in feed_silence_reason(
        last_event_at=1000, now=1901, silent_s=900)
    assert "invalid" in feed_silence_reason(
        last_event_at=float("nan"), now=1901, silent_s=900)


def test_cross_feed_dedupe_prefers_chain_and_preserves_distinct_wallets():
    dedupe = CrossFeedVoteDedupe(retain_s=180)
    common = dict(mint="M", side="BUY", ts=1000.0, now=1001.0)

    assert dedupe.accept(source="chain", sig="TX", wallet="W1", **common)
    assert not dedupe.accept(
        source="gmgn_feed", sig="TX", wallet="W1", **common)
    assert dedupe.accept(
        source="gmgn_feed", sig="TX", wallet="W2", **common)
    assert not dedupe.accept(
        source="gmgn_feed", sig="TX", wallet="W2", **common)


def test_chain_upgrade_after_gmgn_is_allowed_but_future_replay_drops():
    dedupe = CrossFeedVoteDedupe(retain_s=180)
    common = dict(sig="", wallet="W", mint="M", side="BUY",
                  ts=1000.0, now=1001.0)

    assert dedupe.accept(source="gmgn_feed", **common)
    assert dedupe.accept(source="chain", **common)
    assert not dedupe.accept(source="gmgn_feed", **common)


def test_reader_failure_stays_red_until_a_successful_read_transition():
    state = VoteFeedHealthState()

    assert state.pause("reader error") == "🟥 GMGN watch votes PAUSED: reader error"
    assert state.pause("reader error") is None
    assert state.problem == "reader error"
    # Merely re-checking collector health does not call recovered().
    assert state.problem == "reader error"
    assert state.recovered() == (
        "🟩 GMGN watch votes RECOVERED: collector and reader healthy")
    assert state.recovered() is None


def test_changing_stale_age_is_one_persistent_alert_class():
    state = VoteFeedHealthState()

    assert state.pause("collector health stale 901s") is not None
    assert state.pause("collector health stale 905s") is None
    assert state.pause("collector health stale 909s") is None
    assert state.problem == "collector health stale"
