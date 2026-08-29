"""Category 1D stream-gap recovery: the durable gap ledger and the
source-specific reconcilers built on it.

The owner's twelve bounded acceptance cases live here (and in the extended
feed/tracker suites) under ``test_acceptance_*`` names as they land task by
task. The governing law: reconnect/resubscribe is transport recovery, never
proof that missed events were recovered — a gap is only RECOVERED when
replay produced the events, PARTIAL when the budget or the provider fell
short, IRRECOVERABLE when the span is honestly beyond replay. Unknown stays
unknown.
"""
import json
import time

from memehound.feedgap import FeedGap, FeedGapStore, GapState


def store_at(tmp_path, name="feed-gaps.json", **kwargs):
    return FeedGapStore(str(tmp_path / name), **kwargs)


# ------------------------------------------------------------ Task 1: ledger


def test_reconnect_closes_transport_but_not_recovery(tmp_path):
    store = store_at(tmp_path)
    gap = store.open_gap("wallet-ws", "primary", at=100.0, cursor="SIG1")
    store.close_transport(gap.id, at=110.0)
    row = store.get(gap.id)
    assert row.state is GapState.RECOVERY_PENDING
    assert row.reconnected_at == 110.0
    assert row.started_at == 100.0
    assert row.boundary["cursor"] == "SIG1"


def test_duplicate_disconnects_collapse_into_one_open_gap(tmp_path):
    store = store_at(tmp_path)
    first = store.open_gap("tape", "tape2", at=50.0)
    again = store.open_gap("tape", "tape2", at=55.0)
    assert first.id == again.id
    assert store.get(first.id).started_at == 50.0        # first boundary wins
    assert len([g for g in store.rows() if g.feed == "tape"]) == 1
    # a NEW disconnect after the old gap resolved opens a NEW gap
    store.close_transport(first.id, at=60.0)
    store.mark_partial(first.id, reason="budget-exhausted", at=61.0)
    fresh = store.open_gap("tape", "tape2", at=70.0)
    assert fresh.id != first.id


def test_process_restart_preserves_pending_obligations(tmp_path):
    first = store_at(tmp_path)
    gap = first.open_gap("wallet-ws", "primary", at=100.0, cursor="SIG9")
    first.close_transport(gap.id, at=130.0)
    del first                                            # the process is gone

    second = store_at(tmp_path)
    row = second.get(gap.id)
    assert row is not None
    assert row.state is GapState.RECOVERY_PENDING
    assert row.boundary["cursor"] == "SIG9"
    assert row.reconnected_at == 130.0
    # and the obligation is still transitionable after the restart
    second.mark_recovered(gap.id, rows=3, oldest_recovered_at=101.0,
                          evidence={"cursor": "SIG9", "pages": 1}, at=140.0)
    assert second.get(gap.id).state is GapState.RECOVERED


def test_corrupt_rows_are_dropped_without_losing_good_ones(tmp_path):
    store = store_at(tmp_path)
    keep = store.open_gap("wallet-ws", "primary", at=100.0)
    path = tmp_path / "feed-gaps.json"
    payload = json.loads(path.read_text())
    payload["gaps"].append("not-a-row")
    payload["gaps"].append({"id": 5, "state": ["garbage"]})
    payload["gaps"].append({"id": "half-row", "feed": "x"})
    path.write_text(json.dumps(payload))

    reloaded = store_at(tmp_path)
    assert reloaded.get(keep.id) is not None
    assert len(reloaded.rows()) == 1

    path.write_text("{corrupt json!!!")
    assert store_at(tmp_path).rows() == []               # fresh, not a crash


def test_clock_regression_cannot_produce_negative_spans(tmp_path):
    store = store_at(tmp_path)
    gap = store.open_gap("pool", "primary", at=500.0)
    store.close_transport(gap.id, at=400.0)              # clock went backward
    row = store.get(gap.id)
    assert row.reconnected_at >= row.started_at
    health = store.health(now=450.0)                     # now before started
    for value in health.values():
        if isinstance(value, (int, float)):
            assert value >= 0


def test_recovery_failure_marks_partial_with_reason(tmp_path):
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=10.0)
    store.close_transport(gap.id, at=20.0)
    store.mark_partial(gap.id, reason="pages-capped", rows=7,
                       oldest_recovered_at=11.0, at=25.0)
    row = store.get(gap.id)
    assert row.state is GapState.PARTIAL
    assert row.reason == "pages-capped"
    assert row.recovered_rows == 7
    assert row.oldest_recovered_at == 11.0


def test_acceptance_irrecoverable_marked_not_faked(tmp_path):
    """Owner acceptance: irrecoverable marked (not faked).

    A gap the source cannot replay is recorded as IRRECOVERABLE with its
    reason — never silently closed, never labelled recovered — and the
    irrecoverable count survives restart and history eviction."""
    store = store_at(tmp_path, max_rows=4)
    gap = store.open_gap("wallet-ws", "primary", at=100.0, cursor="OLD")
    store.close_transport(gap.id, at=200.0)
    store.mark_irrecoverable(gap.id, reason="gap-older-than-max-age",
                             at=201.0)
    row = store.get(gap.id)
    assert row.state is GapState.IRRECOVERABLE
    assert row.reason == "gap-older-than-max-age"
    assert store.health(now=300.0)["irrecoverable_total"] == 1
    # bury it under max_rows of terminal history, then restart
    for index in range(6):
        g = store.open_gap("tape", f"shard{index}", at=210.0 + index)
        store.close_transport(g.id, at=220.0 + index)
        store.mark_partial(g.id, reason="x", at=221.0 + index)
    reloaded = store_at(tmp_path, max_rows=4)
    assert reloaded.health(now=300.0)["irrecoverable_total"] == 1


def test_recovered_requires_boundary_evidence(tmp_path):
    """No gap may be labelled recovered without replay evidence: a
    mark_recovered with no evidence degrades to PARTIAL, honestly named."""
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=10.0)
    store.close_transport(gap.id, at=20.0)
    store.mark_recovered(gap.id, rows=5, at=30.0)        # no evidence
    assert store.get(gap.id).state is GapState.PARTIAL
    assert store.get(gap.id).reason == "no-boundary-evidence"

    second = store.open_gap("tape", "tape1", at=40.0)
    store.close_transport(second.id, at=50.0)
    store.mark_recovered(second.id, rows=5, oldest_recovered_at=41.0,
                         evidence={"cursor": "SIG", "pages": 2}, at=55.0)
    row = store.get(second.id)
    assert row.state is GapState.RECOVERED
    assert row.recovered_rows == 5
    assert row.boundary["pages"] == 2


def test_history_is_bounded_but_obligations_never_evicted(tmp_path):
    store = store_at(tmp_path, max_rows=5)
    obligation = store.open_gap("wallet-ws", "primary", at=1.0)
    for index in range(12):
        gap = store.open_gap("tape", f"s{index}", at=10.0 + index)
        store.close_transport(gap.id, at=20.0 + index)
        store.mark_recovered(gap.id, rows=1, oldest_recovered_at=10.0,
                             evidence={"cursor": "C"}, at=21.0 + index)
    rows = store.rows()
    assert len(rows) <= 5
    assert store.get(obligation.id) is not None          # still owed
    assert store.get(obligation.id).state is GapState.OPEN


def test_boundary_stores_scalars_only_and_never_payloads(tmp_path):
    store = store_at(tmp_path)
    gap = store.open_gap(
        "pumpportal", "primary", at=5.0,
        cursor="SIG", slot=1234, note=True,
        payload={"signed_tx": "AAAA"}, rows=[1, 2, 3],
        blob=b"\x00\x01", huge="x" * 10_000)
    row = store.get(gap.id)
    assert row.boundary.get("cursor") == "SIG"
    assert row.boundary.get("slot") == 1234
    assert row.boundary.get("note") is True
    assert "payload" not in row.boundary
    assert "rows" not in row.boundary
    assert "blob" not in row.boundary
    assert len(row.boundary.get("huge", "")) <= 128
    on_disk = (tmp_path / "feed-gaps.json").read_text()
    assert "signed_tx" not in on_disk


def test_boundary_mapping_is_immutable(tmp_path):
    store = store_at(tmp_path)
    gap = store.open_gap("wallet-ws", "primary", at=1.0, cursor="S")
    try:
        gap.boundary["cursor"] = "EVIL"
        raised = False
    except TypeError:
        raised = True
    assert raised


def test_health_reports_states_ages_and_shard_truth(tmp_path):
    store = store_at(tmp_path)
    gap_open = store.open_gap("tape", "tape2", at=100.0)
    pending = store.open_gap("wallet-ws", "primary", at=110.0)
    store.close_transport(pending.id, at=120.0)
    done = store.open_gap("pool", "primary", at=100.0)
    store.close_transport(done.id, at=101.0)
    store.mark_recovered(done.id, rows=2, oldest_recovered_at=100.5,
                         evidence={"cursor": "C"}, at=102.0)

    health = store.health(now=160.0)
    assert health["open"] == 1
    assert health["recovery_pending"] == 1
    assert health["recovered"] == 1
    assert health["oldest_open_age_s"] == 60.0
    assert health["oldest_pending_age_s"] == 50.0
    assert health["irrecoverable_total"] == 0
    assert store.get(gap_open.id).state is GapState.OPEN


def test_open_gaps_can_be_listed_per_feed(tmp_path):
    store = store_at(tmp_path)
    store.open_gap("tape", "tape1", at=1.0)
    wallet = store.open_gap("wallet-ws", "primary", at=2.0)
    store.close_transport(wallet.id, at=3.0)
    tape_gaps = store.open_gaps("tape")
    assert [g.shard for g in tape_gaps] == ["tape1"]
    pending = store.pending_gaps("wallet-ws")
    assert [g.id for g in pending] == [wallet.id]


def test_gap_rows_are_frozen(tmp_path):
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1.0)
    assert isinstance(gap, FeedGap)
    try:
        gap.state = GapState.RECOVERED
        raised = False
    except AttributeError:
        raised = True
    assert raised


def test_unknown_gap_id_transitions_are_harmless(tmp_path):
    store = store_at(tmp_path)
    assert store.close_transport("nope", at=1.0) is None
    assert store.mark_partial("nope", reason="x") is None
    assert store.mark_recovered("nope", evidence={"c": 1}) is None
    assert store.mark_irrecoverable("nope", reason="x") is None
    assert store.get("nope") is None


def test_persist_failure_keeps_serving_in_memory(tmp_path, monkeypatch):
    """A failed checkpoint must not take the ledger down with it: rows stay
    correct in memory, and the next successful save writes them."""
    import os as os_module

    store = store_at(tmp_path)
    gap = store.open_gap("wallet-ws", "primary", at=1.0)
    real_replace = os_module.replace
    calls = {"fail": True}

    def flaky_replace(src, dst):
        if calls["fail"] and dst.endswith("feed-gaps.json"):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr("memehound.feedgap.os.replace", flaky_replace)
    store.close_transport(gap.id, at=2.0)                # save fails inside
    assert store.get(gap.id).state is GapState.RECOVERY_PENDING
    calls["fail"] = False
    store.mark_partial(gap.id, reason="later", at=3.0)   # save succeeds
    reloaded = store_at(tmp_path)
    assert reloaded.get(gap.id).state is GapState.PARTIAL
