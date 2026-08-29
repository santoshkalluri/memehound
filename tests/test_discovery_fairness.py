"""Category 1E discovery capacity and fairness.

The law under test: selection changes WHO is served next, never what
gates apply afterward. Lanes are intents derived from normalized source
kind plus ACTUAL Memehound state — a source name never grants safety,
trading or scheduling authority. Durable one-shot obligations are never
evicted; reconstructible list rows may shed, and every shed is logged.
"""
import pytest

from memehound.discovery_fairness import (
    DEFAULT_WEIGHTS,
    DiscoveryLane,
    DiscoveryWorkRow,
    classify_lane,
    is_reconstructible_source,
)


# ------------------------------------------------- Task 1: lane classification


def test_lanes_are_the_six_intents():
    assert {lane.value for lane in DiscoveryLane} == {
        "held-or-wallet", "fresh-event", "social-curated",
        "retry", "reexamine", "background"}
    assert set(DEFAULT_WEIGHTS) == set(DiscoveryLane)
    assert all(weight >= 1 for weight in DEFAULT_WEIGHTS.values())


def test_actual_trader_state_decides_held_not_the_source_name():
    """`fomo:held` is an intent LABEL; the lane is held-or-wallet only
    when the mint is actually in Trader state. Any source's nomination of
    a genuinely held mint classifies held-or-wallet the same way."""
    assert classify_lane({"fomo:held"}, held=True) \
        is DiscoveryLane.HELD_OR_WALLET
    assert classify_lane({"fomo:held"}, held=False) \
        is DiscoveryLane.BACKGROUND
    assert classify_lane({"gecko-trend"}, held=True) \
        is DiscoveryLane.HELD_OR_WALLET


def test_event_kinds_classify_fresh_event():
    for source in ("birth:bonk", "birth:moonshot", "launch-recheck",
                   "pumpportal-backfill:create",
                   "pumpportal-backfill:migration", "fomo:transaction"):
        assert classify_lane({source}) is DiscoveryLane.FRESH_EVENT, source


def test_social_kinds_classify_social_curated():
    for source in ("x-wave", "x-first", "ag-alert", "v2:cto", "v2:kol",
                   "fomo:social"):
        assert classify_lane({source}) is DiscoveryLane.SOCIAL_CURATED, source


def test_ranked_lists_are_background_regardless_of_provider():
    for source in ("profile", "boost", "gecko-new", "gecko-trend", "gmgn",
                   "gmgn-hot-1h", "fomo:trending", "fomo:ranked-list"):
        assert classify_lane({source}) is DiscoveryLane.BACKGROUND, source


def test_unknown_source_name_buys_no_priority():
    """A brand-new provider name cannot claim a priority lane by naming
    itself well — unknown kinds are background, and (fail-safe for
    obligations) NOT sheddable until someone classifies them."""
    assert classify_lane({"shiny-new-alpha-feed"}) \
        is DiscoveryLane.BACKGROUND
    assert is_reconstructible_source("shiny-new-alpha-feed") is False


def test_strongest_kind_wins_across_duplicate_nominations():
    assert classify_lane({"gecko-new", "birth:bonk"}) \
        is DiscoveryLane.FRESH_EVENT
    assert classify_lane({"profile", "x-wave"}) \
        is DiscoveryLane.SOCIAL_CURATED
    assert classify_lane({"x-wave", "birth:bonk"}) \
        is DiscoveryLane.FRESH_EVENT


def test_reexamine_state_earns_its_own_lane():
    assert classify_lane({"gecko-new"}, reexamine=True) \
        is DiscoveryLane.REEXAMINE
    # actual held state still outranks a re-examination marker
    assert classify_lane({"gecko-new"}, held=True, reexamine=True) \
        is DiscoveryLane.HELD_OR_WALLET


def test_aged_claim_becomes_retry_but_a_fresh_claim_keeps_its_kind():
    """A durable claim that already had its chance and was not acked is a
    retry obligation; on its first scans it keeps its intent lane."""
    fresh = classify_lane({"x-wave"}, claim_age_s=10.0, retry_after_s=90.0)
    assert fresh is DiscoveryLane.SOCIAL_CURATED
    aged = classify_lane({"x-wave"}, claim_age_s=120.0, retry_after_s=90.0)
    assert aged is DiscoveryLane.RETRY
    # held state always outranks retry bookkeeping
    assert classify_lane({"x-wave"}, held=True, claim_age_s=120.0,
                         retry_after_s=90.0) is DiscoveryLane.HELD_OR_WALLET


def test_reconstructibility_by_source():
    for source in ("profile", "boost", "gecko-new", "gecko-trend", "gmgn",
                   "gmgn-hot-1h", "fomo:trending", "fomo:ranked-list",
                   "v2:cto"):
        assert is_reconstructible_source(source) is True, source
    for source in ("birth:bonk", "launch-recheck", "x-wave", "x-first",
                   "ag-alert", "pumpportal-backfill:create", "manual",
                   "fomo:transaction", "fomo:social"):
        assert is_reconstructible_source(source) is False, source


def test_a_single_durable_source_makes_the_whole_row_durable():
    from memehound.discovery_fairness import is_reconstructible
    assert is_reconstructible({"gecko-new", "profile"}) is True
    assert is_reconstructible({"gecko-new", "x-wave"}) is False
    assert is_reconstructible(set()) is False       # no provenance: fail safe


def test_work_rows_are_immutable():
    row = DiscoveryWorkRow(mint="M", lane=DiscoveryLane.BACKGROUND,
                           first_received_at=100.0, reconstructible=True)
    with pytest.raises(Exception):
        row.lane = DiscoveryLane.HELD_OR_WALLET
    assert row.next_attempt_at == 0.0               # due immediately
