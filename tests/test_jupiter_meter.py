"""Jupiter call meter: counting only — it must never refuse or lose a day."""
import json
import time

from memehound import jupiter_meter
# captured at collection time, before conftest's autouse _offline_prices
# fixture swaps sources.jup_prices for a stub
from memehound.sources import jup_prices as _real_jup_prices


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
    assert st["purposes"]["price"] == {"calls": 2, "ok": 1, "failed": 1}
    assert st["purposes"]["quote"] == {"calls": 2, "ok": 1, "failed": 1}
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
    st = jupiter_meter.snapshot()
    assert st["purposes"]["quote"] == {"calls": 1, "ok": 1, "failed": 0}
    assert st["purposes"]["price"] == {"calls": 1, "ok": 0, "failed": 1}


def test_state_file_shape_matches_house_convention(monkeypatch, tmp_path):
    _reset(monkeypatch, tmp_path)
    jupiter_meter.record("price")
    jupiter_meter.flush()
    snap = json.loads((tmp_path / "jupiter-spent.json").read_text())
    assert snap["day"] == time.gmtime().tm_yday
    assert snap["calls"] == 1
    assert set(snap["outcomes"]) == {"ok", "failed"}
    assert "updated" in snap
