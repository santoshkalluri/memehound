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
    # P2 (2026-09-10): structurally invalid rows are COUNTED, not silent
    assert reloaded.health()["rows_rejected_at_load"] == 3

    path.write_text("{corrupt json!!!")
    # P2 (2026-09-10): a corrupt snapshot is no longer a silent fresh
    # boot — it is quarantined, flagged, and the open obligation is
    # rebuilt from the WAL mirror
    rebuilt = store_at(tmp_path)
    assert rebuilt.get(keep.id) is not None
    health = rebuilt.health()
    assert health["load_error"] and health["quarantined"]
    assert (tmp_path / health["quarantined"]).exists()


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


# ------------------------------------- Task 2: transport lifecycle -> ledger


def wire_ledger(feed, store):
    """The app's wiring shape: transport lifecycle callbacks record gap
    truth in the durable ledger. Non-blocking by construction — the
    callbacks only transition ledger rows."""
    def opened(feed_name, shard, generation, boundary):
        store.open_gap(feed_name, shard, **boundary)

    def reconnected(feed_name, shard, _generation, _boundary):
        for gap in store.open_gaps(feed_name):
            if gap.shard == shard:
                store.close_transport(gap.id)

    feed.on_gap_open = opened
    feed.on_gap_reconnected = reconnected


def test_acceptance_disconnect_detected_as_durable_gap(tmp_path):
    """Owner acceptance: disconnect detection.

    Losing an established wallet stream records a durable OPEN gap with the
    disconnect boundary — visible before any reconnect happens."""
    from memehound.ws import WsFeed

    store = store_at(tmp_path)
    ws = WsFeed("https://x", lambda *_: None, lambda *_: None)
    ws.gap_feed = "wallet-ws"
    ws.gap_shard = "primary"
    wire_ledger(ws, store)

    ws._note_connected()
    ws._note_disconnected(intentional=False)

    gaps = store.open_gaps("wallet-ws")
    assert len(gaps) == 1
    assert gaps[0].state is GapState.OPEN
    assert gaps[0].boundary["disconnected_at"] > 0
    # durable: a fresh store (the restart view) sees the same obligation
    assert store_at(tmp_path).open_gaps("wallet-ws")


def test_acceptance_reconnect_is_transport_recovery_only(tmp_path):
    """Owner acceptance: reconnect.

    Resubscription success moves the gap to RECOVERY_PENDING — connected
    again, missed span still owed. It never becomes RECOVERED by transport
    alone."""
    from memehound.ws import WsFeed

    store = store_at(tmp_path)
    ws = WsFeed("https://x", lambda *_: None, lambda *_: None)
    ws.gap_feed = "wallet-ws"
    ws.gap_shard = "primary"
    wire_ledger(ws, store)

    ws._note_connected()
    ws._note_disconnected(intentional=False)
    ws._note_connected()                       # transport healed

    assert ws.connected
    rows = store.rows()
    assert len(rows) == 1
    assert rows[0].state is GapState.RECOVERY_PENDING
    assert rows[0].state is not GapState.RECOVERED
    health = store.health()
    assert health["recovery_pending"] == 1     # connected never hides this


# ------------------------------- Task 3: wallet cursors across restart


def _scripted_rpc(chain):
    """Newest-first signature chain with paging, recording tx fetches."""
    class Rpc:
        def __init__(self):
            self.fetched = []
            self.chain = list(chain)

        async def signatures(self, _addr, limit=25, before=None):
            start = self.chain.index(before) + 1 if before else 0
            return [{"signature": sig, "err": None, "blockTime": 1000 - i}
                    for i, sig in enumerate(self.chain[start:start + limit],
                                            start=start)]

        async def transaction(self, sig):
            self.fetched.append(sig)
            return {"transaction": "ok"}

    return Rpc()


def _offline_tracker(cfg, rpc, monkeypatch, store=None):
    from memehound import tracker as tracker_mod
    from memehound.tracker import Tracker

    async def sol_price():
        return 100.0

    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [])
    tracker = Tracker(cfg, rpc)
    tracker.cursor_store = store
    return tracker


def run_coro(coro):
    import asyncio
    return asyncio.run(coro)


def test_acceptance_restart_persists_wallet_cursors(cfg, tmp_path,
                                                    monkeypatch):
    """Owner acceptance: restart persistence.

    A poll-committed cursor survives the process: a brand-new Tracker on a
    fresh boot restores it at track() time instead of baselining at latest
    — the downtime span stays owed."""
    from memehound.wallet_cursor_store import WalletCursorStore

    path = str(tmp_path / "wallet-cursors.json")
    rpc = _scripted_rpc(["OLD"])
    store = WalletCursorStore(path)
    first = _offline_tracker(cfg, rpc, monkeypatch, store)
    first.track("W")
    run_coro(first.poll_wallet("W"))               # baselines at OLD
    assert first.cursor["W"] == "OLD"
    store.flush(force=True)
    del first                                      # the process is gone

    second = _offline_tracker(cfg, rpc, monkeypatch,
                              WalletCursorStore(path))
    second.track("W")
    assert second.cursor["W"] == "OLD"             # restored, not baselined


def test_acceptance_cursor_replay_is_exact_after_restart(cfg, tmp_path,
                                                         monkeypatch):
    """Owner acceptance: cursor replay exactness.

    With cursor OLD durable and 31 transactions landed while the daemon was
    down, the restarted tracker replays exactly N0..N30, oldest first, no
    skips, no duplicates, and only then advances the durable cursor."""
    from memehound.wallet_cursor_store import WalletCursorStore

    path = str(tmp_path / "wallet-cursors.json")
    store = WalletCursorStore(path)
    store.note("W", "OLD", at=time.time() - 60)
    store.flush(force=True)

    rpc = _scripted_rpc([f"N{i}" for i in reversed(range(31))] + ["OLD"])
    tracker = _offline_tracker(cfg, rpc, monkeypatch,
                               WalletCursorStore(path))
    tracker.track("W")
    for _ in range(10):
        run_coro(tracker.poll_wallet("W"))

    assert rpc.fetched == [f"N{i}" for i in range(31)]     # exact + ordered
    assert tracker.cursor["W"] == "N30"
    tracker.cursor_store.flush(force=True)
    assert WalletCursorStore(path).restore("W")["sig"] == "N30"


def test_acceptance_duplicate_signatures_process_once(cfg, monkeypatch):
    """Owner acceptance: duplicate-signature idempotence.

    The same signature arriving through the fast path and again through the
    replay walker is fetched and emitted exactly once."""
    from memehound import tracker as tracker_mod

    rpc = _scripted_rpc(["NEW", "OLD"])
    tracker = _offline_tracker(cfg, rpc, monkeypatch)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [{
        "side": "BUY", "mint": "M", "token_amount": 1.0,
        "sol_amount": 1.0, "ts": 1.0}])
    tracker.track("W")
    tracker.cursor["W"] = "OLD"

    run_coro(tracker.process_sig("W", "NEW"))      # fast path first
    for _ in range(3):
        run_coro(tracker.poll_wallet("W"))         # replay walker second

    assert rpc.fetched == ["NEW"]                  # one fetch
    assert [event.sig for event in tracker.feed] == ["NEW"]   # one emit
    assert tracker.cursor["W"] == "NEW"


def test_untrack_retrack_cannot_consume_prior_cursor_obligation(
        cfg, tmp_path, monkeypatch):
    """A re-tracked wallet is a NEW ownership generation: the prior owner's
    durable cursor is forgotten at untrack, and the fresh generation
    baselines instead of replaying the old owner's span."""
    from memehound.wallet_cursor_store import WalletCursorStore

    path = str(tmp_path / "wallet-cursors.json")
    store = WalletCursorStore(path)
    rpc = _scripted_rpc(["OLD"])
    tracker = _offline_tracker(cfg, rpc, monkeypatch, store)
    tracker.track("W")
    run_coro(tracker.poll_wallet("W"))
    assert store.restore("W")["sig"] == "OLD"

    tracker.untrack("W")
    assert store.restore("W") is None              # obligation died with it
    tracker.track("W")
    assert "W" not in tracker.cursor               # baselines fresh


def test_ancient_stored_cursor_is_skipped_and_recorded(cfg, tmp_path,
                                                       monkeypatch):
    """A stored cursor older than the wallet lane's maximum gap age is NOT
    replayed — arbitrary history must not flood the walker — and the skip
    is recorded for the ledger to mark irrecoverable, never faked."""
    from memehound.wallet_cursor_store import WalletCursorStore

    path = str(tmp_path / "wallet-cursors.json")
    store = WalletCursorStore(path)
    store.note("W", "ANCIENT", at=time.time() - 8 * 3600)
    store.flush(force=True)

    tracker = _offline_tracker(cfg, _scripted_rpc(["LATEST"]), monkeypatch,
                               WalletCursorStore(path))
    tracker.cursor_max_age_s = 6 * 3600
    tracker.track("W")
    assert "W" not in tracker.cursor
    assert [row[0] for row in tracker.cursor_restore_skipped] == ["W"]
    assert tracker.cursor_restore_skipped[0][1] >= 7 * 3600


def test_failed_checkpoint_freezes_durable_advancement(tmp_path,
                                                       monkeypatch):
    """A write failure keeps the file at its last good truth and the rows
    dirty for retry — restart replays from further back, never claims
    durability it does not have."""
    import os as os_module

    from memehound.wallet_cursor_store import WalletCursorStore

    path = str(tmp_path / "wallet-cursors.json")
    store = WalletCursorStore(path)
    store.note("W", "FIRST")
    assert store.flush(force=True)

    real_replace = os_module.replace
    fail = {"on": True}

    def flaky(src, dst):
        if fail["on"] and dst.endswith("wallet-cursors.json"):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr("memehound.wallet_cursor_store.os.replace", flaky)
    store.note("W", "SECOND")
    assert not store.flush(force=True)             # frozen, counted
    assert store.failed_flushes >= 1
    # cold attack A3.2 (round 4) changed this line's rule: the file still
    # holds FIRST, but a NEW process must not restore it — the wallet
    # moved past FIRST while the disk was full, and replaying from FIRST
    # emitted every swap since a second time. The frozen mark makes the
    # next store drop the row (stale_windows names it) so the wallet
    # baselines, audited; the retrying writer still lands SECOND below.
    fresh = WalletCursorStore(path)
    assert fresh.restore("W") is None
    assert fresh.stale_windows and fresh.stale_windows[0]["wallets"] == ["W"]

    fail["on"] = False
    assert store.flush(force=True)                 # retry succeeds
    assert WalletCursorStore(path).restore("W")["sig"] == "SECOND"


# ----------------------- Task 4: tape backfill for critical mints


def _trade_log(mint32: bytes, sol_lamports: int, user32: bytes,
               is_buy: bool = True) -> str:
    import base64
    import struct

    from memehound.launch import TRADE_EVENT_DISC

    raw = (TRADE_EVENT_DISC + mint32 + struct.pack("<Q", sol_lamports)
           + struct.pack("<Q", 10 ** 9) + bytes([1 if is_buy else 0])
           + user32 + b"\x00" * 24)
    return "Program data: " + base64.b64encode(raw).decode()


def _b58(raw: bytes) -> str:
    from solders.pubkey import Pubkey
    return str(Pubkey(raw))


MINT32 = bytes(range(32))
USER32 = bytes(range(2, 34))


class _TapeRpc:
    """Mint history: rows carry blockTime; txs carry tape Program data."""

    def __init__(self, rows):
        # rows: mint -> newest-first [(sig, block_time, log_line or None)]
        self.rows = rows
        self.sig_calls = 0
        self.fetched = []

    async def signatures(self, mint, limit=100, before=None):
        self.sig_calls += 1
        chain = self.rows.get(mint, [])
        sigs = [sig for sig, _bt, _log in chain]
        start = sigs.index(before) + 1 if before else 0
        return [{"signature": sig, "err": None, "blockTime": bt}
                for sig, bt, _log in chain[start:start + limit]]

    async def transaction(self, sig):
        self.fetched.append(sig)
        for chain in self.rows.values():
            for row_sig, bt, log in chain:
                if row_sig == sig:
                    return {"blockTime": bt,
                            "meta": {"logMessages": [log] if log else []}}
        return None


def _budget(tmp_path, per_day=1000, name="recovery-tape-spent.json"):
    from memehound.feedgap import RecoveryBudget
    return RecoveryBudget(str(tmp_path / name), per_day)


def _reconciler(tmp_path, rpc, store, emitted, per_day=1000, **kwargs):
    from memehound.feedgap import TapeGapReconciler
    return TapeGapReconciler(
        rpc, store, _budget(tmp_path, per_day), emitted.append,
        say=lambda *_: None, **kwargs)


def test_tape_backfill_replays_critical_mints_exactly(tmp_path):
    """A bounded, boundary-proven replay: only transactions inside the gap
    window are fetched, decoded with the live tape decoder, deduplicated by
    signature, and the gap is RECOVERED with replay evidence."""
    import asyncio

    mint = _b58(MINT32)
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(gap.id, at=1060.0)

    rpc = _TapeRpc({mint: [
        ("AFTER", 1100, _trade_log(MINT32, 9_000_000_000, USER32)),
        ("IN2", 1050, _trade_log(MINT32, 2_000_000_000, USER32)),
        ("IN1", 1010, _trade_log(MINT32, 1_000_000_000, USER32)),
        ("BEFORE", 900, _trade_log(MINT32, 8_000_000_000, USER32)),
    ]})
    emitted = []
    reconciler = _reconciler(tmp_path, rpc, store, emitted)

    result = asyncio.run(reconciler.recover(store.get(gap.id), [mint],
                                            now=1100.0))

    assert result.state is GapState.RECOVERED
    assert rpc.fetched == ["IN1", "IN2"]           # gap window, oldest first
    assert result.recovered_rows == 2
    assert result.oldest_recovered_at == 1010
    assert result.boundary.get("mints") == 1
    assert [round(e["sol"], 1) for e in emitted] == [1.0, 2.0]
    assert all(e["kind"] == "trade" for e in emitted)

    # duplicate delivery is impossible: replaying the same gap again emits
    # nothing new (deduplicated by signature)
    before = len(emitted)
    second = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(second.id, at=1060.0)
    asyncio.run(reconciler.recover(store.get(second.id), [mint], now=1100.0))
    assert len(emitted) == before


def test_acceptance_partial_recovery_honesty(tmp_path):
    """Owner acceptance: partial recovery honesty.

    When the page cap stops the walk before the boundary is proven, the gap
    is PARTIAL with its reason and the recovered rows counted — never
    RECOVERED, never silently complete."""
    import asyncio

    mint = _b58(MINT32)
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(gap.id, at=1060.0)

    rows = [(f"S{i}", 1055 - i, _trade_log(MINT32, 1_000_000_000, USER32))
            for i in range(30)]                    # never reaches pre-gap
    rpc = _TapeRpc({mint: rows})
    emitted = []
    reconciler = _reconciler(tmp_path, rpc, store, emitted,
                             max_pages=2, page_limit=10)

    result = asyncio.run(reconciler.recover(store.get(gap.id), [mint],
                                            now=1100.0))

    assert result.state is GapState.PARTIAL
    assert result.reason == "pages-capped"
    assert result.recovered_rows == len(emitted) > 0


def test_acceptance_recovery_budget_enforced(tmp_path):
    """Owner acceptance: recovery budget enforcement.

    Every recovery lane spends through its own persisted day governor:
    hourly pro-rata allowance, restart carry that never refunds the day,
    and an exhausted ration stops the replay mid-flight with an honest
    PARTIAL — never an unbounded backfill."""
    import asyncio
    import calendar
    import time as time_mod

    from memehound.feedgap import RecoveryBudget

    path = str(tmp_path / "recovery-tape-spent.json")
    noon = calendar.timegm(time_mod.strptime(
        "2026-08-29 12:00:00", "%Y-%m-%d %H:%M:%S"))
    budget = RecoveryBudget(path, per_day=48)
    # hourly pro-rata with the one-hour headstart: 13/24ths at noon
    assert budget.allowance(noon) == 26.0
    for _ in range(26):
        assert budget.spend(now=noon)
    assert not budget.spend(now=noon)              # ration bound
    budget.flush()

    restarted = RecoveryBudget(path, per_day=48)   # restart carries the day
    assert not restarted.spend(now=noon)           # never refunded
    assert restarted.spend(now=noon + 6 * 3600)    # accrues later

    # zero budget = the lane cannot spend at all (fail closed)
    assert not RecoveryBudget(str(tmp_path / "z.json"), per_day=0).spend()

    # and the reconciler stops at the ration with an honest partial
    mint = _b58(MINT32)
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(gap.id, at=1060.0)
    rpc = _TapeRpc({mint: [
        ("IN2", 1050, _trade_log(MINT32, 2_000_000_000, USER32)),
        ("IN1", 1010, _trade_log(MINT32, 1_000_000_000, USER32)),
        ("BEFORE", 900, None),
    ]})
    emitted = []
    reconciler = _reconciler(tmp_path, rpc, store, emitted, per_day=2)
    result = asyncio.run(reconciler.recover(store.get(gap.id), [mint],
                                            now=1100.0))
    assert result.state is GapState.PARTIAL
    assert result.reason == "budget-exhausted"


def test_every_spend_is_checkpointed_so_restarts_never_refund(tmp_path):
    """Audit FIX-4, reproduced: the 30s checkpoint throttle meant two
    rapid spends wrote 1 to disk — a restart refunded the second call,
    while the class docstring promised "restarts never refund the day".
    Every spend now lands on disk before spend() returns."""
    import calendar
    import time as time_mod

    from memehound.feedgap import RecoveryBudget

    path = str(tmp_path / "recovery-tape-spent.json")
    noon = calendar.timegm(time_mod.strptime(
        "2026-08-29 12:00:00", "%Y-%m-%d %H:%M:%S"))
    budget = RecoveryBudget(path, per_day=48)
    assert budget.spend(now=noon)
    assert budget.spend(now=noon)                  # inside the old window

    restarted = RecoveryBudget(path, per_day=48)
    assert restarted.stats(now=noon)["day_calls"] == 2   # nothing refunded
    for _ in range(24):                            # 26 allowed at noon
        assert restarted.spend(now=noon)
    assert not restarted.spend(now=noon)           # the ration still binds


# ---- fault-injection matrix: RecoveryBudget receipt write path
# (acceptance standard 2026-08-29: every durability claim ships its
# matrix — fail-once, fail-then-crash-before-retry, fail-forever,
# partial/torn write — as named tests)


def _noon():
    import calendar
    import time as time_mod
    return calendar.timegm(time_mod.strptime(
        "2026-08-29 12:00:00", "%Y-%m-%d %H:%M:%S"))


def _flaky_replace(monkeypatch, fail, suffix="spent.json"):
    import os as os_module
    real = os_module.replace

    def replace(src_path, dst):
        if fail["on"] and str(dst).endswith(suffix):
            fail["hits"] = fail.get("hits", 0) + 1
            raise OSError("disk full")
        return real(src_path, dst)

    monkeypatch.setattr("memehound.feedgap.os.replace", replace)


# ---- fault-injection matrix: FeedGapStore WAL + snapshot write paths
# (acceptance standard 2026-08-29)


def test_matrix_snapshot_fail_then_crash_gap_survives_via_wal(
        tmp_path, monkeypatch):
    """BLOCKER-2 snapshot fail-then-crash-before-retry: the WAL line is
    fsynced BEFORE memory mutates, so a snapshot failure followed by an
    immediate crash (no tick retry ever runs) still boots the gap."""
    store = store_at(tmp_path)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")
    gap = store.open_gap("wallet-ws", "primary", at=100.0)
    # crash NOW: fresh process, no retry ran
    rebooted = store_at(tmp_path)
    assert rebooted.get(gap.id) is not None
    assert rebooted.get(gap.id).state is GapState.OPEN


def test_matrix_snapshot_fail_forever_wal_holds_every_transition(
        tmp_path, monkeypatch):
    """BLOCKER-2 snapshot fail-forever: with the snapshot permanently
    failing, every transition is still durable through the WAL —
    including the terminal state and the irrecoverable counter — and the
    store is dirty-but-not-degraded (one durable path still works)."""
    store = store_at(tmp_path)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")
    gap = store.open_gap("tape", "tape1", at=100.0)
    store.close_transport(gap.id, at=110.0)
    store.mark_irrecoverable(gap.id, reason="beyond-replay")
    second = store.open_gap("pool", "primary", at=120.0)

    rebooted = store_at(tmp_path)
    assert rebooted.get(gap.id).state is GapState.IRRECOVERABLE
    assert rebooted.get(second.id).state is GapState.OPEN
    assert rebooted.health()["irrecoverable_total"] == 1
    health = store.health()
    assert health["dirty"] is True and health["failed_saves"] >= 1
    assert health["persist_degraded"] is False     # the WAL held


def test_matrix_wal_fail_once_snapshot_still_lands_truth(
        tmp_path, monkeypatch):
    """BLOCKER-2 WAL fail-once: the snapshot is the primary — a failed
    WAL line alone is counted, and the successful snapshot still lands
    the truth (no degradation)."""
    store = store_at(tmp_path)

    def broken_wal(_line):
        raise OSError("disk full")

    monkeypatch.setattr(store, "_wal_write", broken_wal)
    gap = store.open_gap("wallet-ws", "primary", at=100.0)
    assert store.health()["wal_failures"] == 1
    assert store.health()["persist_degraded"] is False
    assert store_at(tmp_path).get(gap.id) is not None    # snapshot held


def test_matrix_wal_torn_tail_is_tolerated(tmp_path, monkeypatch):
    """BLOCKER-2 partial/torn write: a crash mid-append leaves a torn
    last WAL line — replay skips it and keeps every whole line."""
    store = store_at(tmp_path)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")
    gap = store.open_gap("tape", "tape1", at=100.0)
    with open(str(tmp_path / "feed-gaps.json.wal"), "a",
              encoding="utf-8") as fh:
        fh.write('{"row": {"id": "torn')          # torn mid-append

    rebooted = store_at(tmp_path)
    assert rebooted.get(gap.id) is not None       # whole lines kept
    assert len(rebooted.rows()) == 1              # torn line skipped


def test_matrix_wal_replay_is_idempotent_over_consolidated_snapshot(
        tmp_path, monkeypatch):
    """BLOCKER-2 idempotence: replaying WAL lines that the snapshot
    already consolidated (a failed truncate) changes nothing — same
    rows, same states, same counters, on every boot."""
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=100.0)
    store.close_transport(gap.id, at=110.0)
    store.mark_partial(gap.id, reason="honest", rows=2)
    # simulate a failed truncate: re-append the full history AFTER the
    # snapshot already consolidated it
    import json as json_module
    with open(str(tmp_path / "feed-gaps.json")) as fh:
        snapshot = json_module.load(fh)
    with open(str(tmp_path / "feed-gaps.json.wal"), "a",
              encoding="utf-8") as fh:
        for row in snapshot["gaps"]:
            fh.write(json_module.dumps(
                {"row": row, "irrecoverable_total": 0}) + "\n")

    first = store_at(tmp_path)
    second = store_at(tmp_path)
    for rebooted in (first, second):
        assert len(rebooted.rows()) == 1
        assert rebooted.get(gap.id).state is GapState.PARTIAL
        assert rebooted.get(gap.id).recovered_rows == 2
        assert rebooted.health()["irrecoverable_total"] == 0


def test_matrix_snapshot_torn_file_recovers_from_wal(
        tmp_path, monkeypatch):
    """BLOCKER-2 torn snapshot: a corrupted snapshot file alone cannot
    forget obligations — boot replays the WAL and the rows return."""
    store = store_at(tmp_path)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")
    gap = store.open_gap("wallet-ws", "primary", at=100.0)
    (tmp_path / "feed-gaps.json").write_text('{"v": 1, "gaps": [{"to')

    rebooted = store_at(tmp_path)
    assert rebooted.get(gap.id) is not None


def test_matrix_both_files_fail_is_loud_degradation(
        tmp_path, monkeypatch):
    """BLOCKER-2 fail-forever on BOTH paths — the one honest absolute
    bound: when every write to the filesystem fails, nothing can
    persist. The store must keep serving from memory, count and say so
    loudly, read degraded in health, and land everything on the first
    heal."""
    said = []
    store = FeedGapStore(str(tmp_path / "feed-gaps.json"),
                         say=said.append)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")

    def broken_wal(_line):
        raise OSError("disk full")

    monkeypatch.setattr(store, "_wal_write", broken_wal)
    gap = store.open_gap("wallet-ws", "primary", at=100.0)
    store.open_gap("pool", "primary", at=101.0)

    assert store.get(gap.id) is not None           # memory keeps serving
    health = store.health()
    assert health["persist_degraded"] is True
    assert health["wal_failures"] >= 2
    assert sum(1 for line in said if "degraded" in line) == 1
    assert store_at(tmp_path).rows() == []         # the absolute bound

    # first heal lands everything and clears the degradation
    fail["on"] = False
    monkeypatch.undo()
    assert store.flush_if_dirty() is True
    assert store.health()["persist_degraded"] is False
    assert len(store_at(tmp_path).rows()) == 2


def _wal_path(tmp_path):
    return str(tmp_path / "feed-gaps.json.wal")


def _tear_wal(tmp_path, garbage='{"row": {"id": "torn'):
    with open(_wal_path(tmp_path), "a", encoding="utf-8") as fh:
        fh.write(garbage)                     # partial line, NO newline


def test_matrix_torn_tail_cannot_fuse_with_the_next_append(
        tmp_path, monkeypatch):
    """Re-verdict blocker, the exact repro inverted: gap OPEN on disk,
    torn WAL tail, snapshots failing — close_transport()'s WAL append
    must NOT fuse with the torn bytes. A restart must read the
    TRANSITION (recovery-pending), never the stale OPEN."""
    store = store_at(tmp_path)
    gap = store.open_gap("wallet-ws", "primary", at=100.0)  # OPEN on disk
    _tear_wal(tmp_path)                       # prior crash mid-append
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")

    store.close_transport(gap.id, at=110.0)   # the WAL is the only lane

    rebooted = store_at(tmp_path)
    assert rebooted.get(gap.id).state is GapState.RECOVERY_PENDING
    assert rebooted.get(gap.id).reconnected_at == 110.0


def test_matrix_torn_tail_between_appends_keeps_both(
        tmp_path, monkeypatch):
    """Torn bytes injected BETWEEN two appends mid-run: both transitions
    stay readable — the garbage is fenced off, swallowing neither
    neighbor."""
    store = store_at(tmp_path)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")
    first = store.open_gap("tape", "tape1", at=100.0)       # append A
    _tear_wal(tmp_path)
    second = store.open_gap("pool", "primary", at=101.0)    # append B

    rebooted = store_at(tmp_path)
    assert rebooted.get(first.id) is not None
    assert rebooted.get(second.id) is not None
    assert len(rebooted.rows()) == 2


def test_matrix_wal_repair_is_idempotent_across_double_boots(
        tmp_path, monkeypatch):
    """Boot repair TRUNCATES the torn tail (removed, not just skipped —
    the file physically ends at the last complete line) and is a no-op
    on every later boot: same bytes, same rows, twice over."""
    import os as os_module

    store = store_at(tmp_path)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")
    gap = store.open_gap("tape", "tape1", at=100.0)
    _tear_wal(tmp_path)

    first_boot = store_at(tmp_path)
    repaired_size = os_module.path.getsize(_wal_path(tmp_path))
    with open(_wal_path(tmp_path), "rb") as fh:
        repaired_bytes = fh.read()
    assert not repaired_bytes or repaired_bytes.endswith(b"\n")
    assert b"torn" not in repaired_bytes      # garbage REMOVED
    assert first_boot.get(gap.id) is not None

    second_boot = store_at(tmp_path)
    assert os_module.path.getsize(_wal_path(tmp_path)) == repaired_size
    assert second_boot.get(gap.id) is not None
    assert len(second_boot.rows()) == 1


def test_matrix_torn_fence_is_still_a_boundary(tmp_path, monkeypatch):
    """A fence write that itself tears leaves at worst a bare newline —
    still a boundary: the next append stays clean and replay skips the
    empty line."""
    store = store_at(tmp_path)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail, suffix="feed-gaps.json")
    first = store.open_gap("tape", "tape1", at=100.0)
    _tear_wal(tmp_path)
    with open(_wal_path(tmp_path), "a", encoding="utf-8") as fh:
        fh.write("\n")                        # the fence landed, record died
    second = store.open_gap("pool", "primary", at=101.0)

    rebooted = store_at(tmp_path)
    assert rebooted.get(first.id) is not None
    assert rebooted.get(second.id) is not None
    assert len(rebooted.rows()) == 2


def test_matrix_healthy_consolidation_compacts_the_wal_to_a_mirror(
        tmp_path):
    """P2 (2026-09-10): a successful snapshot consolidates the WAL into
    a full MIRROR (one line per live row) instead of truncating it to
    zero bytes — so a snapshot torn AFTER a good save is still
    rebuildable from the WAL alone."""
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=100.0)
    store.close_transport(gap.id, at=110.0)
    with open(_wal_path(tmp_path), encoding="utf-8") as fh:
        lines = [json.loads(line) for line in fh if line.strip()]
    assert len(lines) == 1
    assert lines[0]["row"]["state"] == "recovery-pending"
    assert store_at(tmp_path).get(gap.id).state \
        is GapState.RECOVERY_PENDING
    # pruned rows never resurrect: the mirror holds live rows only
    small = store_at(tmp_path, name="small.json", max_rows=1)
    first = small.open_gap("tape", "a", at=100.0)
    small.mark_partial(first.id, reason="x", at=101.0)
    second = small.open_gap("tape", "b", at=102.0)
    small.mark_partial(second.id, reason="x", at=103.0)
    assert len(store_at(tmp_path, name="small.json", max_rows=1).rows()) == 1


def test_matrix_budget_fail_once_refuses_without_counting(
        tmp_path, monkeypatch):
    """BLOCKER-1 fail-once: a spend whose receipt cannot land is REFUSED
    — memory unchanged, disk unchanged, one operator line, lane marked
    degraded. A budget that cannot persist receipts must not spend."""
    from memehound.feedgap import RecoveryBudget

    said = []
    path = str(tmp_path / "recovery-tape-spent.json")
    budget = RecoveryBudget(path, per_day=48, say=said.append)
    noon = _noon()
    assert budget.spend(now=noon)                  # healthy baseline: 1
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail)

    assert budget.spend(now=noon) is False         # refused, fail closed
    assert budget.stats(now=noon)["day_calls"] == 1    # memory unchanged
    assert budget.stats(now=noon)["degraded"] is True
    assert budget.stats(now=noon)["receipt_failures"] == 1
    assert sum(1 for line in said if "receipt" in line) == 1
    fail["on"] = False
    fresh = RecoveryBudget(path, per_day=48)
    assert fresh.stats(now=noon)["day_calls"] == 1     # disk unchanged


def test_matrix_budget_fail_then_recover_grants_exact_count(
        tmp_path, monkeypatch):
    """BLOCKER-1 fail-then-recover: after the disk heals the next spend
    is granted, the receipt shows exactly the granted count, and the
    degraded mark clears."""
    from memehound.feedgap import RecoveryBudget

    path = str(tmp_path / "recovery-tape-spent.json")
    budget = RecoveryBudget(path, per_day=48, say=lambda *_: None)
    noon = _noon()
    assert budget.spend(now=noon)
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail)
    assert budget.spend(now=noon) is False
    fail["on"] = False

    assert budget.spend(now=noon) is True          # healed: granted
    assert budget.stats(now=noon)["day_calls"] == 2
    assert budget.stats(now=noon)["degraded"] is False
    assert RecoveryBudget(path, per_day=48).stats(
        now=noon)["day_calls"] == 2                # disk == grants, exactly


def test_matrix_budget_fail_then_crash_disk_matches_grants(
        tmp_path, monkeypatch):
    """BLOCKER-1 fail-then-crash-before-retry: a crash right after the
    refused spend restarts to EXACTLY the granted count — never less,
    so a restart can never refund a grant (and never more, so a refusal
    never charges)."""
    from memehound.feedgap import RecoveryBudget

    path = str(tmp_path / "recovery-tape-spent.json")
    budget = RecoveryBudget(path, per_day=48, say=lambda *_: None)
    noon = _noon()
    assert budget.spend(now=noon)
    assert budget.spend(now=noon)                  # granted: 2, on disk
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail)
    assert budget.spend(now=noon) is False         # refused: still 2
    # crash NOW (no retry ever runs): a fresh process must see 2
    fail["on"] = False
    crashed = RecoveryBudget(path, per_day=48)
    assert crashed.stats(now=noon)["day_calls"] == 2
    assert crashed.spend(now=noon)                 # and keeps governing
    assert RecoveryBudget(path, per_day=48).stats(
        now=noon)["day_calls"] == 3


def test_matrix_budget_fail_forever_lane_fails_closed(
        tmp_path, monkeypatch):
    """BLOCKER-1 fail-forever: with the disk permanently broken every
    spend is refused, nothing is ever consumed, the lane stays degraded,
    and the operator line stays rate-limited to one per window."""
    from memehound.feedgap import RecoveryBudget

    said = []
    path = str(tmp_path / "recovery-tape-spent.json")
    budget = RecoveryBudget(path, per_day=48, say=said.append)
    noon = _noon()
    fail = {"on": True}
    _flaky_replace(monkeypatch, fail)
    for _ in range(10):
        assert budget.spend(now=noon) is False
    assert budget.stats(now=noon)["day_calls"] == 0
    assert budget.stats(now=noon)["degraded"] is True
    assert budget.stats(now=noon)["receipt_failures"] == 10
    assert sum(1 for line in said if "receipt" in line) == 1
    fail["on"] = False
    assert RecoveryBudget(path, per_day=48).stats(
        now=noon)["day_calls"] == 0                # nothing ever granted


def test_matrix_budget_torn_tmp_never_corrupts_the_receipt(tmp_path):
    """BLOCKER-1 partial/torn write: the receipt protocol is tmp+fsync+
    rename, so a torn write lands only in the .tmp file — the durable
    receipt keeps the last granted count and the loader never reads the
    tmp. (A corrupted MAIN file can only come from outside the protocol;
    the day then restarts at zero — the pre-existing documented load
    posture.)"""
    from memehound.feedgap import RecoveryBudget

    path = str(tmp_path / "recovery-tape-spent.json")
    budget = RecoveryBudget(path, per_day=48, say=lambda *_: None)
    noon = _noon()
    assert budget.spend(now=noon)
    assert budget.spend(now=noon)
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        fh.write('{"day": 241, "cal')             # torn mid-write
    fresh = RecoveryBudget(path, per_day=48)
    assert fresh.stats(now=noon)["day_calls"] == 2  # receipt intact


def test_ancient_tape_gap_is_marked_irrecoverable_not_replayed(tmp_path):
    import asyncio

    mint = _b58(MINT32)
    store = store_at(tmp_path)
    started = time.time() - 3600
    gap = store.open_gap("tape", "tape1", at=started)
    store.close_transport(gap.id, at=started + 3590)
    rpc = _TapeRpc({mint: []})
    emitted = []
    reconciler = _reconciler(tmp_path, rpc, store, emitted,
                             max_gap_age_s=900)

    result = asyncio.run(reconciler.recover(store.get(gap.id), [mint]))

    assert result.state is GapState.IRRECOVERABLE
    assert result.reason == "gap-older-than-max-age"
    assert rpc.sig_calls == 0                      # nothing spent on it
    assert emitted == []


class _CountingBudget:
    """Deterministic spend governor: allows exactly `allow` spends."""

    def __init__(self, allow: int):
        self.allow = int(allow)
        self.spent = 0

    def spend(self, n: int = 1, now=None) -> bool:
        if self.spent + n > self.allow:
            return False
        self.spent += n
        return True

    def refill(self, allow: int) -> None:
        self.allow = int(allow)
        self.spent = 0


def test_budget_stopped_signature_stays_owed_for_later_replay(tmp_path):
    """1D validator WARN-A pin, variant 1: dedup marked a signature seen
    BEFORE budget.spend(), so a budget-stopped signature was skipped
    PERMANENTLY on every later replay. The mark must land only after a
    successful fetch — an unfetched signature stays owed."""
    import asyncio

    from memehound.feedgap import TapeGapReconciler

    mint = _b58(MINT32)
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(gap.id, at=1060.0)
    rpc = _TapeRpc({mint: [
        ("IN2", 1050, _trade_log(MINT32, 2_000_000_000, USER32)),
        ("IN1", 1010, _trade_log(MINT32, 1_000_000_000, USER32)),
        ("BEFORE", 900, None),
    ]})
    emitted = []
    budget = _CountingBudget(allow=2)   # 1 signatures page + 1 tx fetch
    reconciler = TapeGapReconciler(rpc, store, budget, emitted.append,
                                   say=lambda *_: None)

    first = asyncio.run(reconciler.recover(store.get(gap.id), [mint],
                                           now=1100.0))
    assert first.state is GapState.PARTIAL
    assert first.reason == "budget-exhausted"
    assert rpc.fetched == ["IN1"]                  # IN2 was never fetched

    budget.refill(10)                              # a later day's ration
    second_gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(second_gap.id, at=1060.0)
    second = asyncio.run(reconciler.recover(store.get(second_gap.id),
                                            [mint], now=1100.0))

    assert rpc.fetched == ["IN1", "IN2"]           # owed sig now fetched
    assert [round(e["sol"], 1) for e in emitted] == [1.0, 2.0]
    assert second.state is GapState.RECOVERED      # boundary proven
    assert second.recovered_rows == 1              # IN1 stayed deduplicated


def test_transiently_missed_signature_stays_owed_for_later_replay(tmp_path):
    """1D validator WARN-A pin, variant 2: a tx fetch that returns None is
    a transient provider miss, not an examination — the signature must be
    retried on the next replay instead of being skipped forever."""
    import asyncio

    from memehound.feedgap import TapeGapReconciler

    mint = _b58(MINT32)

    class _FlakyRpc(_TapeRpc):
        def __init__(self, rows, miss_once: str):
            super().__init__(rows)
            self.miss_once = miss_once

        async def transaction(self, sig):
            self.fetched.append(sig)
            if sig == self.miss_once:
                self.miss_once = None
                return None
            for chain in self.rows.values():
                for row_sig, bt, log in chain:
                    if row_sig == sig:
                        return {"blockTime": bt,
                                "meta": {"logMessages": [log] if log else []}}
            return None

    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(gap.id, at=1060.0)
    rpc = _FlakyRpc({mint: [
        ("IN2", 1050, _trade_log(MINT32, 2_000_000_000, USER32)),
        ("IN1", 1010, _trade_log(MINT32, 1_000_000_000, USER32)),
        ("BEFORE", 900, None),
    ]}, miss_once="IN2")
    emitted = []
    reconciler = TapeGapReconciler(rpc, store, _CountingBudget(100),
                                   emitted.append, say=lambda *_: None)

    first = asyncio.run(reconciler.recover(store.get(gap.id), [mint],
                                           now=1100.0))
    assert first.state is GapState.PARTIAL
    assert first.reason == "tx-fetch-miss"
    assert [round(e["sol"], 1) for e in emitted] == [1.0]

    second_gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(second_gap.id, at=1060.0)
    second = asyncio.run(reconciler.recover(store.get(second_gap.id),
                                            [mint], now=1100.0))

    assert [round(e["sol"], 1) for e in emitted] == [1.0, 2.0]
    assert second.state is GapState.RECOVERED
    assert rpc.fetched.count("IN2") == 2           # miss retried, then done
    assert rpc.fetched.count("IN1") == 1           # success never refetched


def test_backfilled_trades_carry_block_time_and_backfill_tag(tmp_path):
    """1D validator WARN-B pin: a replayed trade must never masquerade as
    live tape. Every emitted backfill event carries the tx blockTime as
    ``ts`` plus a ``backfill`` tag, so consumers can use the REAL trade
    time in age/decay math instead of stamping recovery time."""
    import asyncio

    mint = _b58(MINT32)
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(gap.id, at=1060.0)
    rpc = _TapeRpc({mint: [
        ("IN2", 1050, _trade_log(MINT32, 2_000_000_000, USER32)),
        ("IN1", 1010, _trade_log(MINT32, 1_000_000_000, USER32)),
        ("BEFORE", 900, None),
    ]})
    emitted = []
    reconciler = _reconciler(tmp_path, rpc, store, emitted)

    asyncio.run(reconciler.recover(store.get(gap.id), [mint], now=1100.0))

    assert [e["ts"] for e in emitted] == [1010, 1050]
    assert all(e["backfill"] is True for e in emitted)
    assert all(e["kind"] == "trade" for e in emitted)


def test_budget_exhaustion_logs_one_line_per_gap(tmp_path):
    """Validator suggestion: a replay stopped by the day ration should say
    so in the operator log — one line naming the gap — instead of only a
    silent PARTIAL row in the ledger."""
    import asyncio

    from memehound.feedgap import PumpGapReconciler, TapeGapReconciler

    mint = _b58(MINT32)
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(gap.id, at=1060.0)
    rpc = _TapeRpc({mint: [
        ("IN1", 1010, _trade_log(MINT32, 1_000_000_000, USER32)),
        ("BEFORE", 900, None),
    ]})
    said = []
    reconciler = TapeGapReconciler(rpc, store, _CountingBudget(1),
                                   [].append, say=said.append)
    result = asyncio.run(reconciler.recover(store.get(gap.id), [mint],
                                            now=1100.0))
    assert result.reason == "budget-exhausted"
    assert sum(1 for line in said
               if gap.id in line and "budget" in line) == 1

    pump_gap = store.open_gap("pumpportal", "primary", at=1000.0)
    store.close_transport(pump_gap.id, at=1060.0)
    pump_said = []
    pump = PumpGapReconciler(_PumpRpc([]), store, _CountingBudget(0),
                             lambda *_: None, say=pump_said.append)
    pump_result = asyncio.run(pump.recover(store.get(pump_gap.id),
                                           now=1100.0))
    assert pump_result.reason == "budget-exhausted"
    assert sum(1 for line in pump_said
               if pump_gap.id in line and "budget" in line) == 1

    # a replay that never hits the ration says nothing extra
    quiet_gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(quiet_gap.id, at=1060.0)
    quiet = []
    ok = TapeGapReconciler(_TapeRpc({mint: [
        ("IN1", 1010, _trade_log(MINT32, 1_000_000_000, USER32)),
        ("BEFORE", 900, None),
    ]}), store, _CountingBudget(100), [].append, say=quiet.append)
    asyncio.run(ok.recover(store.get(quiet_gap.id), [mint], now=1100.0))
    assert not any("budget" in line for line in quiet)


def test_budget_exhaustion_wins_the_verdict_over_an_earlier_miss(
        tmp_path):
    """Validator W2, the A-then-B scenario: mint A stops on a transient
    tx-fetch-miss, then the ration dies on mint B. First-reason-wins
    used to label the PARTIAL "tx-fetch-miss" and skip the operator
    line — but the ration is what aborted every remaining mint, so
    budget exhaustion must win the verdict AND the log gate."""
    import asyncio

    from memehound.feedgap import TapeGapReconciler

    mint_a = _b58(MINT32)
    mint_b = _b58(bytes(range(1, 33)))
    store = store_at(tmp_path)
    gap = store.open_gap("tape", "tape1", at=1000.0)
    store.close_transport(gap.id, at=1060.0)

    class _MissOnceRpc(_TapeRpc):
        async def transaction(self, sig):
            if sig == "A-IN":
                self.fetched.append(sig)
                return None                    # transient miss on mint A
            return await super().transaction(sig)

    rpc = _MissOnceRpc({
        mint_a: [("A-IN", 1010, _trade_log(MINT32, 1_000_000_000, USER32)),
                 ("A-BEFORE", 900, None)],
        mint_b: [("B-IN", 1020, _trade_log(bytes(range(1, 33)),
                                           2_000_000_000, USER32)),
                 ("B-BEFORE", 900, None)],
    })
    said = []
    # 3 spends: page A + tx A + page B; the ration dies before tx B
    budget = _CountingBudget(allow=3)
    reconciler = TapeGapReconciler(rpc, store, budget, [].append,
                                   say=said.append)

    result = asyncio.run(reconciler.recover(store.get(gap.id),
                                            [mint_a, mint_b], now=1100.0))

    assert result.state is GapState.PARTIAL
    assert result.reason == "budget-exhausted"     # the ration ended it
    assert sum(1 for line in said
               if gap.id in line and "budget" in line) == 1


def test_wallet_gap_recovered_requires_drained_retry_set(cfg, tmp_path):
    """Validator suggestion: ``wallets_behind() == []`` proves every
    behind wallet was POLLED, but a poll can defer its in-gap transaction
    fetches into the bounded retry lane — marking RECOVERED while those
    signatures are still owed overstates the evidence. The mark now also
    requires the gap's wallets to have nothing pending in the retry set;
    unrelated wallets' retries never block it."""
    import time as time_mod

    from memehound.app import App

    cfg._d["data_dir"] = str(tmp_path / "data")
    app = App(cfg)
    app.audit = _AuditSpy()
    app.gapstore = store_at(tmp_path)
    now_mono = time_mod.monotonic()

    app.tracker.wallets["W"] = "manual"
    app.tracker._wallet_polled_at["W"] = now_mono           # swept past gap
    # record X (2026-09-23): the retry proof is asked of a wallet whose
    # cursor has NOT committed a head read since the dispatch (a
    # committed head proves the span; what its walk still owes above
    # it is a later span's business). W's last commit is BEFORE the gap.
    app.tracker._cursor_committed_at["W"] = now_mono - 20
    gap = app.gapstore.open_gap("wallet-ws", "primary", at=1000.0)
    app.gapstore.close_transport(gap.id, at=1060.0)
    app._wallet_gap_watch[gap.id] = {
        "since_mono": now_mono - 10, "behind": 1, "wallets": ("W",)}

    app.tracker._fetch_retry[("W", "SIG1")] = None          # still owed
    app._sweep_wallet_gap_watch(0.0)
    assert app.gapstore.get(gap.id).state is GapState.RECOVERY_PENDING
    assert gap.id in app._wallet_gap_watch                  # kept watching
    (row,) = [r for r in app.audit.rows if r["action"] == "gap-watch"]
    assert row["evidence"]["retry_pending"] == 1

    app.tracker._fetch_retry.clear()
    app.tracker._fetch_retry_overflow["W"] = {"SIG2": None}  # overflow owed
    app._sweep_wallet_gap_watch(0.0)
    assert app.gapstore.get(gap.id).state is GapState.RECOVERY_PENDING

    app.tracker._fetch_retry_overflow.clear()
    app.tracker._fetch_retry[("OTHER", "SIG9")] = None      # unrelated
    app._sweep_wallet_gap_watch(0.0)
    assert app.gapstore.get(gap.id).state is GapState.RECOVERY_PENDING
    app.tracker._cursor_committed_at["W"] = time_mod.monotonic()  # commits
    app._sweep_wallet_gap_watch(0.0)
    row = app.gapstore.get(gap.id)
    assert row.state is GapState.RECOVERED
    assert row.boundary.get("sweep") == "cursor-walker"
    assert gap.id not in app._wallet_gap_watch


def test_acceptance_shard_failure_isolation(tmp_path):
    """Owner acceptance: shard failure isolation.

    One tape shard dying neither takes the fleet down nor hides: the living
    shard keeps streaming its assignments, the dead shard's assignments are
    named uncovered, and with migration armed the critical set moves to the
    living shard while ordinary assignments stay honestly uncovered."""
    from types import SimpleNamespace

    from memehound.feeds import HeliusMintTape, TapeFleet

    def tape(name, connected):
        t = HeliusMintTape.__new__(HeliusMintTape)
        t.name = name
        t.mb_per_day = 100.0
        t.ration = "daily"
        t.events = {}
        t.last_event = 0.0
        t.shedding = False
        t._day = None
        t._day_start_bytes = 0
        t.spent_path = None
        t._carry_mb = 0.0
        t._persisted = 0.0
        t.say = lambda *_: None
        t.on_event = lambda *_: None
        t.ws = SimpleNamespace(
            wanted=set(), max_subs=4, bytes_in=0, subscribed=set(),
            connected=connected,
            want=lambda m, priority=100, _t=t: _t.ws.wanted.add(m),
            unwant=lambda m, _t=t: _t.ws.wanted.discard(m))
        return t

    alive = tape("alive", True)
    dead = tape("dead", False)
    fleet = TapeFleet([dead, alive])              # the PRIMARY is the dead one
    fleet.migrate_on_disconnect = True
    fleet.sync(["pos1", "m1", "m2", "m3"], critical={"pos1"})
    # force some ordinary assignment onto the dead shard for the proof
    if not fleet.uncovered():
        fleet._assigned["m3"] = dead
        dead.ws.wanted.add("m3")
        alive.ws.unwant("m3")
    assert fleet.coverage()["pos1"]["connected"] is True    # critical moved
    uncovered = fleet.uncovered()
    assert uncovered                                        # named, not hidden
    rows = {row["shard"]: row for row in fleet.health()}
    assert rows["dead"]["connected"] is False
    assert rows["alive"]["connected"] is True
    assert rows["alive"]["assigned"] > 0                    # isolation held


# ------------------ Task 5: pump birth/migration reconciliation


def _create_log(name: str = "DOG") -> str:
    import base64
    import struct

    from memehound.launch import CREATE_EVENT_DISC

    out = CREATE_EVENT_DISC
    for text in (name, name, "u"):
        out += struct.pack("<I", len(text)) + text.encode()
    out += MINT32 + bytes(range(1, 33)) + USER32 + b"\x00" * 40
    return "Program data: " + base64.b64encode(out).decode()


class _PumpRpc:
    """PUMP program history: newest-first rows carrying whole tx shapes."""

    def __init__(self, chain):
        # chain: newest-first [(sig, block_time, logs, token_balances)]
        self.chain = chain
        self.fetched = []

    async def signatures(self, program, limit=200, before=None):
        from memehound.launch import PUMP_PROGRAM
        assert program == PUMP_PROGRAM         # the configured Pump program
        sigs = [sig for sig, _bt, _logs, _bal in self.chain]
        start = sigs.index(before) + 1 if before else 0
        return [{"signature": sig, "err": None, "blockTime": bt}
                for sig, bt, _logs, _bal in self.chain[start:start + limit]]

    async def transaction(self, sig):
        self.fetched.append(sig)
        for row_sig, bt, logs, balances in self.chain:
            if row_sig == sig:
                return {"blockTime": bt,
                        "meta": {"logMessages": logs,
                                 "postTokenBalances": balances}}
        return None


def _pump_reconciler(tmp_path, rpc, store, nominations, per_day=1000,
                     **kwargs):
    from memehound.feedgap import PumpGapReconciler
    return PumpGapReconciler(
        rpc, store, _budget(tmp_path, per_day, "recovery-pump-spent.json"),
        lambda mint, src: nominations.append((mint, src)),
        say=lambda *_: None, **kwargs)


def test_acceptance_birth_gap_reconciliation(tmp_path):
    """Owner acceptance: birth gap reconciliation.

    A create landed inside a pumpportal outage is replayed from bounded
    Pump program history, decoded with the existing launch decoder, and
    nominated exactly once as pumpportal-backfill:create — while the
    verdict stays honestly PARTIAL because the socket's foreign-launchpad
    births have no replayable program."""
    import asyncio

    mint = _b58(MINT32)
    store = store_at(tmp_path)
    gap = store.open_gap("pumpportal", "primary", at=1000.0)
    store.close_transport(gap.id, at=1060.0)

    rpc = _PumpRpc([
        ("AFTER", 1100, ["Program log: Instruction: Buy"], []),
        ("BIRTH", 1030, ["Program log: Instruction: Create",
                         _create_log(), _trade_log(MINT32, 1_500_000_000,
                                                   USER32)], []),
        ("NOISE", 1020, ["Program log: Instruction: Sell"], []),
        ("BEFORE", 900, ["Program log: Instruction: Buy"], []),
    ])
    nominations = []
    reconciler = _pump_reconciler(tmp_path, rpc, store, nominations)

    result = asyncio.run(reconciler.recover(store.get(gap.id), now=1100.0))

    assert nominations == [(mint, "pumpportal-backfill:create")]
    assert result.state is GapState.PARTIAL
    assert result.reason == "foreign-launchpads-unreplayable"
    assert result.recovered_rows == 1
    assert result.oldest_recovered_at == 1030
    assert "BEFORE" not in rpc.fetched             # window-bounded fetches
    assert "AFTER" not in rpc.fetched

    # replaying an overlapping span nominates NOTHING twice
    second = store.open_gap("pumpportal", "primary", at=1000.0)
    store.close_transport(second.id, at=1060.0)
    asyncio.run(reconciler.recover(store.get(second.id), now=1100.0))
    assert len(nominations) == 1


def test_acceptance_migration_gap_reconciliation(tmp_path):
    """Owner acceptance: migration gap reconciliation.

    A graduation landed inside the outage is recovered from the Migrate
    log marker plus the transaction's token balances and nominated once as
    pumpportal-backfill:migration — into the same durable inbox, every
    normal gate still judging it."""
    import asyncio

    from memehound.launch import WSOL_MINT

    mint = _b58(MINT32)
    store = store_at(tmp_path)
    gap = store.open_gap("pumpportal", "primary", at=1000.0)
    store.close_transport(gap.id, at=1060.0)

    rpc = _PumpRpc([
        ("GRAD", 1040,
         ["Program log: Instruction: Migrate"],
         [{"mint": WSOL_MINT}, {"mint": mint}]),
        ("BEFORE", 900, ["Program log: Instruction: Buy"], []),
    ])
    nominations = []
    reconciler = _pump_reconciler(tmp_path, rpc, store, nominations)

    result = asyncio.run(reconciler.recover(store.get(gap.id), now=1100.0))

    assert nominations == [(mint, "pumpportal-backfill:migration")]
    assert result.state is GapState.PARTIAL
    assert result.reason == "foreign-launchpads-unreplayable"
    assert result.recovered_rows == 1


def test_pump_reconciliation_is_bounded_and_ages_out(tmp_path):
    """Outage-only and bounded: page/event caps and the budget stop the
    walk with their own reasons, and an ancient gap costs nothing."""
    import asyncio

    store = store_at(tmp_path)
    gap = store.open_gap("pumpportal", "primary", at=1000.0)
    store.close_transport(gap.id, at=1060.0)
    rows = [(f"S{i}", 1055 - i, ["Program log: Instruction: Buy"], [])
            for i in range(50)]                    # never reaches pre-gap
    rpc = _PumpRpc(rows)
    reconciler = _pump_reconciler(tmp_path, rpc, store, [],
                                  max_pages=2, page_limit=10)
    result = asyncio.run(reconciler.recover(store.get(gap.id), now=1100.0))
    assert result.state is GapState.PARTIAL
    assert result.reason == "pages-capped"

    ancient = store.open_gap("pumpportal", "primary", at=time.time() - 7200)
    store.close_transport(ancient.id, at=time.time() - 7100)
    fresh_rpc = _PumpRpc([])
    reconciler = _pump_reconciler(tmp_path, fresh_rpc, store, [],
                                  max_gap_age_s=900)
    result = asyncio.run(reconciler.recover(store.get(ancient.id)))
    assert result.state is GapState.IRRECOVERABLE
    assert result.reason == "gap-older-than-max-age"
    assert fresh_rpc.fetched == []


def test_recovered_nominations_enter_the_durable_inbox_with_provenance(
        cfg, monkeypatch, tmp_path):
    """The scanner drains gap-recovery nominations into the SAME durable
    claim store the other one-shot sources use — provenance preserved,
    acknowledged only after a genuine market examination."""
    import asyncio
    import json as json_mod

    from memehound.scanner import DISCOVERY_CLAIMS_FILE, Scanner

    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    cfg._d["data_dir"] = str(tmp_path)
    cfg._d["enrich_top_n"] = 0
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", empty_dict)
    scanner = Scanner(cfg, rpc=object())

    queue = [("RECOVERED-MINT", "pumpportal-backfill:create"),
             ("GRAD-MINT", "pumpportal-backfill:migration")]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.recovered_nominations = drain
    asyncio.run(scanner.scan())

    claims = json_mod.loads(
        (tmp_path / DISCOVERY_CLAIMS_FILE).read_text())
    assert claims["RECOVERED-MINT"]["sources"] == [
        "pumpportal-backfill:create"]
    assert claims["GRAD-MINT"]["sources"] == [
        "pumpportal-backfill:migration"]
    # unexamined: the empty dex response consumed nothing
    assert "RECOVERED-MINT" in scanner._discovery_claims


# --------------------- Task 6: held-pool current-state recovery


class _AuditSpy:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


def test_acceptance_held_position_price_refresh_after_pool_gap(cfg,
                                                               tmp_path):
    """Owner acceptance: held-position price refresh after pool gap.

    A pool feed gap queues every SUBSCRIBED held mint — open positions and
    subscribed fast bags, never unsubscribed paper bags — for an immediate
    current-mark tick, bypassing the per-mint throttle so the exit ladder
    judges the fresh print once. The audit records the gap span with
    path_complete=False; nothing invents the intragap path."""
    import time as time_mod

    from memehound.app import App
    from memehound.models import Position

    cfg._d["data_dir"] = str(tmp_path / "data")
    app = App(cfg)
    app.audit = _AuditSpy()
    now = time_mod.time()
    app.trader.positions["POS-MINT"] = Position(
        mint="POS-MINT", symbol="POS", qty=10.0, entry_price=1.0,
        opened=now, pair_address="PAIR-POS", sol_in=0.1, usd_in=10.0,
        reason="test")
    app.trader.micro_bags["BAG-MINT"] = {
        "mint": "BAG-MINT", "qty": 5.0, "route": "alive",
        "pair_address": "PAIR-BAG"}
    app.trader.micro_bags["COLD-BAG"] = {
        "mint": "COLD-BAG", "qty": 5.0, "route": "alive",
        "pair_address": "PAIR-COLD"}
    app.pair_to_mint = {"PAIR-POS": "POS-MINT", "PAIR-BAG": "BAG-MINT"}
    app._bag_subs = {"PAIR-BAG": "BAG-MINT"}      # COLD-BAG not subscribed
    app._pool_last = {"POS-MINT": 999.0, "BAG-MINT": 999.0}

    store = store_at(tmp_path)
    gap = store.open_gap("pool", "pool feed", at=now - 60)
    store.close_transport(gap.id, at=now - 5)

    refreshed = app._refresh_held_after_pool_gap(store.get(gap.id))

    assert refreshed == 2
    queued = []
    while not app.poolq.empty():
        queued.append(app.poolq.get_nowait())
    assert set(queued) == {"POS-MINT", "BAG-MINT"}
    assert "COLD-BAG" not in queued               # ordinary cadence kept
    assert "POS-MINT" not in app._pool_last       # throttle bypassed
    rows = [row for row in app.audit.rows if row["action"] == "pool-gap"]
    assert {row["mint"] for row in rows} == {"POS-MINT", "BAG-MINT"}
    for row in rows:
        assert row["decision"] == "refresh"
        assert row["reason"] == "current-state-only"
        assert row["evidence"]["pool_gap_started_at"] == now - 60
        assert row["evidence"]["pool_gap_ended_at"] == now - 5
        assert row["evidence"]["path_complete"] is False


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


# ---------------------- Task 7: rollout surfaces + adversarial gate



def test_failed_gap_checkpoint_retries_dirty_and_says_so(
        tmp_path, monkeypatch):
    """Audit FIX-3: a swallowed save failure left a gap alive only in
    RAM — restart loaded ZERO gaps and the outage was silently
    forgotten, with no further transition ever retrying. The ledger is
    the honesty organ: a failed checkpoint must mark itself dirty,
    count, say one rate-limited line, and be re-flushed by the loop
    tick — not wait for a transition that may never come."""
    import os as os_module

    said = []
    store = FeedGapStore(str(tmp_path / "feed-gaps.json"), say=said.append)
    real_replace = os_module.replace
    fail = {"on": True}

    def flaky_replace(src_path, dst):
        if fail["on"] and dst.endswith("feed-gaps.json"):
            raise OSError("disk full")
        return real_replace(src_path, dst)

    monkeypatch.setattr("memehound.feedgap.os.replace", flaky_replace)
    gap = store.open_gap("wallet-ws", "primary", at=100.0)

    # BLOCKER-2 upgraded this pin: the WAL line lands BEFORE memory, so
    # even with the snapshot failing a crash right here no longer
    # forgets the outage — a fresh store replays the WAL tail
    assert store.get(gap.id) is not None
    assert store_at(tmp_path).get(gap.id) is not None
    assert store.failed_saves >= 1
    assert store.health()["dirty"] is True
    assert store.health()["failed_saves"] >= 1
    assert sum(1 for line in said if "checkpoint" in line) == 1

    # more failures inside the rate window stay quiet in the log but
    # keep counting
    store.open_gap("pool", "primary", at=101.0)
    assert sum(1 for line in said if "checkpoint" in line) == 1
    assert store.failed_saves >= 2

    # the loop tick's retry lands the truth without any new transition
    fail["on"] = False
    assert store.flush_if_dirty() is True
    assert store.health()["dirty"] is False
    reloaded = store_at(tmp_path)
    assert reloaded.get(gap.id) is not None
    assert len(reloaded.rows()) == 2

    # clean stores no-op the tick retry
    assert store.flush_if_dirty() is True


def test_cursor_store_stats_expose_oldest_age(tmp_path):
    from memehound.wallet_cursor_store import WalletCursorStore

    store = WalletCursorStore(str(tmp_path / "wallet-cursors.json"))
    assert store.stats()["oldest_age_s"] is None
    store.note("W1", "S1", at=1000.0)
    store.note("W2", "S2", at=1600.0)
    stats = store.stats(now=1660.0)
    assert stats["oldest_age_s"] == 660.0
    assert stats["rows"] == 2


def test_restart_mid_replay_resumes_without_skipping(cfg, tmp_path,
                                                     monkeypatch):
    """Adversarial gate: a crash in the middle of a gap replay loses no
    signature — the durable cursor stays at the boundary until the whole
    backlog drains, so the restarted walker covers the full span. K5
    (2026-09-10): what the first process already processed and emitted
    rides the durable seen window and is NOT fetched or emitted twice;
    the two processes together cover every signature exactly once."""
    from memehound.wallet_cursor_store import WalletCursorStore

    path = str(tmp_path / "wallet-cursors.json")
    store = WalletCursorStore(path)
    store.note("W", "OLD", at=time.time() - 60)
    store.flush(force=True)

    chain = [f"N{i}" for i in reversed(range(12))] + ["OLD"]
    rpc = _scripted_rpc(chain)
    first = _offline_tracker(cfg, rpc, monkeypatch, WalletCursorStore(path))
    first.track("W")
    run_coro(first.poll_wallet("W"))               # partial progress only
    first.cursor_store.flush(force=True)
    assert first.cursor.get("W") == "OLD"          # boundary not consumed
    del first                                      # crash mid-replay

    rpc2 = _scripted_rpc(chain)
    second = _offline_tracker(cfg, rpc2, monkeypatch,
                              WalletCursorStore(path))
    second.track("W")
    assert second.cursor["W"] == "OLD"
    for _ in range(6):
        run_coro(second.poll_wallet("W"))
    everything = {f"N{i}" for i in range(12)}
    assert set(rpc.fetched) and set(rpc.fetched) < everything   # partial
    assert set(rpc2.fetched) == everything - set(rpc.fetched)   # the rest
    assert set(rpc.fetched) | set(rpc2.fetched) == everything   # no skips
    assert second.cursor["W"] == "N11"


def test_roster_change_mid_catchup_cannot_deliver_stale_work(cfg):
    """Adversarial gate: a wallet untracked (and re-tracked) after being
    queued for catch-up never rides the urgent slice as its old owner."""
    from memehound.tracker import Tracker

    tracker = Tracker(cfg, rpc=None)
    for name in ("A", "B"):
        tracker.track(name, priority=80)
    tracker.enqueue_gap_catchup(["A", "B"], {})
    tracker.untrack("A")
    selected = tracker.next_poll_slice(["B"], ws_live=True)
    assert "A" not in selected
    assert "B" in selected


def test_wallet_gap_recovered_requires_complete_cursor_replay(cfg, tmp_path):
    """1D (2026-09-09): Tracker.run stamps a wallet polled even when
    poll_wallet loaded only a partial signature page (old cursor not yet
    found, continuation owed) or still holds unfetched in-gap rows. Neither
    is recovered evidence: the ledger stays RECOVERY_PENDING and one
    bounded audit row says what is still owed."""
    import time as time_mod
    from collections import OrderedDict

    from memehound.app import App

    cfg._d["data_dir"] = str(tmp_path / "data")
    app = App(cfg)
    app.audit = _AuditSpy()
    app.gapstore = store_at(tmp_path)
    now_mono = time_mod.monotonic()
    app.tracker.wallets["W"] = "manual"
    app.tracker._wallet_polled_at["W"] = now_mono           # "polled" ...
    # record X (2026-09-23): the replay proof is asked of a wallet whose
    # cursor has NOT committed a head read since the dispatch; W's last
    # commit is BEFORE the gap, so its continuation / backlog are named
    app.tracker._cursor_committed_at["W"] = now_mono - 20
    gap = app.gapstore.open_gap("wallet-ws", "primary", at=1000.0)
    app.gapstore.close_transport(gap.id, at=1060.0)
    app._wallet_gap_watch[gap.id] = {
        "since_mono": now_mono - 10, "behind": 1, "wallets": ("W",)}

    app.tracker._poll_gap_before["W"] = "N7"     # ... but page 1 only
    app._sweep_wallet_gap_watch(0.0)
    assert app.gapstore.get(gap.id).state is GapState.RECOVERY_PENDING
    rows = [r for r in app.audit.rows if r["action"] == "gap-watch"]
    assert len(rows) == 1 and rows[0]["reason"] == "replay-incomplete"
    assert rows[0]["evidence"]["pending"]["W"] == {"continuation": "N7",
                                                   "backlog": 0}
    app._sweep_wallet_gap_watch(0.0)             # the 2s sweep: no new row
    assert len([r for r in app.audit.rows if r["action"] == "gap-watch"]) == 1

    app.tracker._poll_gap_before.pop("W")
    app.tracker._poll_gap_rows["W"] = OrderedDict([("N8", None)])  # unfetched
    app._sweep_wallet_gap_watch(0.0)
    assert app.gapstore.get(gap.id).state is GapState.RECOVERY_PENDING

    app.tracker._poll_gap_rows.pop("W")
    app._sweep_wallet_gap_watch(0.0)
    assert app.gapstore.get(gap.id).state is GapState.RECOVERY_PENDING
    app.tracker._cursor_committed_at["W"] = time_mod.monotonic()  # commits
    app._sweep_wallet_gap_watch(0.0)
    row = app.gapstore.get(gap.id)
    assert row.state is GapState.RECOVERED
    assert gap.id not in app._wallet_gap_watch
