import asyncio
import gzip
import json
import os
import time
from types import SimpleNamespace

import pytest

from memehound import sources as S
from memehound.app import App
from memehound.models import Position, Token
from memehound.price_candles import PriceCandleStore
from memehound.trader import Trader


MINT = "CANDLE1111111111111111111111111111111111111"
BASE = 1_700_000_040.0  # exact UTC minute boundary
REAL_JUP_PRICES = S.jup_prices  # conftest stubs the module attribute per test


@pytest.fixture(autouse=True)
def _clear_price_observer():
    S.set_price_observer(None)
    yield
    S.set_price_observer(None)


def _read_rows(root):
    rows = []
    for path in sorted((root / "price-candles").glob("candles-*.jsonl")):
        rows.extend(json.loads(line) for line in path.read_text().splitlines())
    return rows


def test_ohlc_uses_observation_time_and_merges_roles(tmp_path):
    store = PriceCandleStore(str(tmp_path), lambda *_: None, now=BASE)

    assert store.observe(MINT, 10.0, BASE + 20,
                         instrument="jupiter-price-v3",
                         roles=("position",), context="developer:mark")
    assert store.observe(MINT, 12.0, BASE + 40,
                         instrument="jupiter-price-v3",
                         roles=("bag",), context="free-a:dust")
    assert store.observe(MINT, 9.0, BASE + 10,
                         instrument="jupiter-price-v3",
                         roles=("radar",), context="candidate")
    assert store.flush(now=BASE + 180) == 1

    row = _read_rows(tmp_path)[0]
    assert (row["open"], row["high"], row["low"], row["close"]) \
        == (9.0, 12.0, 9.0, 12.0)
    assert row["observations"] == 3
    assert row["first_at"] == BASE + 10
    assert row["last_at"] == BASE + 40
    assert row["roles"] == ["bag", "position", "radar"]
    assert row["contexts"] == ["candidate", "developer:mark", "free-a:dust"]


def test_instruments_and_quote_amounts_never_share_a_candle(tmp_path):
    store = PriceCandleStore(str(tmp_path), lambda *_: None, now=BASE)
    store.observe(MINT, 1.0, BASE + 1, instrument="radar-market")
    store.observe(MINT, 0.9, BASE + 2, instrument="jupiter-price-v3")
    store.observe(MINT, 0.8, BASE + 3,
                  instrument="jupiter-route-position", amount_raw=100)
    store.observe(MINT, 0.7, BASE + 4,
                  instrument="jupiter-route-position", amount_raw=50)

    assert store.flush(now=BASE + 180) == 4
    rows = _read_rows(tmp_path)
    assert {(row["instrument"], row.get("amount_raw")) for row in rows} == {
        ("radar-market", None),
        ("jupiter-price-v3", None),
        ("jupiter-route-position", 100),
        ("jupiter-route-position", 50),
    }


def test_invalid_duplicate_and_late_observations_are_not_fresh_candles(
        tmp_path):
    store = PriceCandleStore(str(tmp_path), lambda *_: None, now=BASE)
    assert not store.observe(MINT, 0.0, BASE + 1,
                             instrument="jupiter-price-v3")
    assert not store.observe(MINT, float("nan"), BASE + 1,
                             instrument="jupiter-price-v3")
    assert store.observe(MINT, 1.0, BASE + 1,
                         instrument="jupiter-price-v3")
    assert not store.observe(MINT, 1.0, BASE + 1,
                             instrument="jupiter-price-v3")
    assert store.flush(now=BASE + 180) == 1
    assert not store.observe(MINT, 2.0, BASE + 2,
                             instrument="jupiter-price-v3")
    assert store.stats()["late_dropped"] == 1


def test_checkpoint_restores_open_candle_after_restart(tmp_path):
    first = PriceCandleStore(str(tmp_path), lambda *_: None, now=BASE)
    first.observe(MINT, 1.0, BASE + 1, instrument="radar-market")
    assert first.checkpoint(now=BASE + 10)

    restored = PriceCandleStore(str(tmp_path), lambda *_: None, now=BASE + 20)
    assert restored.stats()["open_candles"] == 1
    restored.observe(MINT, 2.0, BASE + 30, instrument="radar-market")
    assert restored.flush(now=BASE + 180) == 1

    row = _read_rows(tmp_path)[0]
    assert row["open"] == 1.0 and row["close"] == 2.0
    assert row["observations"] == 2


def test_checkpoint_restores_all_duplicate_timestamps(tmp_path):
    first = PriceCandleStore(str(tmp_path), lambda *_: None, now=BASE)
    for offset, price in ((1, 1.0), (2, 2.0), (3, 3.0)):
        assert first.observe(MINT, price, BASE + offset,
                             instrument="radar-market")
    assert first.checkpoint(now=BASE + 10)

    restored = PriceCandleStore(str(tmp_path), lambda *_: None, now=BASE + 20)
    assert not restored.observe(MINT, 20.0, BASE + 2,
                                instrument="radar-market")
    assert restored.flush(now=BASE + 180) == 1

    row = _read_rows(tmp_path)[0]
    assert row["observations"] == 3
    assert (row["open"], row["high"], row["close"]) == (1.0, 3.0, 3.0)


def test_failed_append_keeps_candle_for_retry(tmp_path, monkeypatch):
    logs = []
    store = PriceCandleStore(str(tmp_path), logs.append, now=BASE)
    store.observe(MINT, 1.0, BASE + 1, instrument="radar-market")
    monkeypatch.setattr(store, "_append_rows",
                        lambda _path, _rows, _now: False)

    assert store.flush(now=BASE + 180) == 0
    assert store.stats()["open_candles"] == 1


def test_restored_prior_day_candle_is_compressed_after_flush(tmp_path):
    first = PriceCandleStore(str(tmp_path), lambda *_: None, now=BASE)
    first.observe(MINT, 1.0, BASE + 1, instrument="radar-market")
    assert first.checkpoint(now=BASE + 10)

    day2 = BASE + 86400
    restored = PriceCandleStore(str(tmp_path), lambda *_: None, now=day2)
    assert restored.flush(now=day2 + 180) == 1

    day1 = time.strftime("%Y%m%d", time.gmtime(BASE))
    raw = tmp_path / "price-candles" / f"candles-{day1}.jsonl"
    assert not raw.exists()
    assert raw.with_suffix(raw.suffix + ".gz").exists()


@pytest.mark.parametrize("payload", [
    [],
    {"schema": 1, "candles": {}},
    {"schema": 1, "candles": [{"mint": MINT}]},
])
def test_malformed_valid_checkpoint_is_quarantined_not_raised(
        tmp_path, payload):
    active = tmp_path / "price-candles-active.json"
    active.write_text(json.dumps(payload), encoding="utf-8")
    logs = []

    store = PriceCandleStore(str(tmp_path), logs.append, now=BASE)

    assert store.stats()["errors"] == 1
    assert store.stats()["open_candles"] == 0
    assert not active.exists()
    quarantined = list(
        (tmp_path / "price-candles" / "interrupted").glob("*.json"))
    assert len(quarantined) == 1
    assert any("restore failed" in line for line in logs)


def test_torn_tail_rollover_and_retention_are_fail_safe(tmp_path):
    day0 = BASE - 100 * 86400
    day1 = BASE
    day2 = BASE + 86400
    root = tmp_path / "price-candles"
    root.mkdir()
    old_day = time.strftime("%Y%m%d", time.gmtime(day0))
    stale_gz = root / f"candles-{old_day}.jsonl.gz"
    with gzip.open(stale_gz, "wt", encoding="utf-8") as fh:
        fh.write('{"old":true}\n')
    day1_name = time.strftime("%Y%m%d", time.gmtime(day1))
    raw = root / f"candles-{day1_name}.jsonl"
    raw.write_bytes(b'{"mint":"OLD"}\n{"mint":"TORN"')
    logs = []
    store = PriceCandleStore(str(tmp_path), logs.append, now=day1,
                             retention_days=90)
    store.observe(MINT, 1.0, day2 + 1, instrument="radar-market")
    assert store.flush(now=day2 + 180) == 1

    compressed = raw.with_suffix(raw.suffix + ".gz")
    assert compressed.exists() and not raw.exists()
    with gzip.open(compressed, "rt", encoding="utf-8") as fh:
        assert json.loads(fh.readline())["mint"] == "OLD"
        assert fh.readline() == ""
    assert not stale_gz.exists()
    assert any("pruned" in line for line in logs)


def _plant_truncated_previous_archive(tmp_path, day):
    root = tmp_path / "price-candles"
    root.mkdir(exist_ok=True)
    old_day = time.strftime("%Y%m%d", time.gmtime(day))
    raw = root / f"candles-{old_day}.jsonl"
    raw.write_text('{"mint":"OLD"}\n', encoding="utf-8")
    raw.with_suffix(raw.suffix + ".gz").write_bytes(
        b"\x1f\x8b\x08\x00TRUNCATED")


def test_truncated_archive_cannot_block_store_startup_or_shutdown(tmp_path):
    day1 = BASE
    day2 = day1 + 86400
    logs = []
    _plant_truncated_previous_archive(tmp_path, day1)

    store = PriceCandleStore(str(tmp_path), logs.append, now=day2)
    store.close(now=day2)

    assert store.errors >= 1
    assert any("compress" in line for line in logs)


def test_app_shutdown_saves_trader_when_candle_close_raises():
    order = []
    app = App.__new__(App)
    app.price_candles = SimpleNamespace(
        close=lambda: (_ for _ in ()).throw(EOFError("bad gzip")))
    app.trader = SimpleNamespace(save=lambda: order.append("trader"))
    app.clusters = SimpleNamespace(
        save=lambda **_kwargs: order.append("clusters"))
    app.audit = SimpleNamespace(close=lambda: order.append("audit"))
    app.log = lambda message: order.append(message)

    app._persist_shutdown_state()

    assert order[0].startswith("price candles shutdown failed")
    assert order[1:] == ["trader", "clusters", "audit", "state saved. bye."]


def test_app_shutdown_saves_trader_even_when_failure_logger_raises():
    saved = []
    app = App.__new__(App)
    app.price_candles = SimpleNamespace(
        close=lambda: (_ for _ in ()).throw(EOFError("bad gzip")))
    app.trader = SimpleNamespace(save=lambda: saved.append("trader"))
    app.clusters = SimpleNamespace(save=lambda **_kwargs: None)
    app.audit = SimpleNamespace(close=lambda: None)
    app.log = lambda _message: (_ for _ in ()).throw(RuntimeError("log down"))

    with pytest.raises(RuntimeError, match="log down"):
        app._persist_shutdown_state()

    assert saved == ["trader"]


def test_app_candle_start_and_periodic_flush_fail_open(tmp_path, monkeypatch):
    logs = []
    app = App.__new__(App)
    app.cfg = SimpleNamespace(data_dir=str(tmp_path))
    app.log = logs.append
    app.trader = SimpleNamespace(price_observer="old")
    app.price_candles = None

    def broken_store(*_args, **_kwargs):
        raise EOFError("bad startup archive")

    monkeypatch.setattr(
        "memehound.price_candles.PriceCandleStore", broken_store)
    app._start_price_candles()

    assert app.price_candles is None
    assert app.trader.price_observer is None
    assert any("startup failed" in line for line in logs)

    app.price_candles = SimpleNamespace(
        flush=lambda: (_ for _ in ()).throw(RuntimeError("disk broke")),
        checkpoint=lambda: None,
    )
    app._flush_price_candles()
    assert any("periodic flush failed" in line for line in logs)


def test_fresh_jupiter_response_emits_once_but_cache_hit_emits_nothing(
        monkeypatch):
    calls = []
    observed = []
    S._jup_price_cache.clear()
    S._jup_price_miss_cache.clear()

    async def get(_path, **_kwargs):
        calls.append(_path)
        return {MINT: {"usdPrice": 1.25, "liquidity": 5000,
                       "decimals": 6, "blockId": 123}}

    monkeypatch.setattr(S, "_jup_get", get)
    S.set_price_observer(lambda **row: observed.append(row))

    first = asyncio.run(REAL_JUP_PRICES(
        [MINT], lane="developer", priority="background"))
    second = asyncio.run(REAL_JUP_PRICES(
        [MINT], lane="developer", priority="background"))

    assert first == second == {MINT: 1.25}
    assert len(calls) == 1
    assert len(observed) == 1
    assert observed[0]["instrument"] == "jupiter-price-v3"
    assert observed[0]["liquidity_usd"] == 5000.0


def test_price_observer_exception_cannot_break_jupiter_call(monkeypatch):
    S._jup_price_cache.clear()
    S._jup_price_miss_cache.clear()

    async def get(_path, **_kwargs):
        return {MINT: {"usdPrice": 1.25}}

    def broken(**_row):
        raise RuntimeError("disk broke")

    monkeypatch.setattr(S, "_jup_get", get)
    S.set_price_observer(broken)

    assert asyncio.run(REAL_JUP_PRICES([MINT])) == {MINT: 1.25}


def test_uncached_position_and_background_batches_both_emit(monkeypatch):
    observed = []
    calls = []
    S._jup_price_cache.clear()
    S._jup_price_miss_cache.clear()

    async def get(_path, **_kwargs):
        calls.append(_kwargs.get("priority"))
        return {MINT: {"usdPrice": 2.0}}

    monkeypatch.setattr(S, "_jup_get", get)
    S.set_price_observer(lambda **row: observed.append(row))

    marks = asyncio.run(S.jup_position_marks([MINT], now=BASE))
    prices = asyncio.run(S.jup_fresh_prices(
        [MINT], lane="free-dust-a", priority="background"))

    assert marks[MINT].value == 2.0 and prices[MINT] == 2.0
    assert len(calls) == 2 and len(observed) == 2
    assert observed[0]["context"] == "developer:position_mark"
    assert observed[1]["context"] == "free-dust-a:background"


def test_app_records_explicit_ghost_and_shadow_roles_without_live_position():
    rows = []
    app = App.__new__(App)
    app.price_candles = SimpleNamespace(
        observe=lambda *args, **kwargs: rows.append((args, kwargs)))
    app.trader = SimpleNamespace(positions={}, micro_bags={})
    app.ranked = []
    app._price_observation_roles = {
        MINT: {"ghost": 1, "shadow": 1},
    }

    app._record_price_observation(
        mint=MINT, price=1.0, observed_at=BASE,
        instrument="jupiter-price-v3")

    assert len(rows) == 1
    assert rows[0][1]["roles"] == {"ghost", "shadow"}


def test_broken_observation_sink_cannot_abort_radar_path():
    logs = []
    app = App.__new__(App)
    app.price_candles = SimpleNamespace(
        observe=lambda *_args, **_kwargs:
        (_ for _ in ()).throw(RuntimeError("sink broke")))
    app.trader = SimpleNamespace(positions={}, micro_bags={})
    app.ranked = []
    app.log = logs.append

    app._record_price_observation(
        mint=MINT, price=1.0, observed_at=BASE,
        instrument="radar-market", roles=("radar",))

    assert logs == ["price candles observation failed: sink broke"]


def test_existing_ghost_fill_fetch_is_recorded_without_an_extra_call(
        monkeypatch):
    rows = []
    calls = []
    app = App.__new__(App)
    app.price_candles = SimpleNamespace(
        observe=lambda *args, **kwargs: rows.append((args, kwargs)))
    app.ranked = []
    app._price_observation_roles = {}
    app.trader = SimpleNamespace(
        positions={}, micro_bags={},
        ghost=SimpleNamespace(pending_mints=lambda: {MINT}),
    )

    async def prices(mints, **_kwargs):
        calls.append(list(mints))
        app._record_price_observation(
            mint=MINT, price=1.25, observed_at=BASE,
            instrument="jupiter-price-v3")
        return {MINT: 1.25}

    monkeypatch.setattr(S, "jup_prices", prices)
    got = asyncio.run(app._fetch_existing_fill_prices([MINT]))

    assert got == {MINT: 1.25}
    assert calls == [[MINT]]
    assert rows[0][1]["roles"] == {"ghost"}
    assert app._price_observation_roles == {}


def test_real_jupiter_ghost_fetch_reaches_local_candle_store_once(
        tmp_path, monkeypatch):
    calls = []
    S._jup_price_cache.clear()
    S._jup_price_miss_cache.clear()

    async def get(path, **_kwargs):
        calls.append(path)
        return {MINT: {"usdPrice": 1.25, "liquidity": 5000,
                       "decimals": 6, "blockId": 123}}

    monkeypatch.setattr(S, "_jup_get", get)
    monkeypatch.setattr(S, "jup_prices", REAL_JUP_PRICES)
    app = App.__new__(App)
    app.price_candles = PriceCandleStore(
        str(tmp_path), lambda *_args: None)
    app.ranked = []
    app.log = lambda *_args: None
    app._price_observation_roles = {}
    app.trader = SimpleNamespace(
        positions={}, micro_bags={},
        ghost=SimpleNamespace(pending_mints=lambda: {MINT}),
    )
    S.set_price_observer(app._record_price_observation)

    assert asyncio.run(app._fetch_existing_fill_prices([MINT])) == {
        MINT: 1.25}
    assert len(calls) == 1
    assert app.price_candles.flush(
        now=time.time() + 180, include_open=True) == 1

    rows = _read_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["mint"] == MINT
    assert rows[0]["roles"] == ["ghost"]
    assert rows[0]["instrument"] == "jupiter-price-v3"


def test_existing_shadow_refresh_is_recorded_without_an_extra_call(
        monkeypatch):
    rows = []
    calls = []
    app = App.__new__(App)
    app.price_candles = SimpleNamespace(
        observe=lambda *args, **kwargs: rows.append((args, kwargs)))
    app.ranked = []
    app._price_observation_roles = {}
    app.trader = SimpleNamespace(
        positions={}, micro_bags={},
        shadow=SimpleNamespace(
            pending_mints=lambda: {MINT},
            fill=lambda *_args, **_kwargs: 0),
        save=lambda: None,
    )

    async def prices(mints, **_kwargs):
        calls.append(list(mints))
        app._record_price_observation(
            mint=MINT, price=1.25, observed_at=BASE,
            instrument="jupiter-price-v3")
        return {MINT: 1.25}

    monkeypatch.setattr(S, "jup_fresh_prices", prices)
    asyncio.run(app._refresh_shadow_batch([MINT], "free-dust-a"))

    assert calls == [[MINT]]
    assert rows[0][1]["roles"] == {"shadow"}
    assert app._price_observation_roles == {}


def test_existing_background_ghost_fetch_is_labeled_without_extra_call(
        monkeypatch):
    rows = []
    calls = []
    app = App.__new__(App)
    app.price_candles = SimpleNamespace(
        observe=lambda *args, **kwargs: rows.append((args, kwargs)))
    app.ranked = []
    app._price_observation_roles = {}
    app.trader = SimpleNamespace(
        positions={}, micro_bags={},
        ghost=SimpleNamespace(pending_mints=lambda: {MINT}),
    )

    async def prices(mints, **_kwargs):
        calls.append(list(mints))
        app._record_price_observation(
            mint=MINT, price=1.25, observed_at=BASE,
            instrument="jupiter-price-v3")
        return {MINT: 1.25}

    monkeypatch.setattr(S, "jup_fresh_prices", prices)
    got = asyncio.run(app._fetch_existing_ghost_prices(
        [MINT], fresh=True, lane="free-dust-a"))

    assert got == {MINT: 1.25}
    assert calls == [[MINT]]
    assert rows[0][1]["roles"] == {"ghost"}
    assert app._price_observation_roles == {}


def test_trader_existing_position_and_bag_routes_emit_separate_observations(
        cfg):
    trader = Trader(cfg, cfg.data_dir)
    observed = []
    trader.price_observer = lambda **row: observed.append(row)
    pos = Position(mint=MINT, symbol="C", entry_price=1.0, qty=10.0,
                   sol_in=0.1, usd_in=8.0, opened=BASE, reason="test",
                   decimals=6)
    trader.positions[MINT] = pos

    trader.prime_route_quote(
        pos, 10_000_000, {"outAmount": "100000000"}, 100.0, BASE + 1)
    bag = {"mint": MINT, "qty": 1.0}
    trader._record_route_verdict(bag, "alive", 0.75)
    trader._record_route_verdict(bag, "dead", 0.0)

    assert [row["instrument"] for row in observed] == [
        "jupiter-route-position", "jupiter-route-bag"]
    assert observed[0]["amount_raw"] == 10_000_000
    assert observed[1]["context"] == "descending-size-unknown"


def test_app_radar_hook_uses_pair_observation_not_generic_seen_at(tmp_path):
    rows = []
    app = App.__new__(App)
    app.price_candles = SimpleNamespace(
        observe=lambda *args, **kwargs: rows.append((args, kwargs)))
    app.trader = SimpleNamespace(positions={}, micro_bags={})
    fresh = Token(mint=MINT, price_usd=1.0, seen_at=BASE + 100)
    fresh._pair_market_seen_at = BASE + 90
    stale = Token(mint="STALE", price_usd=2.0, seen_at=BASE + 100)
    stale._pair_market_seen_at = 0.0
    app.ranked = [fresh, stale]

    app._record_radar_candles()

    assert len(rows) == 1
    assert rows[0][0][:3] == (MINT, 1.0, BASE + 90)
    assert rows[0][1]["instrument"] == "radar-market"
