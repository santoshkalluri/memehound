"""Source-neutral discovery nomination ingress contract."""
from __future__ import annotations

import math
import json
from types import MappingProxyType

import pytest

from memehound import discovery_work
from memehound.discovery_work import (
    DiscoveryNomination,
    DiscoveryWorkStore as _DiscoveryWorkStore,
    NominationResult,
)


MINT = "So11111111111111111111111111111111111111112"


class DiscoveryWorkStore(_DiscoveryWorkStore):
    """Existing deterministic lifecycle tests inject their daemon receipt."""

    def _receipt_time(self, nomination):
        return float(nomination.received_at)


def _nomination(**changes):
    values = {
        "mint": MINT,
        "source": "x-wave",
        "source_at": 100.0,
        "received_at": 110.0,
        "kind": "social",
    }
    values.update(changes)
    return DiscoveryNomination(**values)


def test_same_mint_merges_sources_without_losing_first_seen(tmp_path):
    owner_now = [110.0]
    store = _DiscoveryWorkStore(
        tmp_path / "work.json", max_items=100,
        receipt_clock=lambda: owner_now[0])

    assert store.nominate(_nomination()) is NominationResult.NEW
    owner_now[0] = 120.0
    assert store.nominate(_nomination(
        source="ag-alert", source_at=105.0, received_at=9_999_999.0,
        kind="curated",
    )) is NominationResult.MERGED

    row = store.get(MINT)
    assert row is not None
    assert row.sources == frozenset({"x-wave", "ag-alert"})
    assert row.kinds == frozenset({"social", "curated"})
    assert row.first_received_at == 110.0
    assert row.last_received_at == 120.0
    assert row.next_attempt_at == 110.0
    assert row.attempts == 0
    assert row.last_error == ""


def test_evidence_only_provenance_is_durable_but_not_a_candidate_source(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)

    assert store.nominate(_nomination()) is NominationResult.NEW
    assert store.nominate(_nomination(
        source="x-first", received_at=111.0, evidence_only=True,
    )) is NominationResult.MERGED

    row = DiscoveryWorkStore(path, max_items=100).get(MINT)
    assert row is not None
    assert row.sources == frozenset({"x-wave", "x-first"})
    assert row.candidate_sources == frozenset({"x-wave"})


@pytest.mark.parametrize("source", ["future:unknown", "fomo:fake"])
def test_unknown_policy_source_defaults_to_evidence_only(tmp_path, source):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)

    assert store.nominate(_nomination(source=source)) is NominationResult.NEW

    row = store.get(MINT)
    assert row is not None
    assert row.sources == frozenset({source})
    assert row.candidate_sources == frozenset()


@pytest.mark.parametrize("source", [
    "profile", "launch-recheck", "x-wave", "x-first", "ag-alert",
    "birth:bonk", "birth:pump-amm", "birth:ray_launchpad",
    # port adaptation: main's full discovery universe is policy-bearing —
    # category 1D recovery provenance, v2 re-promotions and the
    # reconstructible list families all create due work when nominated,
    # exactly as main's registry offered every loaded claim for examination
    "pumpportal-backfill:create", "pumpportal-backfill:migration",
    "v2:cto", "boost", "manual",
    "gecko-new", "gecko-trend", "gmgn-trending-1m", "gmgn-hot-24h",
])
def test_known_production_policy_sources_remain_candidate_sources(
        tmp_path, source):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)

    assert store.nominate(_nomination(source=source)) is NominationResult.NEW

    row = store.get(MINT)
    assert row is not None
    assert row.candidate_sources == frozenset({source})


@pytest.mark.parametrize("source", [
    "birth:", "birth::", "birth: bonk", "birth:bonk ",
    "birth:BONK", "birth:bonk/pool", "birth:bonk\n",
    "birth:-bonk", "birth:bonk-", "birth:abcdefghijklmnopq",
    "birthx:bonk",
    "pumpportal-backfill:", "pumpportal-backfill:CREATE",
    "pumpportal-backfill:create ", "pumpportal-backfill:-create",
])
def test_malformed_birth_source_is_evidence_only(tmp_path, source):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)

    assert store.nominate(_nomination(source=source)) is NominationResult.NEW

    row = store.get(MINT)
    assert row is not None
    assert row.sources == frozenset({source})
    assert row.candidate_sources == frozenset()


def test_evaluation_checkpoint_survives_restart_and_successor_nomination(
        tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    claimed = store.due(now=100.0, limit=1)[0]

    _acked, _deferred, evaluating = store.settle_resolution(
        (claimed,), now=100.0, evaluations=(MINT,))
    assert len(evaluating) == 1
    checkpointed = store.checkpoint(evaluating[0], "fresh-green")
    assert checkpointed is not None
    assert checkpointed.evaluation_pending
    assert checkpointed.completed_steps == frozenset({"fresh-green"})

    restarted = DiscoveryWorkStore(path, max_items=100)
    recovered = restarted.get(MINT)
    assert recovered is not None
    assert recovered.completed_steps == frozenset({"fresh-green"})

    assert restarted.nominate(_nomination(
        source="ag-alert", received_at=101.0)) is NominationResult.MERGED
    current = restarted.get(MINT)
    assert current is not None
    assert current.evaluation_pending
    assert current.completed_steps == frozenset({"fresh-green"})
    assert not restarted.complete_evaluation(checkpointed)


def test_noisy_evidence_merge_preserves_active_evaluation_and_checkpoint(
        tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    claimed = store.due(now=100.0, limit=1)[0]
    _acked, _deferred, evaluating = store.settle_resolution(
        (claimed,), now=100.0, evaluations=(MINT,))
    active = evaluating[0]
    assert store.checkpoint(active, "green") is not None

    for index in range(5):
        assert store.nominate(_nomination(
            source="fomo:noisy", received_at=101.0 + index,
        )) is NominationResult.MERGED

    assert store.checkpoint(active, "fresh-green") is not None
    restarted = DiscoveryWorkStore(path, max_items=100)
    recovered = restarted.get(MINT)
    assert recovered is not None
    assert recovered.evaluation_pending
    assert recovered.completed_steps == frozenset({"green", "fresh-green"})
    assert recovered.sources == frozenset({"x-wave", "fomo:noisy"})
    assert restarted.complete_evaluation(active)
    assert restarted.get(MINT) is None


@pytest.mark.parametrize("evaluation_pending", [False, True])
def test_evidence_merge_preserves_generation_and_retry_schedule(
        tmp_path, evaluation_pending):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    active = store.due(now=100.0, limit=1)[0]
    if evaluation_pending:
        _acked, _deferred, evaluating = store.settle_resolution(
            (active,), now=100.0, evaluations=(MINT,))
        active = evaluating[0]
        assert store.defer_evaluation(active, now=100.0, error="entry failed")
    else:
        assert store.defer(active, now=100.0, error="pair failed")
    scheduled = store.get(MINT)
    assert scheduled is not None

    assert store.nominate(_nomination(
        source="fomo:noise", received_at=101.0)) is NominationResult.MERGED

    merged = store.get(MINT)
    assert merged is not None
    assert merged._generation == scheduled._generation
    assert merged.next_attempt_at == 105.0
    assert merged.attempts == 1
    assert merged.last_error == ("entry failed" if evaluation_pending
                                 else "pair failed")
    assert merged.last_received_at == 100.0


@pytest.mark.parametrize("mint", ["", None, True, "not base58!", "1" * 33])
def test_invalid_mint_is_rejected_without_a_disk_row(tmp_path, mint):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)

    assert store.nominate(_nomination(mint=mint)) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"source_at": -1.0},
        {"received_at": math.inf},
        {"source": ""},
        {"source": "x" * 129},
        {"kind": ""},
        {"kind": "x" * 65},
        {"metadata": {"nested": {"not-json-safe": {1, 2}}}},
        {"metadata": {"observed_at": math.nan}},
    ],
)
def test_invalid_evidence_is_rejected_without_writing(tmp_path, changes):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)

    assert store.nominate(_nomination(**changes)) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_metadata_is_validated_as_evidence_not_market_authority(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)

    assert store.nominate(_nomination(metadata={
        "raw": {"source_price": 123.45, "labels": ["early", None]},
    })) is NominationResult.NEW

    row = store.get(MINT)
    assert row is not None
    assert not hasattr(row, "metadata")
    assert not hasattr(row, "price_usd")


def test_metadata_must_survive_strict_json_encoding_without_writing(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    nomination = _nomination(metadata=MappingProxyType({"nested": 1}))

    assert store.nominate(nomination) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_deep_metadata_recursion_is_rejected_without_writing(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    metadata: object = []
    for _ in range(1_500):
        metadata = [metadata]

    assert store.nominate(_nomination(metadata={"deep": metadata})) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_huge_timestamp_is_rejected_without_writing(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)

    assert store.nominate(_nomination(source_at=10 ** 400)) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_valid_metadata_is_a_detached_deeply_immutable_snapshot():
    original = {"nested": {"labels": ["early"]}}
    nomination = _nomination(metadata=original)

    original["nested"]["labels"].append("late")
    original["nested"]["other"] = "changed"

    assert nomination.metadata == {"nested": {"labels": ("early",)}}
    with pytest.raises(TypeError):
        nomination.metadata["nested"]["other"] = "blocked"
    with pytest.raises(AttributeError):
        nomination.metadata["nested"]["labels"].append("blocked")


def test_metadata_snapshot_rejects_base_dict_mutation():
    nomination = _nomination(metadata={"nested": {"labels": ["early"]}})

    with pytest.raises(TypeError):
        dict.__setitem__(nomination.metadata, "injected", "blocked")

    assert nomination.metadata == {"nested": {"labels": ("early",)}}


def test_metadata_with_colliding_json_keys_is_rejected_without_writing(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    metadata = {1: "numeric", "1": "text"}

    assert store.nominate(_nomination(metadata=metadata)) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_timestamp_with_exploding_float_is_rejected_without_writing(tmp_path):
    class ExplodingFloat:
        def __float__(self):
            raise RuntimeError("unexpected conversion")

    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)

    assert store.nominate(_nomination(source_at=ExplodingFloat())) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_nomination_has_no_dict_for_metadata_or_validity_mutation(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)
    nomination = _nomination(metadata={"nested": {"value": 1}})

    with pytest.raises(AttributeError):
        nomination.__dict__["metadata"] = {"bad": {1}}
    with pytest.raises(AttributeError):
        nomination.__dict__["_metadata_valid"] = True

    assert store.nominate(nomination) is NominationResult.NEW


def test_metadata_with_colliding_string_subclass_key_is_rejected_without_writing(tmp_path):
    class StringSubclass(str):
        pass

    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    metadata = {StringSubclass("source"): "subclass", "source": "exact"}

    assert store.nominate(_nomination(metadata=metadata)) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_hostile_source_subclass_is_rejected_without_writing(tmp_path):
    class HostileSource(str):
        def strip(self):
            raise RuntimeError("must not be called")

    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)

    assert store.nominate(_nomination(source=HostileSource("x-wave"))) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_nomination_subclass_with_changing_fields_is_rejected_without_writing(tmp_path):
    class ChangingNomination(DiscoveryNomination):
        def __getattribute__(self, name):
            if name in {"source", "received_at"}:
                state = object.__getattribute__(self, "__dict__")
                reads = state.get(name, 0) + 1
                state[name] = reads
                if name == "source":
                    return "x-wave" if reads == 1 else "changed-source"
                return 110.0 if reads == 1 else 120.0
            return super().__getattribute__(name)

    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    nomination = ChangingNomination(
        mint=MINT,
        source="ignored",
        source_at=100.0,
        received_at=0.0,
        kind="social",
    )

    assert store.nominate(nomination) is NominationResult.REJECTED
    assert store.get(MINT) is None
    assert not path.exists()


def test_due_defer_and_ack_use_a_bounded_retry_schedule(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW

    first = store.due(now=100.0, limit=1)
    assert len(first) == 1
    assert store.defer(first[0], now=100.0, error="empty pair response")

    row = store.get(MINT)
    assert row is not None
    assert row.attempts == 1
    assert row.next_attempt_at == 105.0
    assert row.last_error == "empty pair response"
    assert store.due(now=104.9, limit=1) == []

    second = store.due(now=105.0, limit=1)
    assert len(second) == 1
    assert store.defer(second[0], now=105.0, error="still empty")
    row = store.get(MINT)
    assert row is not None and row.next_attempt_at == 115.0
    assert store.ack(store.due(now=115.0, limit=1)[0])
    assert store.get(MINT) is None


def test_ack_and_defer_do_not_consume_a_newer_generation(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    claimed = store.due(now=100.0, limit=1)[0]
    assert store.nominate(_nomination(source="ag-alert", received_at=101.0)) is NominationResult.MERGED

    assert not store.ack(claimed)
    assert not store.defer(claimed, now=101.0, error="stale result")
    row = store.get(MINT)
    assert row is not None
    assert row.sources == frozenset({"x-wave", "ag-alert"})
    assert row.attempts == 0


def test_ack_cannot_consume_an_identical_obligation_renominated_after_ack(
        tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    stale = store.due(now=100.0, limit=1)[0]
    assert store.ack(stale)

    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    assert not store.ack(stale)
    assert store.get(MINT) is not None


def test_expire_removes_only_stale_work_and_reports_health(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)
    other = "11111111111111111111111111111111"
    assert store.nominate(_nomination(received_at=10.0)) is NominationResult.NEW
    assert store.nominate(_nomination(mint=other, received_at=95.0)) is NominationResult.NEW

    expired = store.expire(now=100.0, max_age_s=50.0)
    assert [row.mint for row in expired] == [MINT]
    assert store.get(MINT) is None
    assert store.get(other) is not None
    assert store.health(now=100.0)["items"] == 1


def test_full_inbox_rejects_new_work_without_evicting_an_obligation(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=1)
    other = "11111111111111111111111111111111"

    assert store.nominate(_nomination()) is NominationResult.NEW
    assert store.nominate(_nomination(mint=other)) is NominationResult.REJECTED
    assert store.get(MINT) is not None
    assert store.get(other) is None


def test_health_reports_exact_durable_lifecycle_counters(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=2)
    other = "11111111111111111111111111111111"
    refused = "SysvarRent111111111111111111111111111111111"

    assert store.nominate(
        _nomination(received_at=10.0)) is NominationResult.NEW
    assert store.nominate(_nomination(
        mint=other, received_at=20.0)) is NominationResult.NEW
    assert store.nominate(_nomination(
        mint=refused, received_at=30.0)) is NominationResult.REJECTED

    first, second = store.due(now=30.0, limit=2)
    assert store.defer(first, now=30.0, error="retry")
    _acked, _deferred, evaluating = store.settle_resolution(
        (second,), now=30.0, evaluations=(second.mint,))
    assert len(evaluating) == 1

    health = store.health(now=31.0)
    assert health == {
        "items": 2,
        "pending": 2,
        "due": 1,
        "evaluation_pending": 1,
        "retrying": 1,
        "parked": 0,
        "oldest_age_s": 21.0,
        "next_attempt_at": 20.0,
        "acked_total": 0,
        "expired_total": 0,
        "capacity_refused_total": 1,
        "accepted_total": 2,
        "resolved_total": 0,
        "refused_total": 1,
        "lost_total": 0,
        "shed_total": 0,
        "load_error_total": 0,
        "quarantined": "",
        "quarantined_at": 0.0,
        "salvaged_rows": 0,
        "policy_pending": 2,
        "saturated": True,
        "optional_saturated": True,
        # the refusal above was folded durably by the later mutations
        "refusal_pending": 0,
        # in-memory second-resolver telemetry (2026-09-01), never durable
        "second_resolver": {"attempts": 0, "hits": 0, "misses": 0},
        "refusal_totals_durable": True,
        "persistence_dirty": False,
        "persistence_error": "",
        "load_error": "",
        # P8 (2026-09-10): rows set aside at load — none here
        "rows_rejected_at_load": 0,
        "rejected_rows_file": "",
        "rejected_at": 0.0,
    }

    assert store.complete_evaluation(evaluating[0])
    assert [work.mint for work in store.expire(
        now=100.0, max_age_s=50.0)] == [first.mint]
    restarted = DiscoveryWorkStore(path, max_items=2)
    assert restarted.health(now=100.0)["acked_total"] == 1
    assert restarted.health(now=100.0)["expired_total"] == 1
    assert restarted.health(now=100.0)["capacity_refused_total"] == 1


def test_optional_work_respects_candidate_reserve_without_eviction(tmp_path):
    store = DiscoveryWorkStore(
        tmp_path / "work.json", max_items=3, candidate_reserve=1)
    optional_a = _nomination(source="future:unknown")
    optional_b = _nomination(
        mint="11111111111111111111111111111111", source="fomo:fake")
    optional_c = _nomination(
        mint="SysvarRent111111111111111111111111111111111",
        source="future:other")
    candidate = _nomination(
        mint="Vote111111111111111111111111111111111111111",
        source="x-wave")

    assert store.nominate(optional_a) is NominationResult.NEW
    assert store.nominate(optional_b) is NominationResult.NEW
    assert store.nominate(optional_c) is NominationResult.REJECTED
    assert store.get(optional_a.mint) is not None
    assert store.get(optional_b.mint) is not None
    assert store.get(optional_c.mint) is None
    assert store.nominate(candidate) is NominationResult.NEW
    assert store.health(now=100.0)["items"] == 3
    assert store.health(now=100.0)["capacity_refused_total"] == 1


def test_due_excludes_older_optional_evidence(tmp_path):
    store = DiscoveryWorkStore(
        tmp_path / "work.json", max_items=4, candidate_reserve=2)
    optional = (
        _nomination(source="fomo:old", received_at=1.0),
        _nomination(
            mint="11111111111111111111111111111111",
            source="future:old", received_at=1.0),
    )
    candidate = _nomination(
        mint="SysvarRent111111111111111111111111111111111",
        source="x-wave", received_at=2.0)
    assert store.nominate_many(optional) == (
        NominationResult.NEW, NominationResult.NEW)
    assert store.nominate(candidate) is NominationResult.NEW

    due = store.due(now=2.0, limit=2)

    assert [row.mint for row in due] == [candidate.mint]
    assert store.health(now=2.0)["due"] == 1


def test_due_optional_evidence_cannot_postpone_any_candidate(tmp_path):
    store = DiscoveryWorkStore(
        tmp_path / "work.json", max_items=5, candidate_reserve=1)
    optional = _nomination(source="fomo:old", received_at=1.0)
    candidates = tuple(_nomination(
        mint=mint, source="x-wave", received_at=2.0)
        for mint in (
            "11111111111111111111111111111111",
            "SysvarRent111111111111111111111111111111111",
            "Vote111111111111111111111111111111111111111",
        ))
    assert store.nominate(optional) is NominationResult.NEW
    assert store.nominate_many(candidates) == (
        NominationResult.NEW, NominationResult.NEW, NominationResult.NEW)

    due = store.due(now=2.0, limit=2)

    assert [work.mint for work in due] == [
        work.mint for work in store.due(now=2.0, limit=3)
        if work.candidate_sources][:2]
    assert optional.mint not in {work.mint for work in due}


def test_candidate_reserve_can_cover_the_smallest_inbox(tmp_path):
    store = DiscoveryWorkStore(
        tmp_path / "work.json", max_items=1, candidate_reserve=1)
    optional = _nomination(source="future:unknown")
    candidate = _nomination(
        mint="11111111111111111111111111111111", source="x-wave")

    assert store.nominate(optional) is NominationResult.REJECTED
    assert store.nominate(candidate) is NominationResult.NEW
    assert store.get(optional.mint) is None
    assert store.get(candidate.mint) is not None
    assert store.get(candidate.mint).candidate_sources == frozenset({"x-wave"})
    assert store.health(now=100.0)["items"] == 1
    assert store.health(now=100.0)["capacity_refused_total"] == 1


def test_single_refusal_flood_flushes_one_exact_counter_checkpoint(
        tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(
        path, max_items=3, candidate_reserve=1,
        receipt_clock=lambda: 100.0)
    assert store.nominate_many((
        _nomination(source="fomo:first", evidence_only=True),
        _nomination(
            mint="11111111111111111111111111111111",
            source="fomo:second", evidence_only=True),
    )) == (NominationResult.NEW, NominationResult.NEW)
    writes = 0
    write_items = store._write_items

    def counted_write(*args, **kwargs):
        nonlocal writes
        writes += 1
        return write_items(*args, **kwargs)

    monkeypatch.setattr(store, "_write_items", counted_write)
    refused = _nomination(
        mint="SysvarRent111111111111111111111111111111111",
        source="fomo:flood", evidence_only=True)

    assert [store.nominate(refused) for _ in range(20)] == [
        NominationResult.REJECTED] * 20

    pending = store.health(now=100.0)
    assert writes == 0
    assert pending["capacity_refused_total"] == 20
    assert pending["refused_total"] == 20
    assert pending["refusal_pending"] == 20
    assert not pending["refusal_totals_durable"]

    store.sync()

    durable = store.health(now=100.0)
    assert writes == 1
    assert durable["refusal_pending"] == 0
    assert durable["refusal_totals_durable"]
    restarted = DiscoveryWorkStore(path, max_items=3, candidate_reserve=1)
    assert restarted.health(now=100.0)["refused_total"] == 20


def test_candidate_admission_flushes_pending_refusals_in_same_write(
        tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(
        path, max_items=3, candidate_reserve=1,
        receipt_clock=lambda: 100.0)
    assert store.nominate_many((
        _nomination(source="fomo:first", evidence_only=True),
        _nomination(
            mint="11111111111111111111111111111111",
            source="fomo:second", evidence_only=True),
    )) == (NominationResult.NEW, NominationResult.NEW)
    refused = _nomination(
        mint="SysvarRent111111111111111111111111111111111",
        source="fomo:flood", evidence_only=True)
    assert [store.nominate(refused) for _ in range(20)] == [
        NominationResult.REJECTED] * 20
    writes = 0
    write_items = store._write_items

    def counted_write(*args, **kwargs):
        nonlocal writes
        writes += 1
        return write_items(*args, **kwargs)

    monkeypatch.setattr(store, "_write_items", counted_write)
    candidate = _nomination(
        mint="Vote111111111111111111111111111111111111111",
        source="x-wave")

    assert store.nominate(candidate) is NominationResult.NEW

    assert writes == 1
    health = store.health(now=100.0)
    assert health["refused_total"] == 20
    assert health["refusal_pending"] == 0
    assert health["refusal_totals_durable"]
    restarted = DiscoveryWorkStore(path, max_items=3, candidate_reserve=1)
    assert restarted.get(candidate.mint) is not None
    assert restarted.health(now=100.0)["refused_total"] == 20


@pytest.mark.parametrize("reserve", [-1, 2, True])
def test_candidate_reserve_must_fit_the_inbox_limit(tmp_path, reserve):
    with pytest.raises(ValueError, match="candidate_reserve"):
        DiscoveryWorkStore(
            tmp_path / "work.json", max_items=1,
            candidate_reserve=reserve)


@pytest.mark.parametrize("many", [False, True])
def test_capacity_counter_pre_replace_checkpoint_exposes_crash_lower_bound(
        tmp_path, monkeypatch, many):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=1)
    assert store.nominate(_nomination()) is NominationResult.NEW
    refused = _nomination(mint="11111111111111111111111111111111")

    monkeypatch.setattr(
        discovery_work.os, "replace",
        lambda *_args: (_ for _ in ()).throw(OSError("replace failed")),
    )
    result = (store.nominate_many((refused,))[0] if many
              else store.nominate(refused))
    assert result is NominationResult.REJECTED
    with pytest.raises(OSError, match="replace failed"):
        store.sync()

    health = store.health(now=100.0)
    assert health["capacity_refused_total"] == 1
    assert health["refusal_pending"] == 1
    assert health["refusal_totals_durable"] is False
    assert DiscoveryWorkStore(
        path, max_items=1).health(now=100.0)["capacity_refused_total"] == 0


def test_accepted_counter_pre_replace_failure_retries_row_and_total_together(
        tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=1)
    real_replace = discovery_work.os.replace
    monkeypatch.setattr(
        discovery_work.os, "replace",
        lambda *_args: (_ for _ in ()).throw(OSError("replace failed")),
    )

    with pytest.raises(OSError, match="replace failed"):
        store.nominate(_nomination())

    health = store.health(now=110.0)
    assert health["items"] == 1
    assert health["accepted_total"] == 1
    assert health["persistence_dirty"] is True

    monkeypatch.setattr(discovery_work.os, "replace", real_replace)
    store.sync()
    restarted = DiscoveryWorkStore(path, max_items=1)
    assert restarted.get(MINT) is not None
    assert restarted.health(now=110.0)["accepted_total"] == 1


@pytest.mark.parametrize("many, expected", [(False, 1), (True, 2)])
def test_capacity_counter_adopts_visible_post_replace_state(
        tmp_path, monkeypatch, many, expected):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=1)
    assert store.nominate(_nomination()) is NominationResult.NEW
    refused = (
        _nomination(mint="11111111111111111111111111111111"),
        _nomination(mint="SysvarRent111111111111111111111111111111111"),
    )
    real_fsync = discovery_work.os.fsync
    calls = 0

    def fail_directory_fsync(descriptor):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("directory fsync failed")
        return real_fsync(descriptor)

    monkeypatch.setattr(discovery_work.os, "fsync", fail_directory_fsync)
    result = (store.nominate_many(refused) if many
              else (store.nominate(refused[0]),))
    assert result == (NominationResult.REJECTED,) * expected
    with pytest.raises(discovery_work.DurabilityUncertainError):
        store.sync()

    assert store.health(now=100.0)["capacity_refused_total"] == expected
    assert store.health(now=100.0)["refusal_totals_durable"] is False
    assert DiscoveryWorkStore(
        path, max_items=1).health(now=100.0)["capacity_refused_total"] == expected


def test_mixed_batch_pre_replace_failure_retries_items_and_refusal_together(
        tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=2)
    assert store.nominate(_nomination()) is NominationResult.NEW
    accepted = _nomination(mint="11111111111111111111111111111111")
    refused = _nomination(
        mint="SysvarRent111111111111111111111111111111111")

    real_replace = discovery_work.os.replace
    monkeypatch.setattr(discovery_work.os, "replace", lambda *_args: (
        _ for _ in ()).throw(OSError("replace failed")))
    with pytest.raises(OSError, match="replace failed"):
        store.nominate_many((accepted, refused))

    health = store.health(now=100.0)
    assert health["items"] == 2
    assert health["capacity_refused_total"] == 1
    assert health["persistence_dirty"] is True
    assert store.get(accepted.mint) is not None

    monkeypatch.setattr(discovery_work.os, "replace", real_replace)
    store.sync()
    restarted = DiscoveryWorkStore(path, max_items=2)
    assert restarted.health(now=100.0)["items"] == 2
    assert restarted.health(now=100.0)["capacity_refused_total"] == 1


def test_mixed_batch_post_replace_uncertainty_adopts_items_and_refusal(
        tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=2)
    assert store.nominate(_nomination()) is NominationResult.NEW
    accepted = _nomination(mint="11111111111111111111111111111111")
    refused = _nomination(
        mint="SysvarRent111111111111111111111111111111111")
    real_fsync = discovery_work.os.fsync
    calls = 0

    def fail_directory_fsync(descriptor):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("directory fsync failed")
        return real_fsync(descriptor)

    monkeypatch.setattr(discovery_work.os, "fsync", fail_directory_fsync)
    with pytest.raises(discovery_work.DurabilityUncertainError):
        store.nominate_many((accepted, refused))

    health = store.health(now=100.0)
    restarted = DiscoveryWorkStore(path, max_items=2)
    assert health["items"] == restarted.health(now=100.0)["items"] == 2
    assert health["capacity_refused_total"] == 1
    assert restarted.health(now=100.0)["capacity_refused_total"] == 1
    assert store.get(accepted.mint) is not None


def test_v1_claims_load_losslessly_and_rewrite_as_v2_only_after_mutation(tmp_path):
    path = tmp_path / "work.json"
    original = {
        MINT: {"sources": ["x-wave", "ag-alert"], "claimed_at": 100.0},
    }
    path.write_text(json.dumps(original), encoding="utf-8")

    store = DiscoveryWorkStore(path, max_items=100)
    loaded = store.get(MINT)
    assert loaded is not None
    assert loaded.sources == frozenset({"x-wave", "ag-alert"})
    assert loaded.first_received_at == 100.0
    assert json.loads(path.read_text(encoding="utf-8")) == original

    assert store.defer(store.due(now=100.0, limit=1)[0], now=100.0,
                       error="pair unavailable")
    rewritten = json.loads(path.read_text(encoding="utf-8"))
    assert rewritten["version"] == 2
    assert rewritten["items"][MINT]["sources"] == ["ag-alert", "x-wave"]
    assert rewritten["items"][MINT]["kinds"] == ["legacy"]


def test_v2_load_salvages_valid_rows_after_a_malformed_row(tmp_path):
    path = tmp_path / "work.json"
    other = "11111111111111111111111111111111"
    corrupt_mint = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
    path.write_text(json.dumps({
        "version": 2,
        "items": {
            MINT: {
                "sources": ["x-wave"], "kinds": ["social"],
                "first_received_at": 100.0, "last_received_at": 100.0,
                "next_attempt_at": 100.0, "attempts": 0, "last_error": "",
            },
            "broken": {"sources": 7},
            corrupt_mint: {
                "sources": [{}], "kinds": ["social"],
                "first_received_at": 100.0, "last_received_at": 100.0,
                "next_attempt_at": 100.0, "attempts": 0, "last_error": "",
            },
            other: {
                "sources": ["ag-alert"], "kinds": ["curated"],
                "first_received_at": 101.0, "last_received_at": 102.0,
                "next_attempt_at": 103.0, "attempts": 1, "last_error": "retry",
            },
        },
    }), encoding="utf-8")

    store = DiscoveryWorkStore(path, max_items=100)
    assert set(row.mint for row in store.due(now=103.0, limit=10)) == {MINT, other}


def test_v2_migration_classifies_missing_candidate_sources_fail_closed(tmp_path):
    path = tmp_path / "work.json"
    path.write_text(json.dumps({
        "version": 2,
        "items": {MINT: {
            "sources": ["x-wave", "future:unknown", "fomo:fake"],
            "kinds": ["social"],
            "first_received_at": 100.0, "last_received_at": 100.0,
            "next_attempt_at": 100.0, "attempts": 0, "last_error": "",
        }},
    }), encoding="utf-8")

    row = DiscoveryWorkStore(path, max_items=100).get(MINT)

    assert row is not None
    assert row.candidate_sources == frozenset({"x-wave"})


def test_v2_load_never_restores_unknown_explicit_candidate_source(tmp_path):
    path = tmp_path / "work.json"
    path.write_text(json.dumps({
        "version": 2,
        "items": {MINT: {
            "sources": ["x-wave", "fomo:fake"],
            "candidate_sources": ["x-wave", "fomo:fake"],
            "kinds": ["social"],
            "first_received_at": 100.0, "last_received_at": 100.0,
            "next_attempt_at": 100.0, "attempts": 0, "last_error": "",
        }},
    }), encoding="utf-8")

    row = DiscoveryWorkStore(path, max_items=100).get(MINT)

    assert row is not None
    assert row.candidate_sources == frozenset({"x-wave"})


@pytest.mark.parametrize("version", [1, 2])
def test_birth_source_migration_uses_canonical_venue_grammar(tmp_path, version):
    path = tmp_path / "work.json"
    sources = ["birth:bonk", "birth:", "birth::", "birth: BONK"]
    if version == 1:
        payload = {MINT: {"sources": sources, "claimed_at": 100.0}}
    else:
        payload = {"version": 2, "items": {MINT: {
            "sources": sources, "kinds": ["birth"],
            "first_received_at": 100.0, "last_received_at": 100.0,
            "next_attempt_at": 100.0, "attempts": 0, "last_error": "",
        }}}
    path.write_text(json.dumps(payload), encoding="utf-8")

    row = DiscoveryWorkStore(path, max_items=100).get(MINT)

    assert row is not None
    assert row.candidate_sources == frozenset({"birth:bonk"})


def test_v2_row_with_unbounded_attempt_count_is_salvaged_as_corrupt(tmp_path):
    path = tmp_path / "work.json"
    other = "11111111111111111111111111111111"
    path.write_text(json.dumps({
        "version": 2,
        "items": {
            MINT: {
                "sources": ["x-wave"], "kinds": ["social"],
                "first_received_at": 100.0, "last_received_at": 100.0,
                "next_attempt_at": 100.0, "attempts": 0, "last_error": "",
            },
            other: {
                "sources": ["ag-alert"], "kinds": ["curated"],
                "first_received_at": 100.0, "last_received_at": 100.0,
                "next_attempt_at": 100.0, "attempts": 999_999, "last_error": "",
            },
        },
    }), encoding="utf-8")

    store = DiscoveryWorkStore(path, max_items=100)
    assert [row.mint for row in store.due(now=100.0, limit=10)] == [MINT]


def test_replace_failure_preserves_canonical_file_and_in_memory_obligation(
        tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    assert store.nominate(_nomination()) is NominationResult.NEW
    canonical = path.read_bytes()

    def fail_replace(*_args):
        raise OSError("simulated replace interruption")

    monkeypatch.setattr(discovery_work.os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace interruption"):
        store.nominate(_nomination(source="ag-alert", received_at=101.0))

    assert path.read_bytes() == canonical
    row = store.get(MINT)
    assert row is not None
    assert row.sources == frozenset({"x-wave", "ag-alert"})


def test_dirty_nomination_retries_before_the_next_mutation(tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    assert store.nominate(_nomination()) is NominationResult.NEW
    real_replace = discovery_work.os.replace

    monkeypatch.setattr(
        discovery_work.os, "replace",
        lambda *_args: (_ for _ in ()).throw(OSError("replace failed")),
    )
    with pytest.raises(OSError, match="replace failed"):
        store.nominate(_nomination(source="ag-alert", received_at=101.0))
    assert store.health(now=101.0)["persistence_dirty"] is True

    monkeypatch.setattr(discovery_work.os, "replace", real_replace)
    assert store.nominate(_nomination(source="x-first", received_at=102.0)) is NominationResult.MERGED
    assert store.health(now=102.0)["persistence_dirty"] is False
    assert json.loads(path.read_text(encoding="utf-8"))["items"][MINT]["sources"] == [
        "ag-alert", "x-first", "x-wave",
    ]


def test_pre_replace_ack_failure_keeps_the_obligation_in_memory(tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    work = store.due(now=100.0, limit=1)[0]
    canonical = path.read_bytes()

    monkeypatch.setattr(
        discovery_work.os, "replace",
        lambda *_args: (_ for _ in ()).throw(OSError("replace failed")),
    )
    with pytest.raises(OSError, match="replace failed"):
        store.ack(work)

    assert store.get(MINT) == work
    assert path.read_bytes() == canonical


@pytest.mark.parametrize("phase", ["directory-open", "directory-fsync"])
def test_post_replace_ack_failure_adopts_visible_canonical_state(
        tmp_path, monkeypatch, phase):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    work = store.due(now=100.0, limit=1)[0]

    if phase == "directory-open":
        real_open = discovery_work.os.open

        def fail_directory_open(target, *args):
            if target == path.parent:
                raise OSError("directory open failed")
            return real_open(target, *args)

        monkeypatch.setattr(discovery_work.os, "open", fail_directory_open)
    else:
        real_fsync = discovery_work.os.fsync
        calls = 0

        def fail_directory_fsync(descriptor):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("directory fsync failed")
            return real_fsync(descriptor)

        monkeypatch.setattr(discovery_work.os, "fsync", fail_directory_fsync)

    with pytest.raises(discovery_work.DurabilityUncertainError):
        store.ack(work)

    assert store.get(MINT) is None
    assert json.loads(path.read_text(encoding="utf-8"))["items"] == {}
    assert store.health(now=100.0)["persistence_dirty"] is True


def test_retry_delay_caps_at_five_minutes(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=100)
    assert store.nominate(_nomination(received_at=0.0)) is NominationResult.NEW

    now = 0.0
    for _ in range(8):
        work = store.due(now=now, limit=1)[0]
        assert store.defer(work, now=now, error="retry")
        now = store.get(MINT).next_attempt_at

    assert now == 915.0


def test_retry_delay_uses_explicit_store_bounds(tmp_path):
    store = DiscoveryWorkStore(
        tmp_path / "work.json", max_items=100,
        retry_base_s=7.0, retry_cap_s=11.0)
    assert store.nominate(_nomination(received_at=0.0)) is NominationResult.NEW

    first = store.due(now=0.0, limit=1)[0]
    assert store.defer(first, now=0.0, error="retry")
    assert store.get(MINT).next_attempt_at == 7.0
    second = store.due(now=7.0, limit=1)[0]
    assert store.defer(second, now=7.0, error="retry")
    assert store.get(MINT).next_attempt_at == 18.0


def test_post_replace_expire_failure_adopts_visible_canonical_state(
        tmp_path, monkeypatch):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=100)
    assert store.nominate(_nomination(received_at=0.0)) is NominationResult.NEW
    real_fsync = discovery_work.os.fsync
    calls = 0

    def fail_directory_fsync(descriptor):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("directory fsync failed")
        return real_fsync(descriptor)

    monkeypatch.setattr(discovery_work.os, "fsync", fail_directory_fsync)
    with pytest.raises(discovery_work.DurabilityUncertainError):
        store.expire(now=100.0, max_age_s=1.0)

    assert store.get(MINT) is None
    assert json.loads(path.read_text(encoding="utf-8"))["items"] == {}


def test_evidence_only_work_is_durable_but_never_due_for_policy(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=10)

    assert store.nominate(_nomination(
        source="fomo:dataset", evidence_only=True,
    )) is NominationResult.NEW

    assert store.due(now=10_000.0, limit=10) == []
    recovered = DiscoveryWorkStore(path, max_items=10).get(MINT)
    assert recovered is not None
    assert recovered.sources == frozenset({"fomo:dataset"})
    assert recovered.candidate_sources == frozenset()


def test_evidence_receipts_cannot_rewrite_policy_ttl_clock(tmp_path):
    owner_now = [100.0]
    store = _DiscoveryWorkStore(
        tmp_path / "work.json", max_items=10,
        receipt_clock=lambda: owner_now[0])
    assert store.nominate(_nomination(
        received_at=0.0,
    )) is NominationResult.NEW

    owner_now[0] = 110.0
    assert store.nominate(_nomination(
        source="fomo:dataset", source_at=0.0, received_at=10_000.0,
        evidence_only=True,
    )) is NominationResult.MERGED
    current = store.get(MINT)
    assert current is not None
    assert current.first_received_at == 100.0
    assert current.last_received_at == 100.0
    assert store.expire(now=120.0, max_age_s=50.0) == []


def test_first_policy_nomination_replaces_evidence_only_ttl_clock(tmp_path):
    owner_now = [1.0]
    store = _DiscoveryWorkStore(
        tmp_path / "work.json", max_items=10,
        receipt_clock=lambda: owner_now[0])
    assert store.nominate(_nomination(
        source="fomo:dataset", source_at=1.0, received_at=9_999.0,
        evidence_only=True,
    )) is NominationResult.NEW

    owner_now[0] = 100.0
    assert store.nominate(_nomination(
        source="x-wave", source_at=100.0, received_at=0.0,
    )) is NominationResult.MERGED
    current = store.get(MINT)
    assert current is not None
    assert current.first_received_at == 100.0
    assert current.last_received_at == 100.0
    assert current.next_attempt_at == 100.0


@pytest.mark.parametrize("payload", [
    '{"version":2,"items":',
    json.dumps({"version": 3, "items": {MINT: {"sources": ["x-wave"]}}}),
    json.dumps({"version": 2.0, "items": {}}),
])
def test_corrupt_or_future_schema_fails_closed_without_overwrite(
        tmp_path, payload):
    """A NEWER schema fails closed and is never touched. CORRUPTION (K3,
    2026-09-10) is moved aside byte-for-byte as work.json.corrupt-<ts>
    and the store rebuilds itself writable — never overwritten, never
    dead until a human edits JSON."""
    path = tmp_path / "work.json"
    path.write_text(payload, encoding="utf-8")
    store = DiscoveryWorkStore(path, max_items=10)

    health = store.health(now=100.0)
    assert health["load_error_total"] == 1
    if payload.startswith('{"version":2,"items":'):        # torn write
        corrupt = [p for p in tmp_path.iterdir()
                   if p.name.startswith("work.json.corrupt-")]
        assert len(corrupt) == 1
        assert corrupt[0].read_bytes() == payload.encode("utf-8")
        assert health["load_error"] == ""
        assert health["quarantined"] == corrupt[0].name
        assert health["salvaged_rows"] == 0
        assert store.nominate(_nomination()) is NominationResult.NEW
        assert store.get(MINT) is not None
        return
    original = path.read_bytes()
    assert health["load_error"]
    assert health["quarantined"] == ""
    assert store.nominate(_nomination()) is NominationResult.REJECTED
    assert path.read_bytes() == original
    assert store.get(MINT) is None


def test_policy_cohort_totals_survive_restart(tmp_path):
    path = tmp_path / "work.json"
    other = "11111111111111111111111111111111"
    third = "Vote111111111111111111111111111111111111111"
    store = DiscoveryWorkStore(path, max_items=2, candidate_reserve=1)

    assert store.nominate(_nomination(
        source="fomo:a", evidence_only=True,
    )) is NominationResult.NEW
    assert store.nominate(_nomination(
        mint=other, source="fomo:b", evidence_only=True,
    )) is NominationResult.REJECTED
    assert store.nominate(_nomination(
        mint=third, source="x-wave",
    )) is NominationResult.NEW
    candidate = next(work for work in store.due(now=110.0, limit=10)
                     if work.mint == third)
    assert store.ack(candidate)

    restarted = DiscoveryWorkStore(path, max_items=2, candidate_reserve=1)
    health = restarted.health(now=110.0)
    assert health["accepted_total"] == 1
    assert health["resolved_total"] == 1
    assert health["refused_total"] == 1
    assert health["lost_total"] == 0

    assert restarted.nominate(_nomination(
        mint=third, source="x-wave", received_at=200.0,
    )) is NominationResult.NEW
    assert [work.mint for work in restarted.expire(
        now=300.0, max_age_s=50.0)] == [MINT, third]
    final = DiscoveryWorkStore(path, max_items=2, candidate_reserve=1).health(
        now=300.0)
    assert final["accepted_total"] == 2
    assert final["resolved_total"] == 1
    assert final["refused_total"] == 1
    assert final["lost_total"] == 1


def test_active_strategy_step_is_durable_and_moves_to_new_generation(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=10)
    assert store.nominate(_nomination(received_at=100.0)) is NominationResult.NEW
    work = store.due(now=100.0, limit=1)[0]
    _acked, _deferred, evaluating = store.settle_resolution(
        (work,), now=100.0, evaluations=(MINT,))
    old = evaluating[0]

    started = store.begin_evaluation_step(old, "green")
    assert started is not None
    assert started.active_steps == frozenset({"green"})
    recovered = DiscoveryWorkStore(path, max_items=10).get(MINT)
    assert recovered is not None
    assert recovered._generation == old._generation
    assert recovered.active_steps == frozenset({"green"})

    assert store.nominate(_nomination(
        source="ag-alert", received_at=101.0,
    )) is NominationResult.MERGED
    newer = store.get(MINT)
    assert newer is not None
    assert newer._generation > old._generation
    assert newer.active_steps == frozenset({"green"})
    checkpointed = store.checkpoint(old, "green")
    assert checkpointed is not None
    assert checkpointed._generation == newer._generation
    assert checkpointed.active_steps == frozenset()
    assert checkpointed.completed_steps == frozenset({"green"})

    final = DiscoveryWorkStore(path, max_items=10).get(MINT)
    assert final is not None
    assert final._generation == newer._generation
    assert final.completed_steps == frozenset({"green"})


# ---------------------------------------------------------------------------
# Port pins (2026-08-29): FIX-5 park semantics inside the durable inbox,
# lossless v1 `deferred` migration, and the 1E shed/ack distinction.
# ---------------------------------------------------------------------------

def test_parked_row_is_owed_but_never_offered(tmp_path):
    path = tmp_path / "work.json"
    store = DiscoveryWorkStore(path, max_items=10)

    assert store.nominate(_nomination(), parked=True) is NominationResult.NEW
    row = store.get(MINT)
    assert row is not None and row.parked
    assert store.due(now=1_000_000.0, limit=10) == []

    health = store.health(now=200.0)
    assert health["parked"] == 1
    assert health["due"] == 0
    assert health["next_attempt_at"] is None    # never wakes the owner
    assert health["policy_pending"] == 1        # owed all the same

    # durable: a restart keeps the park, exactly like a v1 deferred claim
    restarted = DiscoveryWorkStore(path, max_items=10)
    reloaded = restarted.get(MINT)
    assert reloaded is not None and reloaded.parked
    assert restarted.due(now=1_000_000.0, limit=10) == []


def test_unpark_offers_the_row_and_merge_keeps_the_park(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=10)
    assert store.nominate(_nomination(), parked=True) is NominationResult.NEW

    # a further nomination merges evidence but must not lift the park
    assert store.nominate(_nomination(
        source="ag-alert", received_at=120.0,
        kind="curated")) is NominationResult.MERGED
    merged = store.get(MINT)
    assert merged is not None and merged.parked
    assert store.due(now=1_000_000.0, limit=10) == []

    released = store.set_parked(merged, False)
    assert released is not None and not released.parked
    assert [work.mint for work in store.due(now=1_000_000.0, limit=10)] \
        == [MINT]


def test_set_parked_refuses_a_stale_snapshot(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=10)
    assert store.nominate(_nomination(), parked=True) is NominationResult.NEW
    stale = store.get(MINT)
    assert store.nominate(_nomination(
        source="ag-alert", received_at=130.0,
        kind="curated")) is NominationResult.MERGED

    assert store.set_parked(stale, False) is None       # newer row retained
    current = store.get(MINT)
    assert current is not None and current.parked


def test_nominate_many_parks_only_named_new_rows(tmp_path):
    other = "11111111111111111111111111111111"
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=10)

    results = store.nominate_many(
        (_nomination(), _nomination(mint=other, source="ag-alert",
                                    kind="curated")),
        parked_mints={other})
    assert results == (NominationResult.NEW, NominationResult.NEW)
    assert not store.get(MINT).parked
    assert store.get(other).parked
    assert [work.mint for work in store.due(now=1_000_000.0, limit=10)] \
        == [MINT]

    # merging onto the active row via a batch never parks it retroactively
    results = store.nominate_many((_nomination(source="x-first"),),
                                  parked_mints={MINT})
    assert results == (NominationResult.MERGED,)
    assert not store.get(MINT).parked


def test_v1_deferred_claim_migrates_losslessly_as_parked(tmp_path):
    path = tmp_path / "work.json"
    other = "11111111111111111111111111111111"
    path.write_text(json.dumps({
        MINT: {"sources": ["x-wave"], "claimed_at": 100.0,
               "deferred": True},
        other: {"sources": ["ag-alert"], "claimed_at": 90.0},
    }), encoding="utf-8")

    store = DiscoveryWorkStore(path, max_items=10)
    parked = store.get(MINT)
    active = store.get(other)
    assert parked is not None and parked.parked
    assert parked.first_received_at == 100.0
    assert parked.candidate_sources == frozenset({"x-wave"})
    assert active is not None and not active.parked
    assert [work.mint for work in store.due(now=1_000.0, limit=10)] == [other]

    # the park survives the v2 rewrite byte-for-byte on the next mutation
    assert store.defer(active, now=1_000.0, error="pair unavailable")
    rewritten = json.loads(path.read_text(encoding="utf-8"))
    assert rewritten["version"] == 2
    assert rewritten["items"][MINT]["parked"] is True
    assert rewritten["items"][other]["parked"] is False
    reloaded = DiscoveryWorkStore(path, max_items=10)
    assert reloaded.get(MINT).parked
    assert not reloaded.get(other).parked


def test_shed_is_a_lost_obligation_never_a_resolution(tmp_path):
    store = DiscoveryWorkStore(tmp_path / "work.json", max_items=10)
    assert store.nominate(_nomination()) is NominationResult.NEW
    row = store.get(MINT)

    assert store.shed(row)
    assert store.get(MINT) is None
    health = store.health(now=200.0)
    assert health["shed_total"] == 1
    assert health["lost_total"] == 1        # a shed candidate is LOST
    assert health["acked_total"] == 0
    assert health["resolved_total"] == 0

    # generation-safe: a stale snapshot sheds nothing
    assert store.nominate(_nomination(received_at=300.0)) \
        is NominationResult.NEW
    assert not store.shed(row)
    assert store.get(MINT) is not None
