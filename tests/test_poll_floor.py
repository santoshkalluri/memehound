"""Tracker poll-sweep floor knob (2026-07-28): with 608 tracked wallets the
1.2s hard floor WAS the sweep rate (180/608 << 1.2 -> 72k
getSignaturesForAddress/day). tracker.poll_floor_s makes the floor a config
knob (legacy default 1.2; deploy 3.0 = 28.8k/day, -43k calls/day). The WS
feed is realtime; the sweep only catches its misses."""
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
