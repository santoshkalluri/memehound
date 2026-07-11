"""Event bus fan-out and archive behavior."""
from __future__ import annotations

import gzip
import json
import os
import threading
import time


def test_event_bus_fans_out_without_waiting_for_slow_subscriber():
    from memehound.eventbus import EventBus

    fast = []
    slow = []

    def fast_handler(batch):
        fast.extend(event["row"]["mint"] for event in batch)

    def slow_handler(batch):
        time.sleep(0.15)
        slow.extend(event["row"]["mint"] for event in batch)

    bus = EventBus()
    bus.subscribe("fast", fast_handler)
    bus.subscribe("slow", slow_handler)

    started = time.monotonic()
    bus.publish({"stage": "radar", "action": "candidate", "mint": "M"})
    elapsed = time.monotonic() - started

    assert elapsed < 0.05
    bus.flush(timeout=2)
    bus.close()
    assert fast == ["M"]
    assert slow == ["M"]


def test_raw_archive_subscriber_writes_compressed_payloads(tmp_path):
    from memehound.eventbus import EventBus, RawArchiveSubscriber

    bus = EventBus()
    bus.subscribe("raw", RawArchiveSubscriber(str(tmp_path / "raw")))
    bus.publish(
        {
            "stage": "api",
            "action": "response",
            "provider": "dexscreener",
            "url": "https://api.dexscreener.com/latest/dex/tokens/M",
        },
        raw={"pairs": [{"baseToken": {"symbol": "DOG"}}]},
    )
    bus.flush(timeout=2)
    bus.close()

    files = list((tmp_path / "raw").glob("**/*.jsonl.gz"))
    assert len(files) == 1
    with gzip.open(files[0], "rt", encoding="utf-8") as f:
        row = json.loads(f.readline())
    assert row["stage"] == "api"
    assert row["provider"] == "dexscreener"
    assert row["raw"]["pairs"][0]["baseToken"]["symbol"] == "DOG"


def test_event_bus_drops_when_subscriber_queue_is_full():
    from memehound.eventbus import EventBus

    def slow_handler(_batch):
        time.sleep(0.1)

    bus = EventBus()
    bus.subscribe("slow", slow_handler, max_queue=1)
    for i in range(50):
        bus.publish({"stage": "x", "action": "y", "mint": str(i)})
    bus.flush(timeout=3)
    drops = bus.stats()["slow"]["dropped"]
    bus.close()

    assert drops > 0


def test_event_bus_close_does_not_hang_when_full_queue_worker_is_stuck():
    from memehound.eventbus import EventBus

    started = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    close_calls = []

    class StuckHandler:
        def __call__(self, _batch):
            started.set()
            release.wait(timeout=1)

        def close(self):
            close_calls.append("closed")

    bus = EventBus()
    bus.subscribe("stuck", StuckHandler(), max_queue=1, batch_size=1)
    bus.publish({"stage": "x", "action": "first"})
    assert started.wait(timeout=1)
    bus.publish({"stage": "x", "action": "queued"})

    t = threading.Thread(target=lambda: (bus.close(), closed.set()),
                         daemon=True)
    t.start()
    assert closed.wait(timeout=0.5)
    assert close_calls == []
    release.set()


def test_sanitize_url_removes_secret_query_values():
    from memehound.eventbus import sanitize_url

    clean = sanitize_url(
        "https://mainnet.helius-rpc.com/SECRET/path?api-key=SECRET&x=1&token=BAD"
    )

    assert "BAD" not in clean
    assert "api-key=REDACTED" in clean
    assert "/SECRET/path" in clean

    unknown = sanitize_url("https://hooks.example.test/SECRET/path?token=BAD")
    assert "SECRET" not in unknown
    assert "BAD" not in unknown
    assert "/REDACTED/path" in unknown


def test_event_bus_queue_size_is_never_unbounded(tmp_path):
    from memehound.eventbus import build_event_bus
    from memehound.config import Section

    cfg = Section({
        "data_dir": str(tmp_path),
        "audit": {"db_enabled": False},
        "event_bus": {"enabled": True, "subscriber_queue": 0,
                      "raw_archive_enabled": True},
    })

    bus = build_event_bus(cfg)
    try:
        assert bus.stats()["raw-archive"]["max_queue"] > 0
    finally:
        bus.close()


def test_api_response_publisher_fans_out_to_default_bus(tmp_path):
    from memehound.eventbus import (
        EventBus, RawArchiveSubscriber, publish_api_response, set_default_bus,
    )

    seen = []
    bus = EventBus()
    bus.subscribe("seen", lambda batch: seen.extend(batch))
    bus.subscribe("raw", RawArchiveSubscriber(str(tmp_path / "raw")))
    set_default_bus(bus)
    try:
        publish_api_response(
            "GET",
            "https://api.example.test/path?api-key=SECRET",
            200,
            {"items": [1, 2]},
        )
        bus.flush(timeout=2)
    finally:
        set_default_bus(None)
        bus.close()

    assert seen[0]["row"]["stage"] == "api"
    assert seen[0]["row"]["action"] == "response"
    assert "SECRET" not in seen[0]["row"]["url"]
    files = list((tmp_path / "raw").glob("**/*.jsonl.gz"))
    assert files


def test_api_failure_publisher_records_status_and_sanitizes_url():
    from memehound.eventbus import (
        EventBus, publish_api_failure, set_default_bus,
    )

    seen = []
    bus = EventBus()
    bus.subscribe("seen", lambda batch: seen.extend(batch))
    set_default_bus(bus)
    try:
        publish_api_failure(
            "GET",
            "https://api.example.test/SECRET?api-key=BAD",
            429,
            "rate limited",
        )
        bus.flush(timeout=2)
    finally:
        set_default_bus(None)
        bus.close()

    row = seen[0]["row"]
    assert row["stage"] == "api"
    assert row["decision"] == "error"
    assert row["status_code"] == 429
    assert "SECRET" not in row["url"]
    assert "BAD" not in row["url"]


def test_bus_sqlite_subscriber_gets_full_retention_config(tmp_path):
    # the PRODUCTION write path: audit rows reach SQLite via the bus, so the
    # bus's LogDB must carry the same retention config as the direct writer —
    # a private copy in eventbus.py shipped the stage caps armed in tests and
    # dead in production (2026-07-10)
    from memehound import config
    from memehound.eventbus import build_event_bus

    cfg = config.load(str(tmp_path / "nonexistent.yaml"))
    cfg._d["data_dir"] = str(tmp_path / "data")
    cfg._d["audit"]["db_retention_enabled"] = True
    cfg._d["audit"]["db_retention_max_rows"] = 1000
    cfg._d["audit"]["db_retention_radar_max_rows"] = 77
    cfg._d["audit"]["db_retention_api_max_rows"] = 88
    cfg._d["audit"]["db_retention_gmgn_max_rows"] = 99
    cfg._d["audit"]["db_retention_archive_keep_days"] = 9

    bus = build_event_bus(cfg)
    try:
        sub = bus._subs["sqlite"]
        ret = sub.handler.db.retention
        assert ret["enabled"] is True
        assert ret["max_rows"] == 1000
        assert ret["stage_max_rows"] == {"radar": 77, "api": 88, "gmgn": 99}
        assert ret["archive_keep_days"] == 9
    finally:
        bus.close()


def test_raw_archive_prunes_old_days(tmp_path):
    import time as _t

    from memehound.eventbus import RawArchiveSubscriber

    root = tmp_path / "raw"
    old = root / "2026-01-01"
    old.mkdir(parents=True)
    (old / "00.jsonl.gz").write_bytes(b"")
    sub = RawArchiveSubscriber(str(root), keep_days=7)
    sub._pruned_at = -1e9                        # bypass hourly throttle
    sub([{"row": {"t": _t.time()}, "raw": {"x": 1}}])
    assert not old.exists()                      # expired day removed
    assert (root / _t.strftime("%Y-%m-%d")).exists()   # today's write landed
