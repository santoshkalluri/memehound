"""Jupiter call meter: counting only — it must never refuse or lose a day."""
import json
import os
import subprocess
import sys
import time

import pytest

from memehound import jupiter_meter
# captured at collection time, before conftest's autouse _offline_prices
# fixture swaps sources.jup_prices for a stub
from memehound.sources import jup_prices as _real_jup_prices


def test_default_path_isolated_from_legacy_writers():
    assert os.path.basename(jupiter_meter.DEFAULT_STATE_PATH) == (
        "jupiter-spent-v2.json")
    assert jupiter_meter.DEFAULT_STATE_PATH != os.path.join(
        os.path.dirname(jupiter_meter.DEFAULT_STATE_PATH),
        "jupiter-spent.json")


def _reset(monkeypatch, tmp_path):
    monkeypatch.setattr(jupiter_meter, "STATE_PATH",
                        str(tmp_path / "jupiter-spent.json"))
    monkeypatch.setattr(jupiter_meter, "_state", None)
    monkeypatch.setattr(jupiter_meter, "_dirty", False)
    monkeypatch.setattr(jupiter_meter, "_last_flush", 0.0)


def test_purpose_bucketing_and_invariant(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    jupiter_meter.record("price")
    jupiter_meter.record("price", "failed")
    jupiter_meter.record("quote")
    jupiter_meter.record("swap")
    jupiter_meter.record("no-such-purpose")        # -> "other", never a crash
    jupiter_meter.record("quote", "weird-outcome")  # -> counted as failed
    st = jupiter_meter.snapshot()
    assert st["calls"] == 6
    assert st["calls"] == sum(st["outcomes"].values())
    assert st["purposes"]["price"] == {"calls": 2, "ok": 1, "failed": 1,
                                       "error": 0}
    assert st["purposes"]["quote"] == {"calls": 2, "ok": 1, "failed": 1,
                                       "error": 0}
    assert st["purposes"]["swap"]["calls"] == 1
    assert st["purposes"]["other"]["calls"] == 1


def test_restart_mid_day_does_not_zero_the_total(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    jupiter_meter.record("price")
    jupiter_meter.record("quote")
    jupiter_meter.flush()
    # "restart": a new process starts with no in-memory state
    monkeypatch.setattr(jupiter_meter, "_state", None)
    jupiter_meter.record("price")
    st = jupiter_meter.snapshot()
    assert st["calls"] == 3
    assert st["purposes"]["price"]["calls"] == 2


def test_utc_midnight_rolls_the_counters(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    jupiter_meter.record("price")
    assert jupiter_meter.snapshot()["calls"] == 1
    real = time.gmtime()
    bumped = time.struct_time(
        (real.tm_year, real.tm_mon, real.tm_mday, real.tm_hour, real.tm_min,
         real.tm_sec, real.tm_wday, (real.tm_yday % 365) + 1, real.tm_isdst))
    monkeypatch.setattr(jupiter_meter.time, "gmtime", lambda *a: bumped)
    jupiter_meter.record("quote")
    st = jupiter_meter.snapshot()
    assert st["day"] == bumped.tm_yday
    assert st["calls"] == 1                       # yesterday is gone
    assert st["purposes"]["price"]["calls"] == 0
    assert st["purposes"]["quote"]["calls"] == 1


def test_meter_never_raises_even_when_disk_is_hostile(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    # state path points into a directory that does not exist -> every write
    # fails; recording must stay silent and the call must never be blocked
    monkeypatch.setattr(jupiter_meter, "STATE_PATH",
                        str(tmp_path / "no-such-dir" / "jupiter-spent.json"))
    for _ in range(500):
        jupiter_meter.record("price")
    jupiter_meter.flush()                          # write fails silently too
    assert jupiter_meter.snapshot()["calls"] == 500
    jupiter_meter.record(None, None)               # garbage in, no exception


def test_corrupt_state_file_degrades_to_fresh_day(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    (tmp_path / "jupiter-spent.json").write_text("{not json")
    jupiter_meter.record("price")
    assert jupiter_meter.snapshot()["calls"] == 1


def test_bad_day_type_is_replaced_by_a_valid_total(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    state = tmp_path / "jupiter-spent.json"
    state.write_text('{"day": "not-an-int", "calls": 99}')
    jupiter_meter.record("price")
    jupiter_meter.flush()
    snap = json.loads(state.read_text())
    assert snap["day"] == time.gmtime().tm_yday
    assert snap["calls"] == 1


def test_call_sites_feed_the_meter(monkeypatch, tmp_path):
    """jup_quote and the jup_prices batch path stamp purpose + outcome."""
    import asyncio

    from memehound import sources as S

    _reset(monkeypatch, tmp_path)

    async def fake_get_json(url, **kw):
        return {"outAmount": "1"} if "quote" in url else None

    monkeypatch.setattr(S.HTTP, "get_json", fake_get_json)
    asyncio.run(S.jup_quote("A", "B", 1000))
    # a price batch whose transport gave up -> "failed", not silence
    # (_real_jup_prices: the conftest stub replaces S.jup_prices in tests)
    monkeypatch.setattr(S, "_jup_price_cache", {})
    monkeypatch.setattr(S, "_jup_price_miss_cache", {})
    asyncio.run(_real_jup_prices(
        ["MintThatIsNotCached111111111111111111111111"]))
    # the swap builder: Jupiter reports a failed build in the BODY of an
    # HTTP 200, and this call site counted every one of them as "ok" for as
    # long as it existed. It must reach the meter as an error.
    async def fake_post_json(_url, _payload, **_kw):
        return {"simulationError": {"InstructionError": [0, "Custom"]}}

    monkeypatch.setattr(S.HTTP, "post_json", fake_post_json)
    asyncio.run(S.jup_swap({"quoteResponse": {}}))
    st = jupiter_meter.snapshot()
    assert st["purposes"]["quote"] == {"calls": 1, "ok": 1, "failed": 0,
                                       "error": 0}
    assert st["purposes"]["price"] == {"calls": 1, "ok": 0, "failed": 1,
                                       "error": 0}
    assert st["purposes"]["swap"] == {"calls": 1, "ok": 0, "failed": 0,
                                      "error": 1}


def test_state_file_shape_matches_house_convention(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    jupiter_meter.record("price")
    jupiter_meter.flush()
    snap = json.loads((tmp_path / "jupiter-spent.json").read_text())
    assert snap["day"] == time.gmtime().tm_yday
    assert snap["calls"] == 1
    # "error" = a response arrived carrying a body-level failure. Without
    # it the meter cannot represent Jupiter's 200-with-an-error at all.
    assert set(snap["outcomes"]) == {"ok", "failed", "error"}
    assert "updated" in snap


def test_concurrent_processes_merge_their_unflushed_deltas(tmp_path):
    """Three long-lived callers must add to, never replace, one another."""
    state = tmp_path / "jupiter-spent.json"
    go = tmp_path / "go"
    worker = """
import os
import sys
import time

from memehound import jupiter_meter as meter

meter.STATE_PATH = sys.argv[1]
meter.FLUSH_MIN_INTERVAL_S = 10 ** 9
meter._state = None
meter._dirty = False
meter._last_flush = time.monotonic()
for _ in range(40):
    meter.record(sys.argv[4])
open(sys.argv[2], "w").close()
deadline = time.monotonic() + 10
while not os.path.exists(sys.argv[3]):
    if time.monotonic() >= deadline:
        raise SystemExit("timed out waiting for release")
    time.sleep(0.005)
meter.flush()
"""
    purposes = ("price", "quote", "swap")
    ready = [tmp_path / f"ready-{n}" for n in range(len(purposes))]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.getcwd()
    procs = [subprocess.Popen(
        [sys.executable, "-c", worker, str(state), str(flag), str(go), purpose],
        cwd=os.getcwd(), env=env,
    ) for flag, purpose in zip(ready, purposes)]
    try:
        deadline = time.monotonic() + 10
        while not all(flag.exists() for flag in ready):
            assert time.monotonic() < deadline, "workers did not reach barrier"
            time.sleep(0.005)
        go.touch()
        for proc in procs:
            assert proc.wait(timeout=10) == 0
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    snap = json.loads(state.read_text())
    assert snap["calls"] == 120
    assert snap["outcomes"] == {"failed": 0, "ok": 120, "error": 0}
    assert snap["purposes"]["price"]["calls"] == 40
    assert snap["purposes"]["quote"]["calls"] == 40
    assert snap["purposes"]["swap"]["calls"] == 40


def test_hot_path_never_waits_for_another_process_lock(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    operations = []

    def busy(_fd, operation):
        operations.append(operation)
        if operation & jupiter_meter.fcntl.LOCK_NB:
            raise BlockingIOError

    real_flock = jupiter_meter.fcntl.flock
    monkeypatch.setattr(jupiter_meter.fcntl, "flock", busy)
    jupiter_meter.record("price")

    assert operations[0] & jupiter_meter.fcntl.LOCK_NB
    assert jupiter_meter.snapshot()["calls"] == 1
    assert not (tmp_path / "jupiter-spent.json").exists()

    monkeypatch.setattr(jupiter_meter.fcntl, "flock", real_flock)
    jupiter_meter.flush()
    assert json.loads((tmp_path / "jupiter-spent.json").read_text())["calls"] == 1


def test_stale_day_flush_cannot_erase_the_current_day(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    today = time.gmtime().tm_yday
    persisted = jupiter_meter._blank(today)
    persisted["calls"] = 7
    persisted["outcomes"]["ok"] = 7
    persisted["purposes"]["price"].update(calls=7, ok=7)
    jupiter_meter._write(persisted)

    stale = jupiter_meter._blank(today - 1 if today > 1 else 366)
    stale["calls"] = 1
    stale["outcomes"]["ok"] = 1
    stale["purposes"]["quote"].update(calls=1, ok=1)
    monkeypatch.setattr(jupiter_meter, "_state", stale)
    monkeypatch.setattr(jupiter_meter, "_dirty", True)
    jupiter_meter.flush()

    snap = json.loads((tmp_path / "jupiter-spent.json").read_text())
    assert snap["day"] == today
    assert snap["calls"] == 7


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_forked_child_does_not_flush_the_parents_pending_delta(
        monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    monkeypatch.setattr(jupiter_meter, "FLUSH_MIN_INTERVAL_S", 10 ** 9)
    monkeypatch.setattr(jupiter_meter, "_last_flush", time.monotonic())
    jupiter_meter.record("price")

    pid = os.fork()
    if pid == 0:
        try:
            jupiter_meter.flush()
        finally:
            os._exit(0)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    jupiter_meter.flush()

    snap = json.loads((tmp_path / "jupiter-spent.json").read_text())
    assert snap["calls"] == 1
