"""1D rung 2 budget (2026-09-09): reconnect catch-up cannot flood a slice.

enqueue_gap_catchup caps wallets PER GAP (recovery.wallet_catchup_max),
but a flapping socket — and the primary + mirror legs each report their
own gap — can queue several gaps' worth; next_poll_slice then drained the
whole queue up to the slice budget, i.e. one flap could hand an entire
slice to catch-up and starve the rotation. The per-slice cap
(recovery.wallet_reconnect_catchup_max_per_epoch, default 25) bounds
that: at most N catch-up wallets per slice, the rest is the rotation,
and the slice budget itself is untouched (no extra RPC — order only).
"""
from memehound.tracker import Tracker


class Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append((stage, action, fields))


def _tracker(cfg, n=100):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    tr = Tracker(cfg, rpc=None, audit=Audit())
    wallets = [f"W{i:03d}" for i in range(n)]
    for w in wallets:
        tr.track(w, "manual", priority=100)
    return tr, wallets


def test_catchup_is_capped_per_slice_and_rotation_keeps_the_rest(cfg):
    tr, wallets = _tracker(cfg)
    assert cfg.tracker.fallback_poll_s == 180   # budget = 180/1.8 = 100
    urgent = []
    for gap in range(3):                        # three gaps, 25 each
        chunk = wallets[gap * 25:(gap + 1) * 25]
        assert tr.enqueue_gap_catchup(chunk, {"disconnected_at": 1.0}) == 25
        urgent += chunk
    assert len(tr._catchup_pending) == 75
    slice_ = tr.next_poll_slice(wallets, ws_live=True)
    assert len(slice_) == 100                   # the budget is unchanged
    assert slice_[:25] == urgent[:25]           # front of the slice, capped
    assert slice_[25:] and not set(slice_[25:]) & set(urgent[:25])
    assert len(tr._catchup_pending) == 50       # the rest wait their turn
    slice2 = tr.next_poll_slice(wallets, ws_live=True)
    assert slice2[:25] == urgent[25:50]


def test_catchup_cap_zero_means_no_catchup_this_slice(cfg):
    tr, wallets = _tracker(cfg, n=30)
    tr.enqueue_gap_catchup(wallets[:10], {})
    tr.catchup_max_per_epoch = 0
    slice_ = tr.next_poll_slice(wallets, ws_live=True)
    assert len(tr._catchup_pending) == 10       # parked, not dropped
    assert slice_ == sorted(wallets)[:len(slice_)]


def test_catchup_cap_default_and_config_knob():
    from memehound.config import DEFAULTS
    assert DEFAULTS["recovery"]["wallet_reconnect_catchup_max_per_epoch"] == 25
    assert DEFAULTS["recovery"]["wallet_catchup_max"] == 25


def test_app_wires_the_per_epoch_cap_onto_the_tracker():
    import inspect
    from memehound import app as app_mod
    src = inspect.getsource(app_mod)
    assert "wallet_reconnect_catchup_max_per_epoch" in src
    assert "catchup_max_per_epoch" in src
