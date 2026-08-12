from pathlib import Path
from types import SimpleNamespace

from memehound.app import App
from memehound.watchmembership import (
    MAX_GMGN_WATCH_WALLETS,
    replace_membership,
    reconcile_watch_membership,
    wallet_row_is_registered,
    write_wallet_export,
)


class FakeTracker:
    def __init__(self):
        self.tracked = []
        self.untracked = []

    def track(self, wallet, label, priority):
        self.tracked.append((wallet, label, priority))

    def untrack(self, wallet):
        self.untracked.append(wallet)


def test_reconcile_removes_kicked_wallet_and_adds_replacement():
    tracker = FakeTracker()
    current = {"KICKED", "KEPT"}

    result = reconcile_watch_membership(
        tracker,
        current=current,
        selected={"KEPT": "kept grade", "NEW": "new grade"},
        protected=set(),
        watch_on_helius=True,
    )

    assert result == {"added": {"NEW"}, "removed": {"KICKED"}}
    assert current == {"KEPT", "NEW"}
    assert tracker.untracked == ["KICKED"]
    assert tracker.tracked == [("NEW", "watch:new grade", 80)]


def test_reconcile_does_not_untrack_wallet_promoted_to_paid_roster():
    tracker = FakeTracker()
    current = {"PROMOTED", "KEPT"}

    reconcile_watch_membership(
        tracker,
        current=current,
        selected={"KEPT": "kept grade"},
        protected={"PROMOTED"},
        watch_on_helius=True,
    )

    assert current == {"KEPT"}
    assert tracker.untracked == []


def test_gmgn_only_reconcile_never_touches_helius_tracker():
    tracker = FakeTracker()
    current = {"OLD"}

    reconcile_watch_membership(
        tracker,
        current=current,
        selected={"NEW": "new grade"},
        protected=set(),
        watch_on_helius=False,
    )

    assert current == {"NEW"}
    assert tracker.tracked == []
    assert tracker.untracked == []


def test_export_replaces_membership_without_waiting_for_full_batch(tmp_path):
    path = tmp_path / "watch-wallets.txt"
    write_wallet_export(path, ["W2", "W1"])
    write_wallet_export(path, ["W2", "W3"])

    assert path.read_text().splitlines() == ["W2", "W3"]
    assert not Path(str(path) + ".tmp").exists()


def test_export_rejects_more_than_collector_capacity(tmp_path):
    path = tmp_path / "watch-wallets.txt"

    try:
        write_wallet_export(
            path, [f"wallet-{index}" for index in range(
                MAX_GMGN_WATCH_WALLETS + 1)])
    except ValueError as exc:
        assert "1000" in str(exc)
    else:
        raise AssertionError("oversized export was accepted")


def test_collector_membership_replacement_removes_one_without_batch_wait():
    registered = {"OLD", "KEPT"}

    change = replace_membership(registered, {"KEPT", "NEW"})

    assert change == {"added": {"NEW"}, "removed": {"OLD"}}
    assert registered == {"KEPT", "NEW"}
    assert wallet_row_is_registered({"wallet": "OLD"}, registered) is False
    assert wallet_row_is_registered({"wallet": "NEW"}, registered) is True


def test_app_refresh_replaces_actual_watch_tier_and_collector_export(tmp_path):
    tracker = FakeTracker()
    app = object.__new__(App)
    app.cfg = SimpleNamespace(
        data_dir=str(tmp_path),
        tracked_wallets=[],
        tracker=SimpleNamespace(
            watch_tier_max=2,
            watch_tier_active_days=0,
            watch_tier_trial_days=7,
            watch_tier_max_churn=0,
            watch_on_helius=False,
            gmgn_watch_export=str(tmp_path / "gmgn-watch-wallets.txt"),
        ),
        scout=SimpleNamespace(
            watch_near_miss_only=False,
            watch_evict_margin=0.25,
        ),
    )
    app.store = SimpleNamespace(
        wallets={}, sensors={}, slow={}, _bench=None,
        graded={
            "KEEP": {"net_sol": 4, "closed_trades": 4, "label": "keep"},
            "NEW": {"net_sol": 3, "closed_trades": 4, "label": "new"},
        },
    )
    app.sensor_wallets = set()
    app.slow_wallets = set()
    app.watch_wallets = {"KICKED", "KEEP"}
    app.tracker = tracker
    app.loglines = []
    app.headless = False

    result = app.refresh_watch_tier()

    assert result == {"added": {"NEW"}, "removed": {"KICKED"}}
    assert app.watch_wallets == {"KEEP", "NEW"}
    assert (tmp_path / "gmgn-watch-wallets.txt").read_text().splitlines() == [
        "KEEP", "NEW"]
    exported = __import__("json").loads(
        (tmp_path / "watch-tier.json").read_text())
    assert exported["watch"] == ["KEEP", "NEW"]


def test_app_refresh_hard_caps_selection_at_one_thousand(tmp_path):
    tracker = FakeTracker()
    app = object.__new__(App)
    app.cfg = SimpleNamespace(
        data_dir=str(tmp_path), tracked_wallets=[],
        tracker=SimpleNamespace(
            watch_tier_max=5000, watch_tier_active_days=0,
            watch_tier_trial_days=7, watch_tier_max_churn=0,
            watch_on_helius=False,
            gmgn_watch_export=str(tmp_path / "gmgn-watch-wallets.txt")),
        scout=SimpleNamespace(
            watch_near_miss_only=False, watch_evict_margin=0.25),
    )
    app.store = SimpleNamespace(
        wallets={}, sensors={}, slow={}, _bench=None,
        graded={
            f"W{index}": {"net_sol": 2000 - index, "closed_trades": 4}
            for index in range(1100)
        },
    )
    app.sensor_wallets = set()
    app.slow_wallets = set()
    app.watch_wallets = set()
    app.tracker = tracker
    app.loglines = []
    app.headless = False

    app.refresh_watch_tier()

    assert len(app.watch_wallets) == MAX_GMGN_WATCH_WALLETS
    assert len((tmp_path / "gmgn-watch-wallets.txt").read_text().splitlines()) == 1000


def test_collector_unit_reads_bot_export_with_safe_request_shape():
    unit = (Path(__file__).resolve().parents[1]
            / "systemd/gmgn-wallet.service").read_text()

    assert "/home/user/f2/memehound/data/gmgn-watch-wallets.txt" in unit
    assert "--chunk 25 --limit 50" in unit
    assert "/home/user/private_feeds/gmgn_wallet_watch.txt" not in unit
