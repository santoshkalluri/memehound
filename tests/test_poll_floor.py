"""Tracker fallback polling stays globally paced, bounded, and retriable."""
import asyncio

import pytest

from memehound import tracker as tracker_mod
from memehound.tracker import Tracker


def make(cfg):
    return Tracker(cfg, rpc=None)


def test_legacy_default_floor_is_1_2(cfg):
    t = make(cfg)
    # 600 wallets at 180s fallback: 0.3s/wallet -> floor binds
    assert t.poll_pace(600, ws_live=True) == 1.2


def test_floor_knob_raises_the_pace(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0           # deploy value
    t = make(cfg)
    assert t.poll_pace(600, ws_live=True) == 3.0


def test_small_roster_unaffected_by_floor(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0
    t = make(cfg)
    # 10 wallets at 180s fallback = 18s apart — nowhere near the floor
    assert t.poll_pace(10, ws_live=True) == 18.0


def test_ws_down_uses_tight_interval_but_keeps_floor(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0
    t = make(cfg)
    # poll_interval_s 15 over 600 wallets would be 0.025s — floor binds
    assert t.poll_pace(600, ws_live=False) == 3.0
    # and a tiny roster polls at the tight cadence
    assert t.poll_pace(3, ws_live=False) == 5.0


def test_zero_or_absent_floor_falls_back_to_legacy(cfg):
    cfg.tracker._d["poll_floor_s"] = 0
    t = make(cfg)
    assert t.poll_pace(600, ws_live=True) == 1.2


def test_large_roster_is_split_into_interval_bounded_fair_slices(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0
    t = make(cfg)
    wallets = [f"W{i:03d}" for i in range(320)]

    first = t.next_poll_slice(wallets, ws_live=True)
    second = t.next_poll_slice(wallets, ws_live=True)
    rest = t.next_poll_slice(wallets, ws_live=True)

    # One roster snapshot can no longer hold the run loop for ~16 minutes:
    # each slice consumes at most the 180-second fallback interval.
    assert len(first) == 60
    assert len(second) == 60
    assert len(rest) == 60
    assert len(first) * t.poll_pace(len(wallets), True) <= 180
    # Rotation is fair: no wallet repeats before every wallet gets a turn.
    observed = first + second + rest
    while len(observed) < len(wallets):
        observed += t.next_poll_slice(wallets, ws_live=True)
    assert observed[:len(wallets)] == wallets


def test_poll_health_names_rate_bound_full_coverage_and_oldest_age(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0
    t = make(cfg)
    for i in range(320):
        t.track(f"W{i:03d}")
    now = t._poll_started_at + 12.0

    health = t.poll_health(ws_live=True, now=now)

    assert health["estimated_full_sweep_s"] == 960.0
    assert health["estimate_warmed"] is False
    assert health["oldest_wallet_poll_age_s"] == pytest.approx(12.0, abs=0.01)
    assert health["wallets_never_polled"] == 320


def test_poll_health_is_emitted_as_rate_bound_telemetry(cfg):
    class Audit:
        def __init__(self):
            self.rows = []

        def write(self, *args, **kwargs):
            self.rows.append((args, kwargs))

    cfg.tracker._d["poll_floor_s"] = 3.0
    audit = Audit()
    t = Tracker(cfg, rpc=None, audit=audit)
    for i in range(320):
        t.track(f"W{i:03d}")

    t.report_poll_health(ws_live=True, now=t._poll_started_at + 12.0)

    args, row = audit.rows[-1]
    assert args == ("ingest", "poll-health")
    assert row["reason"] == "rate-bound-fallback"
    assert row["evidence"]["estimated_full_sweep_s"] == 960.0
    assert row["evidence"]["estimate_warmed"] is False
    assert row["evidence"]["oldest_wallet_poll_age_s"] == pytest.approx(
        12.0, abs=0.01)


def test_poll_slice_uses_existing_wallet_priority_without_starving_cycle(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0
    cfg.tracker._d["fallback_poll_s"] = 6
    t = make(cfg)
    wallets = ["NORMAL-A", "CRITICAL", "NORMAL-B"]
    t.priorities.update({"NORMAL-A": 100, "CRITICAL": 0, "NORMAL-B": 100})

    assert t.next_poll_slice(wallets, ws_live=True) == [
        "CRITICAL", "NORMAL-A"]
    assert t.next_poll_slice(wallets, ws_live=True) == ["NORMAL-B"]


def test_new_urgent_wallet_preempts_remaining_normal_cycle(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0
    cfg.tracker._d["fallback_poll_s"] = 6
    t = make(cfg)
    wallets = ["A", "B", "C", "D"]
    t.priorities.update({wallet: 100 for wallet in wallets})

    assert t.next_poll_slice(wallets, ws_live=True) == ["A", "B"]
    t.priorities["URGENT"] = 0
    assert t.next_poll_slice(wallets + ["URGENT"], ws_live=True) == [
        "URGENT", "C"]


def test_continuous_urgent_additions_cannot_starve_normal_cycle(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0
    cfg.tracker._d["fallback_poll_s"] = 3
    tracker = make(cfg)
    wallets = ["A", "B", "C"]
    # Deployed watch-only wallets use priority 80, not the default 100.
    tracker.priorities.update({wallet: 80 for wallet in wallets})
    observed = tracker.next_poll_slice(wallets, ws_live=True)

    for index in range(1, 8):
        urgent = f"U{index}"
        wallets.append(urgent)
        tracker.priorities[urgent] = 0
        observed += tracker.next_poll_slice(wallets, ws_live=True)

    assert "B" in observed


def test_new_wallet_poll_age_starts_when_it_is_tracked(cfg):
    t = make(cfg)
    t._poll_started_at -= 3600
    t.track("NEW")

    health = t.poll_health(ws_live=True, now=t._wallet_tracked_at["NEW"] + 2)

    assert health["oldest_wallet_poll_age_s"] == 2


def test_transient_transaction_miss_keeps_cursor_retriable_without_reemit(
        cfg, monkeypatch):
    class Rpc:
        def __init__(self):
            self.tx_calls = 0

        async def signatures(self, _addr, limit=25):
            assert limit == 25
            return [
                {"signature": "NEW", "err": None},
                {"signature": "OLD", "err": None},
            ]

        async def transaction(self, sig):
            assert sig == "NEW"
            self.tx_calls += 1
            return None if self.tx_calls <= 2 else {"transaction": "ok"}

    async def no_sleep(_seconds):
        return None

    async def sol_price():
        return 100.0

    rpc = Rpc()
    tracker = Tracker(cfg, rpc)
    tracker.track("W")
    tracker.cursor["W"] = "OLD"
    monkeypatch.setattr(tracker_mod.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [{
        "side": "BUY", "mint": "M", "token_amount": 10.0,
        "sol_amount": 1.0, "ts": 123.0,
    }])

    first = asyncio.run(tracker.poll_wallet("W"))
    assert first == []
    assert tracker.cursor["W"] == "OLD"

    second = asyncio.run(tracker.poll_wallet("W"))
    third = asyncio.run(tracker.poll_wallet("W"))
    assert [event.sig for event in second] == ["NEW"]
    assert third == []
    assert tracker.cursor["W"] == "NEW"
    assert rpc.tx_calls == 3
    assert [event.sig for event in tracker.feed] == ["NEW"]


def test_untrack_during_transaction_fetch_cannot_emit_or_requeue(
        cfg, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    class Rpc:
        async def transaction(self, _sig):
            started.set()
            await release.wait()
            return None

    async def no_sleep(_seconds):
        return None

    tracker = Tracker(cfg, Rpc())
    tracker.track("W")
    monkeypatch.setattr(tracker_mod.asyncio, "sleep", no_sleep)

    async def scenario():
        task = asyncio.create_task(tracker.process_sig("W", "S"))
        await started.wait()
        tracker.untrack("W")
        release.set()
        return await task

    assert asyncio.run(scenario()) == []
    assert tracker.feed == []
    assert list(tracker._fetch_retry) == []
    assert ("W", "S") not in tracker.seen


def test_untrack_during_successful_fetch_cannot_emit(cfg, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    class Rpc:
        async def transaction(self, _sig):
            started.set()
            await release.wait()
            return {"transaction": "ok"}

    tracker = Tracker(cfg, Rpc())
    tracker.track("W")
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [{
        "side": "BUY", "mint": "M", "token_amount": 10.0,
        "sol_amount": 1.0, "ts": 123.0,
    }])

    async def scenario():
        task = asyncio.create_task(tracker.process_sig("W", "S"))
        await started.wait()
        tracker.untrack("W")
        release.set()
        return await task

    assert asyncio.run(scenario()) == []
    assert tracker.feed == []
    assert ("W", "S") not in tracker.seen


def test_persistent_retry_window_reserves_capacity_for_new_signature(
        cfg, monkeypatch):
    class Rpc:
        def __init__(self):
            self.fetched = []

        async def signatures(self, _addr, limit=25):
            return ([{"signature": "NEW", "err": None}]
                    + [{"signature": f"R{i}", "err": None}
                       for i in reversed(range(6))]
                    + [{"signature": "OLD", "err": None}])

        async def transaction(self, sig):
            self.fetched.append(sig)
            return None if sig.startswith("R") else {"transaction": "ok"}

    async def no_sleep(_seconds):
        return None

    async def sol_price():
        return 100.0

    rpc = Rpc()
    tracker = Tracker(cfg, rpc)
    tracker.track("W")
    tracker.cursor["W"] = "OLD"
    for i in range(6):
        tracker._retry_fetch("W", f"R{i}")
    monkeypatch.setattr(tracker_mod.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [])

    asyncio.run(tracker.poll_wallet("W"))

    assert "NEW" in rpc.fetched


def test_retry_capacity_never_evicts_an_existing_cursor_obligation(cfg):
    monkeypatch_limit = tracker_mod.SEEN_MAX
    tracker = make(cfg)
    for i in range(monkeypatch_limit):
        tracker._retry_fetch(f"W{i}", f"S{i}")

    tracker._retry_fetch("OVERFLOW", "NEW")

    assert ("W0", "S0") in tracker._fetch_retry
    assert ("OVERFLOW", "NEW") not in tracker._fetch_retry
    assert "OVERFLOW" in tracker._fetch_retry_overflow


def test_overflow_retry_preempts_permanent_main_retries(cfg, monkeypatch):
    class Rpc:
        def __init__(self):
            self.fetched = []

        async def signatures(self, _addr, limit=25):
            return ([{"signature": "O", "err": None}]
                    + [{"signature": f"R{i}", "err": None}
                       for i in reversed(range(6))]
                    + [{"signature": "OLD", "err": None}])

        async def transaction(self, sig):
            self.fetched.append(sig)
            return {"transaction": "ok"} if sig == "O" else None

    async def no_sleep(_seconds):
        return None

    async def sol_price():
        return 100.0

    rpc = Rpc()
    tracker = Tracker(cfg, rpc)
    tracker.track("W")
    tracker.cursor["W"] = "OLD"
    for i in range(6):
        tracker._fetch_retry[("W", f"R{i}")] = None
    for i in range(tracker_mod.SEEN_MAX - 6):
        tracker._fetch_retry[(f"OTHER{i}", f"S{i}")] = None
    tracker._retry_fetch("W", "O")
    monkeypatch.setattr(tracker_mod.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [])

    asyncio.run(tracker.poll_wallet("W"))

    assert rpc.fetched[0] == "O"
    assert "O" not in tracker._fetch_retry_overflow.get("W", {})


def test_multiple_overflow_signatures_for_one_wallet_are_retained(cfg):
    tracker = make(cfg)
    for i in range(tracker_mod.SEEN_MAX):
        tracker._fetch_retry[(f"W{i}", f"S{i}")] = None

    tracker._retry_fetch("OVERFLOW", "LOST1")
    tracker._retry_fetch("OVERFLOW", "LOST2")

    assert list(tracker._fetch_retry_overflow["OVERFLOW"]) == [
        "LOST1", "LOST2"]


def test_first_poll_retries_a_ws_fetch_miss_before_setting_baseline(
        cfg, monkeypatch):
    class Rpc:
        def __init__(self):
            self.fetched = []

        async def signatures(self, _addr, limit=25):
            return [{"signature": "LATEST", "err": None}]

        async def transaction(self, sig):
            self.fetched.append(sig)
            return {"transaction": "ok"}

    async def sol_price():
        return 100.0

    rpc = Rpc()
    tracker = Tracker(cfg, rpc)
    tracker.track("W")
    tracker._retry_fetch("W", "MISSED-WS")
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [])

    asyncio.run(tracker.poll_wallet("W"))

    assert rpc.fetched == ["MISSED-WS"]
    assert tracker.cursor["W"] == "LATEST"


def test_untrack_retrack_generation_cannot_deliver_old_subscription_event(
        cfg):
    started = asyncio.Event()
    release = asyncio.Event()

    class Rpc:
        async def transaction(self, _sig):
            started.set()
            await release.wait()
            return {"transaction": "ok"}

    tracker = Tracker(cfg, Rpc())
    tracker.track("W", label="old")

    async def scenario():
        task = asyncio.create_task(tracker.process_sig("W", "S"))
        await started.wait()
        tracker.untrack("W")
        tracker.track("W", label="new")
        release.set()
        return await task

    assert asyncio.run(scenario()) == []
    assert tracker.feed == []
    assert list(tracker._fetch_retry) == []


def test_listener_untrack_stops_later_events_from_same_transaction(
        cfg, monkeypatch):
    class Rpc:
        async def transaction(self, _sig):
            return {"transaction": "ok"}

    async def sol_price():
        return 100.0

    tracker = Tracker(cfg, Rpc())
    tracker.track("W")
    delivered = []

    def listener(event):
        delivered.append(event.mint)
        tracker.untrack("W")

    tracker.listeners.append(listener)
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [
        {"side": "BUY", "mint": "M1", "token_amount": 1,
         "sol_amount": 1.0, "ts": 1.0},
        {"side": "BUY", "mint": "M2", "token_amount": 1,
         "sol_amount": 1.0, "ts": 2.0},
    ])

    asyncio.run(tracker.process_sig("W", "S"))

    assert delivered == ["M1"]
    assert [event.mint for event in tracker.feed] == ["M1"]


def test_same_transaction_can_be_parsed_for_two_tracked_wallets(
        cfg, monkeypatch):
    class Rpc:
        async def transaction(self, _sig):
            return {"transaction": "ok"}

    async def sol_price():
        return 100.0

    tracker = Tracker(cfg, Rpc())
    tracker.track("A")
    tracker.track("B")
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda _tx, wallet, _px: [{
        "side": "BUY", "mint": f"M-{wallet}", "token_amount": 1,
        "sol_amount": 1.0, "ts": 1.0,
    }])

    asyncio.run(tracker.process_sig("A", "SHARED"))
    asyncio.run(tracker.process_sig("B", "SHARED"))

    assert [(event.wallet, event.mint) for event in tracker.feed] == [
        ("A", "M-A"), ("B", "M-B")]


def test_poll_untrack_during_signature_request_cannot_restore_cursor(cfg):
    started = asyncio.Event()
    release = asyncio.Event()

    class Rpc:
        async def signatures(self, _addr, limit=25):
            started.set()
            await release.wait()
            return [{"signature": "LATEST", "err": None}]

    tracker = Tracker(cfg, Rpc())
    tracker.track("W")

    async def scenario():
        task = asyncio.create_task(tracker.poll_wallet("W"))
        await started.wait()
        tracker.untrack("W")
        release.set()
        return await task

    assert asyncio.run(scenario()) == []
    assert "W" not in tracker.cursor


def test_cursor_gap_pages_until_old_cursor_instead_of_skipping_hidden_rows(
        cfg, monkeypatch):
    signatures = [f"N{i}" for i in reversed(range(31))] + ["OLD"]

    class Rpc:
        def __init__(self):
            self.fetched = []

        async def signatures(self, _addr, limit=25, before=None):
            start = signatures.index(before) + 1 if before else 0
            return [{"signature": sig, "err": None}
                    for sig in signatures[start:start + limit]]

        async def transaction(self, sig):
            self.fetched.append(sig)
            return {"transaction": "ok"}

    async def sol_price():
        return 100.0

    rpc = Rpc()
    tracker = Tracker(cfg, rpc)
    tracker.track("W")
    tracker.cursor["W"] = "OLD"
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [])

    for _ in range(8):
        asyncio.run(tracker.poll_wallet("W"))

    assert set(rpc.fetched) == {f"N{i}" for i in range(31)}
    assert rpc.fetched == [f"N{i}" for i in range(31)]
    assert tracker.cursor["W"] == "N30"


def test_pagination_progress_survives_global_seen_lru_eviction(
        cfg, monkeypatch):
    signatures = [f"N{i}" for i in reversed(range(31))] + ["OLD"]

    class Rpc:
        def __init__(self):
            self.fetched = []

        async def signatures(self, _addr, limit=25, before=None):
            start = signatures.index(before) + 1 if before else 0
            return [{"signature": sig, "err": None}
                    for sig in signatures[start:start + limit]]

        async def transaction(self, sig):
            self.fetched.append(sig)
            return {"transaction": "ok"}

    async def sol_price():
        return 100.0

    rpc = Rpc()
    tracker = Tracker(cfg, rpc)
    tracker.track("W")
    tracker.track("OTHER")
    tracker.cursor["W"] = "OLD"
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [])

    asyncio.run(tracker.poll_wallet("W"))
    for index in range(tracker_mod.SEEN_MAX):
        asyncio.run(tracker.process_sig("OTHER", f"EVICT-{index}"))
    for _ in range(10):
        asyncio.run(tracker.poll_wallet("W"))

    w_fetches = [sig for sig in rpc.fetched if sig.startswith("N")]
    assert w_fetches == [f"N{i}" for i in range(31)]
    assert tracker.cursor["W"] == "N30"


def test_more_than_25_overflow_misses_before_baseline_are_not_lost(
        cfg, monkeypatch):
    class Rpc:
        def __init__(self):
            self.fetched = []
            self.chain = (["LATEST"]
                          + [f"O{index}" for index in reversed(range(26))])

        async def signatures(self, _addr, limit=25, before=None):
            start = self.chain.index(before) + 1 if before else 0
            return [{"signature": sig, "err": None}
                    for sig in self.chain[start:start + limit]]

        async def transaction(self, sig):
            self.fetched.append(sig)
            return {"transaction": "ok"}

    async def sol_price():
        return 100.0

    rpc = Rpc()
    tracker = Tracker(cfg, rpc)
    tracker.track("W")
    for index in range(tracker_mod.SEEN_MAX):
        tracker._fetch_retry[(f"OTHER-{index}", f"S-{index}")] = None
    for index in range(26):
        tracker._retry_fetch("W", f"O{index}")
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [])

    for _ in range(8):
        asyncio.run(tracker.poll_wallet("W"))

    assert [sig for sig in rpc.fetched if sig.startswith("O")] == [
        f"O{index}" for index in range(26)]
    assert rpc.fetched == [f"O{index}" for index in range(26)] + ["LATEST"]
    assert tracker.cursor["W"] == "LATEST"


def test_untrack_cancels_an_awaiting_listener_before_late_action(
        cfg, monkeypatch):
    listener_started = asyncio.Event()
    listener_release = asyncio.Event()
    actions = []

    class Rpc:
        async def transaction(self, _sig):
            return {"transaction": "ok"}

    async def sol_price():
        return 100.0

    async def listener(_event):
        listener_started.set()
        await listener_release.wait()
        actions.append("late-action")

    tracker = Tracker(cfg, Rpc())
    tracker.track("W")
    tracker.listeners.append(listener)
    monkeypatch.setattr(tracker_mod.S, "sol_price", sol_price)
    monkeypatch.setattr(tracker_mod, "parse_swaps", lambda *_args: [{
        "side": "BUY", "mint": "M", "token_amount": 1,
        "sol_amount": 1.0, "ts": 1.0,
    }])

    async def scenario():
        task = asyncio.create_task(tracker.process_sig("W", "S"))
        await listener_started.wait()
        tracker.untrack("W")
        listener_release.set()
        await task

    asyncio.run(scenario())
    assert actions == []


def test_wallets_behind_selects_only_cursors_predating_the_gap(cfg):
    t = make(cfg)
    for name in ("A", "B", "C"):
        t.track(name)
    gap_mono = 1000.0
    t._wallet_polled_at.update({"A": 900.0, "B": 1100.0})
    t._wallet_tracked_at["C"] = 950.0          # tracked, never polled
    behind = t.wallets_behind(gap_mono)
    assert set(behind) == {"A", "C"}           # B progressed during the gap


def test_reconnect_catchup_preempts_next_slices_without_starving(cfg):
    cfg.tracker._d["poll_floor_s"] = 3.0
    cfg.tracker._d["fallback_poll_s"] = 6
    t = make(cfg)
    wallets = ["A", "B", "C", "D"]
    for w in wallets:
        t.track(w, priority=80)

    assert t.next_poll_slice(wallets, ws_live=True) == ["A", "B"]
    accepted = t.enqueue_gap_catchup(["D", "C"], {"disconnected_mono": 1.0})
    assert accepted == 2
    # the gap wallets ride the very next slice, in the order given, and the
    # slice budget is unchanged (no starvation beyond the reported bound)
    assert t.next_poll_slice(wallets, ws_live=True) == ["D", "C"]
    # the cycle still completes: nothing was lost, nothing double-slotted
    remaining = t.next_poll_slice(wallets, ws_live=True)
    assert set(remaining) <= {"A", "B", "C", "D"}
    observed = ["A", "B", "D", "C"] + remaining
    while len(set(observed)) < len(wallets):
        observed += t.next_poll_slice(wallets, ws_live=True)
    assert set(observed) == set(wallets)


def test_catchup_cap_and_membership_bound_the_urgent_slice(cfg):
    t = make(cfg)
    for name in ("A", "B", "C"):
        t.track(name)
    t.catchup_max = 2
    accepted = t.enqueue_gap_catchup(["A", "B", "C", "GHOST"], {})
    assert accepted == 2                       # capped, untracked ignored
    assert "GHOST" not in t._catchup_pending


def test_run_does_not_credit_old_generation_poll_to_retracked_wallet(cfg):
    started = asyncio.Event()
    release = asyncio.Event()
    stop = asyncio.Event()
    tracker = Tracker(cfg, rpc=None)
    tracker.track("W")

    async def poll_wallet(_addr):
        started.set()
        await release.wait()
        stop.set()
        return []

    tracker.poll_wallet = poll_wallet
    tracker.next_poll_slice = lambda *_args: ["W"]

    async def scenario():
        task = asyncio.create_task(tracker.run(stop))
        await started.wait()
        tracker.untrack("W")
        tracker.track("W")
        release.set()
        await task

    asyncio.run(scenario())
    assert tracker.poll_health(ws_live=False)["wallets_never_polled"] == 1
