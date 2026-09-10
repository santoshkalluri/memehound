"""Wallet-WS liveness (1E, 2026-09-09 re-verification).

Before this, memehound/ws.py exposed only a `connected` bool and a
`notifications` counter; the health snapshot pulsecheck reads carried
nothing about the socket at all. An OPEN socket that pushes nothing (the
provider silently dropping subscriptions, a half-dead upstream) was
invisible in headless mode: no disconnect ever fires, so the gap ledger
never opens, and `connected` stays True forever.

Contract pinned here:
  - every DATA push (logsNotification) stamps last-message time (K4,
    2026-09-10: acks / error frames stamp last_frame only and never
    count as liveness); liveness() reports the push age (since the
    connect when nothing has arrived yet) and the frame age beside it;
  - silent_gap_s > 0: connected-but-silent past the threshold opens ONE
    wallet-ws gap through the existing gap callbacks (boundary marked
    silent=True, disconnected_mono = the last frame), the next frame
    reconnects it, a real drop while it is open never duplicates it;
  - the daemon puts liveness into discovery-health.json (wallet_ws block)
    and pulsecheck alerts on it (tests/test_pulsecheck.py).
"""
import asyncio
import json
import time
from types import SimpleNamespace

from memehound.ws import WsFeed


class _Messages:
    def __init__(self, rows):
        self._rows = iter(rows)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return json.dumps(next(self._rows))
        except StopIteration:
            raise StopAsyncIteration


def _feed(events=None):
    ws = WsFeed("https://x", lambda *_: None, lambda *_: None)
    ws.gap_feed = "wallet-ws"
    ws.gap_shard = "primary"
    if events is not None:
        ws.on_gap_open = lambda *a: events.append(("open", a))
        ws.on_gap_reconnected = lambda *a: events.append(("reconnected", a))
    return ws


def _recv(ws, rows):
    asyncio.run(ws._recv(_Messages(rows), asyncio.Event()))


def _push(sig="S1", sub=9):
    return {"jsonrpc": "2.0", "method": "logsNotification",
            "params": {"subscription": sub,
                       "result": {"value": {"signature": sig, "err": None,
                                            "logs": []}}}}


def test_liveness_reports_age_since_last_push():
    ws = _feed()
    assert ws.liveness()["last_message_age_s"] is None      # never up
    ws._note_connected()
    live = ws.liveness(now_mono=ws.connected_mono + 7.0)
    assert live["connected"] is True and live["generation"] == 1
    assert live["last_message_age_s"] == 7.0                # since connect
    _recv(ws, [{"id": 1, "result": 9}])                     # an ack frame
    assert ws.last_frame_mono > 0 and ws.last_message_mono == 0.0
    live = ws.liveness(now_mono=ws.last_frame_mono + 3.0)
    assert live["last_frame_age_s"] == 3.0                  # evidence only
    assert live["last_message_age_s"] == live["last_push_age_s"] >= 3.0
    assert live["notifications"] == 0                       # not a push
    _recv(ws, [_push()])                                    # real data
    assert ws.last_message_mono > 0
    live = ws.liveness(now_mono=ws.last_message_mono + 3.0)
    assert live["last_message_age_s"] == live["last_push_age_s"] == 3.0
    assert set(live) >= {"connected", "notifications", "generation",
                         "last_message_age_s", "last_push_age_s",
                         "last_frame_age_s", "bytes_in"}


def test_silent_open_socket_opens_one_gap_and_next_frame_reconnects_it():
    events = []
    ws = _feed(events)
    ws.silent_gap_s = 600.0
    ws._note_connected()
    _recv(ws, [_push("S1")])
    t0 = ws.last_message_mono
    assert ws.check_silence(now_mono=t0 + 599.0) is False
    assert events == []
    assert ws.check_silence(now_mono=t0 + 601.0) is True
    assert ws.check_silence(now_mono=t0 + 900.0) is False   # one gap only
    assert [k for k, _ in events] == ["open"]
    feed_name, shard, generation, boundary = events[0][1]
    assert (feed_name, shard, generation) == ("wallet-ws", "primary", 1)
    assert boundary["silent"] is True
    assert boundary["disconnected_mono"] == t0              # last frame
    assert boundary["disconnected_at"] > 0
    assert ws.connected is True                             # still open
    # an ack / error frame is NOT recovery (K4); the next DATA push is
    _recv(ws, [{"id": 2, "result": 10}, {"id": 3, "error": {"message": "x"}}])
    assert [k for k, _ in events] == ["open"]
    _recv(ws, [_push("S2")])
    assert [k for k, _ in events] == ["open", "reconnected"]
    assert events[1][1][3]["silent"] is True
    # and a later real drop is a NEW gap, not a duplicate of the old one
    ws._note_disconnected(intentional=False)
    assert [k for k, _ in events] == ["open", "reconnected", "open"]
    assert "silent" not in events[2][1][3]


def test_real_drop_while_silent_gap_open_does_not_duplicate():
    events = []
    ws = _feed(events)
    ws.silent_gap_s = 60.0
    ws._note_connected()
    ws.check_silence(now_mono=ws.connected_mono + 61.0)
    assert [k for k, _ in events] == ["open"]
    ws._note_disconnected(intentional=False)                # the same outage
    assert [k for k, _ in events] == ["open"]
    ws._note_connected()                                    # heals it
    assert [k for k, _ in events] == ["open", "reconnected"]


def test_silence_watch_off_by_default_and_never_without_connection():
    events = []
    ws = _feed(events)
    ws._note_connected()
    assert ws.silent_gap_s == 0.0
    assert ws.check_silence(now_mono=ws.connected_mono + 1e6) is False
    ws.silent_gap_s = 10.0
    ws._note_disconnected(intentional=True)
    assert ws.check_silence(now_mono=time.monotonic() + 1e6) is False
    assert events == []


def test_snapshot_carries_wallet_ws_block_and_still_validates(cfg):
    from memehound.diagnostics import (
        DISCOVERY_HEALTH_FILE, discovery_health_rows,
        write_discovery_health_snapshot)
    from memehound.discovery_schedule import SourceSchedule
    from tests.test_diagnostics import _inbox_cfg, _work_health
    import os

    _inbox_cfg(cfg)

    class Work:
        max_items = 5000

        def health(self, *, now):
            return _work_health()

    scanner = SimpleNamespace(
        _source_schedule=SourceSchedule({"gecko-lists": 30.0}),
        _discovery_now=lambda: 100.0, discovery_work=Work())
    block = {"connected": True, "notifications": 4, "generation": 2,
             "bytes_in": 10, "last_message_age_s": 12.5}
    write_discovery_health_snapshot(cfg, scanner, now=1_000.0,
                                    monotonic_now=100.0, wallet_ws=block)
    doc = json.load(open(os.path.join(cfg.data_dir, DISCOVERY_HEALTH_FILE)))
    assert doc["wallet_ws"] == block
    assert discovery_health_rows(cfg, now=1_010.0)[0].status == "OK"
    # absent stays absent (older daemons, ws off): no invented block
    write_discovery_health_snapshot(cfg, scanner, now=1_000.0,
                                    monotonic_now=100.0)
    doc = json.load(open(os.path.join(cfg.data_dir, DISCOVERY_HEALTH_FILE)))
    assert "wallet_ws" not in doc


def test_app_publishes_wallet_ws_liveness_into_the_snapshot(cfg, monkeypatch):
    from memehound import app as app_mod
    seen = {}

    def fake_writer(cfg_, scanner, **kw):
        seen.update(kw)
    monkeypatch.setattr(app_mod.diag_mod, "write_discovery_health_snapshot",
                        fake_writer)
    ws = _feed()
    ws._note_connected()
    ws.notifications = 3
    fake = SimpleNamespace(cfg=cfg, ws=ws,
                           scanner=SimpleNamespace(discovery_work=None))
    app_mod.App._publish_discovery_health(fake)
    block = seen["wallet_ws"]
    assert block["connected"] is True and block["notifications"] == 3
    assert block["generation"] == 1
    assert block["last_message_age_s"] >= 0.0
    # no ws at all (tracker.websocket off): nothing invented
    seen.clear()
    fake.ws = None
    app_mod.App._publish_discovery_health(fake)
    assert seen.get("wallet_ws") is None


def test_app_wires_silence_threshold_from_pulsecheck_knob():
    """The gap watch and the pulse alert must share one number
    (pulsecheck.wallet_ws_silent_s) so the ledger and the alert agree."""
    import inspect
    from memehound import app as app_mod
    src = inspect.getsource(app_mod)
    assert "wallet_ws_silent_s" in src
    assert "silent_gap_s" in src
