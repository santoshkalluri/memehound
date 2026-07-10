"""Manual copy-wallet seam: storage round-trip, hot-reload roster, and the
priority-0 / scout-immune tracking semantics the watch daemon relies on."""
from memehound import manual_wallets
from memehound.manual_wallets import ManualWalletRoster
from memehound.tracker import Tracker

W = "Bn7z4pT9qKfW3mQe2rXsVuA8dcHgJ1LkYbNoP5CxT6Qz"
W2 = "AE4MPGvpMeCA7MwUakAxAQZTzcijPAXcFsoAQmtLrL4V"


class Cfg:
    def __init__(self, d):
        self.data_dir = d
        self.tracked_wallets = []


def test_add_load_remove_roundtrip(tmp_path):
    d = str(tmp_path)
    assert manual_wallets.load(d) == {}
    changed, msg = manual_wallets.add(d, W, "kol")
    assert changed and msg == "added"
    r = manual_wallets.load(d)
    assert W in r and r[W]["label"] == "kol"
    changed, msg = manual_wallets.add(d, W)          # idempotent refresh
    assert not changed and msg == "updated"
    changed, msg = manual_wallets.remove(d, W)
    assert changed and msg == "removed"
    assert manual_wallets.load(d) == {}
    changed, msg = manual_wallets.remove(d, W)        # remove absent
    assert not changed and msg == "not in manual list"


def test_invalid_address(tmp_path):
    changed, msg = manual_wallets.add(str(tmp_path), "short")
    assert not changed and msg.startswith("invalid")


def test_roster_hot_reload(tmp_path):
    d = str(tmp_path)
    roster = ManualWalletRoster(Cfg(d))
    assert roster.wallets() == set()
    manual_wallets.add(d, W, "x")
    roster._checked = 0.0                             # bypass 15s throttle
    assert roster.wallets() == {W}
    manual_wallets.remove(d, W)
    roster._checked = 0.0
    assert roster.wallets() == set()


def _sync_once(roster, tracker, mine, store_wallets, cfg):
    """Faithful copy of App.manual_sync's loop body (the closure itself is not
    importable). Any change here must mirror app.py:manual_sync."""
    want = roster.wallets()
    for w in want - mine:
        if w not in tracker.priorities:
            tracker.track(w, "manual", priority=0)
        mine.add(w)
    for w in mine - want:
        if w not in store_wallets and w not in (cfg.tracked_wallets or []):
            tracker.untrack(w)
        mine.discard(w)


def test_sync_tracks_priority0_then_untracks(tmp_path):
    d = str(tmp_path)
    cfg = Cfg(d)
    roster = ManualWalletRoster(cfg)
    tracker = Tracker(None, None)
    mine = set()

    manual_wallets.add(d, W)
    roster._checked = 0.0
    _sync_once(roster, tracker, mine, {}, cfg)
    assert tracker.priorities.get(W) == 0            # copy-enabled (not sensor tier)

    manual_wallets.remove(d, W)
    roster._checked = 0.0
    _sync_once(roster, tracker, mine, {}, cfg)
    assert W not in tracker.priorities               # cleanly untracked


def test_sync_does_not_untrack_scout_owned(tmp_path):
    """Removing a wallet from the manual list must NOT untrack it if the scout
    (store.wallets) still owns it — prevents stomping the earned roster."""
    d = str(tmp_path)
    cfg = Cfg(d)
    roster = ManualWalletRoster(cfg)
    tracker = Tracker(None, None)
    tracker.track(W, "scout:A", priority=0)          # scout already tracks it
    roster._checked = 0.0
    _sync_once(roster, tracker, {W}, {W}, cfg)        # manual list empty, store owns W
    assert W in tracker.priorities                    # scout ownership preserved
