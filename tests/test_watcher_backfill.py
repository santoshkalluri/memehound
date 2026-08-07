"""Resumable historical GMGN checkpoint backfill."""
import asyncio
import json
import math

import pytest

from memehound.shadow_outcomes import PRICED, UNKNOWN
from memehound.watcher_backfill import (
    _load_next_index,
    backfill_mark,
    closest_close,
    gmgn_candles,
    mark_id,
    run_backfill,
)


EPOCH_S = 1_750_000_000


def run(awaitable):
    return asyncio.run(awaitable)


def candle(t, close):
    return {
        "time": int(t * 1000),
        "close": str(close),
        "open": str(close),
        "high": str(close),
        "low": str(close),
        "volume": "1",
    }


def base_mark(mint, t0):
    return {
        "mint": mint,
        "kind": "convergence-sensor-only",
        "t0": t0,
        "p0": 1.0,
        "p15": 0.0,
        "p60": 0.0,
        "p240": 0.0,
        "f": {"score": 80, "safety": 90, "liq": 25_000},
    }


def sample_candles(t0):
    return [
        candle(t0, 1.0),
        candle(t0 + 900, 1.5),
        candle(t0 + 3600, 0.5),
        candle(t0 + 14400, 0.25),
    ]


def write_jsonl(path, rows):
    path.write_text(
        "".join(json.dumps(row, allow_nan=True) + "\n" for row in rows),
        encoding="utf-8",
    )


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_closest_close_enforces_distance_and_millisecond_time():
    rows = [
        candle(EPOCH_S - 60, 1.0),
        candle(EPOCH_S + 5, 2.0),
        candle(EPOCH_S + 400, 9.0),
    ]

    assert closest_close(rows, EPOCH_S, 180) == 2.0
    assert closest_close(rows, EPOCH_S + 600, 180) is None


def test_closest_close_accepts_seconds_boundary_and_uses_earlier_tie():
    rows = [
        {"time": EPOCH_S + 180, "close": "3"},
        {"time": EPOCH_S - 180, "close": "2"},
    ]

    assert closest_close(rows, EPOCH_S, 180) == 2.0
    assert closest_close(rows, EPOCH_S, 179.999) is None


def test_closest_close_does_not_reinterpret_seconds_below_ms_threshold():
    rows = [{"time": 1_000_000_000, "close": "4"}]

    assert closest_close(rows, 1_000_000) is None


def test_closest_close_ignores_malformed_nonfinite_and_nonpositive_values():
    rows = [
        None,
        {},
        {"time": "bad", "close": "1"},
        {"time": math.inf, "close": "1"},
        {"time": EPOCH_S, "close": "nan"},
        {"time": EPOCH_S, "close": "inf"},
        {"time": EPOCH_S, "close": "0"},
        {"time": EPOCH_S, "close": "-1"},
        {"time": EPOCH_S + 1, "close": "4"},
    ]

    assert closest_close(rows, EPOCH_S) == 4.0
    assert closest_close(rows, "bad") is None
    assert closest_close(rows, math.nan) is None


def test_backfill_writes_derived_copy_and_preserves_source():
    source = {
        "mint": "M",
        "kind": "convergence-sensor-only",
        "t0": float(EPOCH_S),
        "p0": 1.0,
        "p15": 0.0,
        "p60": 0.0,
        "p240": 0.0,
        "f": {},
    }
    before = json.loads(json.dumps(source))
    candles = [
        candle(EPOCH_S, 1.0),
        candle(EPOCH_S + 900, 1.5),
        candle(EPOCH_S + 3600, 0.5),
        candle(EPOCH_S + 14400, 0.25),
    ]

    got = backfill_mark(source, candles)

    assert source == before
    assert got["p0"] == 1.0
    assert (got["p15"], got["p60"], got["p240"]) == (1.5, 0.5, 0.25)
    assert all(
        got["outcomes"][key]["source"] == "gmgn-kline-1m"
        for key in ("p15", "p60", "p240")
    )
    assert all(
        got["outcomes"][key]["entry_price"] == 1.0
        for key in ("p15", "p60", "p240")
    )
    assert all(
        got["outcomes"][key]["entry_source"] == "gmgn-kline-1m"
        for key in ("p15", "p60", "p240")
    )


def test_backfill_never_creates_dead_and_uses_original_mixed_denominator():
    source = base_mark("M", float(EPOCH_S))
    candles = [candle(EPOCH_S + 900, 1.5)]

    got = backfill_mark(source, candles)

    assert got["outcomes"]["p15"]["status"] == PRICED
    assert got["outcomes"]["p60"]["status"] == UNKNOWN
    assert got["outcomes"]["p60"]["reason"] == "no-nearby-candle"
    for meta in got["outcomes"].values():
        assert meta["status"] != "dead"
        assert meta["entry_price"] == 1.0
        assert meta["entry_source"] == "original-mark-mixed-provider"


def test_backfill_preserves_legacy_positive_checkpoint_metadata():
    source = base_mark("M", float(EPOCH_S))
    source["p15"] = 2.0

    got = backfill_mark(source, sample_candles(float(EPOCH_S)))

    assert got["p15"] == 2.0
    assert got["outcomes"]["p15"] == {
        "status": PRICED,
        "source": "legacy-positive",
        "observed_at": 0.0,
        "entry_price": 1.0,
        "entry_source": "original-mark",
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("p0", "bad"),
        ("p0", 0),
        ("p0", math.nan),
        ("p0", math.inf),
        ("t0", "bad"),
        ("t0", math.nan),
        ("t0", math.inf),
    ],
)
def test_backfill_rejects_invalid_denominator_and_timestamp(field, value):
    source = base_mark("M", float(EPOCH_S))
    source[field] = value

    with pytest.raises(ValueError, match=field):
        backfill_mark(source, [])


def test_gmgn_candles_uses_existing_wrapper_and_filters_rows(monkeypatch):
    calls = []

    async def fake_json(args, timeout):
        calls.append((args, timeout))
        return {"list": [{"time": 1, "close": "1"}, None, "bad"]}

    monkeypatch.setattr("memehound.watcher_backfill.S._gmgn_json", fake_json)

    assert run(gmgn_candles(base_mark("M", EPOCH_S))) == [{"time": 1, "close": "1"}]
    assert calls == [
        ([
            "market", "kline", "--chain", "sol", "--address", "M",
            "--resolution", "1m", "--from", "1749999820", "--to", "1750014580",
        ], 25.0)
    ]


def test_gmgn_candles_propagates_unavailable_and_handles_malformed_rows(monkeypatch):
    results = iter([None, {"list": {}}, "bad"])

    async def fake_json(_args, timeout):
        return next(results)

    monkeypatch.setattr("memehound.watcher_backfill.S._gmgn_json", fake_json)
    mark = base_mark("M", EPOCH_S)

    assert run(gmgn_candles(mark)) is None
    assert run(gmgn_candles(mark)) == []
    assert run(gmgn_candles(mark)) == []


def test_resume_is_idempotent_and_retries_unadvanced_provider_failure(tmp_path):
    source = tmp_path / "source.jsonl"
    output = tmp_path / "derived.jsonl"
    state = tmp_path / "state.json"
    write_jsonl(source, [base_mark(f"M{i}", EPOCH_S + i) for i in range(3)])
    calls = []

    async def provider(mark):
        calls.append(mark["mint"])
        if mark["mint"] == "M2" and calls.count("M2") == 1:
            return None
        return sample_candles(float(mark["t0"]))

    source_before = source.read_bytes()
    assert run(run_backfill(source, output, state, provider=provider)) == 2
    assert source.read_bytes() == source_before
    assert json.loads(state.read_text())["next_index"] == 2
    assert run(run_backfill(source, output, state, provider=provider)) == 1
    assert source.read_bytes() == source_before
    rows = read_jsonl(output)
    assert calls == ["M0", "M1", "M2", "M2"]
    assert len(rows) == len({row["mark_id"] for row in rows}) == 3


def test_provider_none_stops_without_cursor_advance(tmp_path):
    source = tmp_path / "source.jsonl"
    output = tmp_path / "derived.jsonl"
    state = tmp_path / "state.json"
    write_jsonl(source, [base_mark("M", EPOCH_S)])

    async def unavailable(_mark):
        return None

    assert run(run_backfill(source, output, state, provider=unavailable)) == 0
    assert not output.exists()
    assert not state.exists()


def test_duplicate_physical_source_rows_get_distinct_decisions(tmp_path):
    source = tmp_path / "source.jsonl"
    output = tmp_path / "derived.jsonl"
    state = tmp_path / "state.json"
    mark = base_mark("SAME", EPOCH_S)
    write_jsonl(source, [mark, mark])

    async def provider(row):
        return sample_candles(float(row["t0"]))

    assert run(run_backfill(source, output, state, provider=provider)) == 2
    rows = read_jsonl(output)
    assert [row["mark_id"] for row in rows] == [mark_id(mark, 0), mark_id(mark, 1)]


def test_quality_only_advances_cursor_for_every_rejected_row(tmp_path):
    source = tmp_path / "source.jsonl"
    output = tmp_path / "derived.jsonl"
    state = tmp_path / "state.json"
    low_score = base_mark("SCORE", EPOCH_S)
    low_score["f"]["score"] = 74.999
    low_safety = base_mark("SAFETY", EPOCH_S + 1)
    low_safety["f"]["safety"] = 79.999
    low_liq = base_mark("LIQ", EPOCH_S + 2)
    low_liq["f"]["liq"] = 14999.999
    wrong_kind = base_mark("KIND", EPOCH_S + 3)
    wrong_kind["kind"] = "other"
    write_jsonl(source, [low_score, low_safety, low_liq, wrong_kind])

    async def provider(_mark):
        raise AssertionError("rejected rows must not reach provider")

    assert run(run_backfill(
        source, output, state, provider=provider, quality_only=True,
    )) == 0
    assert json.loads(state.read_text())["next_index"] == 4
    assert not output.exists()


def test_malformed_source_state_and_output_lines_do_not_wedge_resume(tmp_path):
    source = tmp_path / "source.jsonl"
    output = tmp_path / "derived.jsonl"
    state = tmp_path / "state.json"
    source.write_text(
        "not-json\n[]\n" + json.dumps(base_mark("GOOD", EPOCH_S)) + "\n",
        encoding="utf-8",
    )
    output.write_text("bad-output\n[]\n", encoding="utf-8")
    state.write_text("bad-state", encoding="utf-8")

    async def provider(mark):
        return sample_candles(float(mark["t0"]))

    assert run(run_backfill(source, output, state, provider=provider)) == 1
    assert json.loads(state.read_text())["next_index"] == 3
    assert json.loads(output.read_text(encoding="utf-8").splitlines()[-1])["mint"] == "GOOD"


@pytest.mark.parametrize("value", [True, 1.5, "1", -1])
def test_load_next_index_rejects_non_integer_or_negative_values(tmp_path, value):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"next_index": value}), encoding="utf-8")

    assert _load_next_index(state) == 0


def test_load_next_index_accepts_nonnegative_integer(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"next_index": 3}), encoding="utf-8")

    assert _load_next_index(state) == 3


@pytest.mark.parametrize(
    "pair", [("source", "output"), ("source", "state"), ("output", "state")],
)
@pytest.mark.parametrize("alias_kind", ["equal", "normalized", "symlink", "hardlink"])
def test_rejects_path_aliases_before_io_and_preserves_source(
    tmp_path, pair, alias_kind,
):
    paths = {
        "source": tmp_path / "source.jsonl",
        "output": tmp_path / "derived.jsonl",
        "state": tmp_path / "state.json",
    }
    write_jsonl(paths["source"], [base_mark("M", EPOCH_S)])
    first, second = pair
    if not paths[first].exists():
        paths[first].write_text("sentinel\n", encoding="utf-8")

    if alias_kind == "equal":
        paths[second] = paths[first]
    elif alias_kind == "normalized":
        nested = tmp_path / "nested"
        nested.mkdir()
        paths[second] = nested / ".." / paths[first].name
    elif alias_kind == "symlink":
        paths[second].symlink_to(paths[first])
    else:
        paths[second].hardlink_to(paths[first])

    source_before = paths["source"].read_bytes()

    async def provider(_mark):
        raise AssertionError("aliased paths must fail before provider access")

    with pytest.raises(ValueError, match="must be distinct"):
        run(run_backfill(
            paths["source"], paths["output"], paths["state"], provider=provider,
        ))
    assert paths["source"].read_bytes() == source_before


def test_invalid_nonfinite_p0_and_t0_advance_without_provider(tmp_path):
    source = tmp_path / "source.jsonl"
    output = tmp_path / "derived.jsonl"
    state = tmp_path / "state.json"
    rows = []
    for index, (p0, t0) in enumerate([
        ("bad", EPOCH_S), (math.inf, EPOCH_S + 1), (0, EPOCH_S + 2),
        (1, "bad"), (1, math.nan), (1, math.inf),
    ]):
        row = base_mark(f"M{index}", t0)
        row["p0"] = p0
        rows.append(row)
    write_jsonl(source, rows)

    async def provider(_mark):
        raise AssertionError("invalid marks must not reach provider")

    assert run(run_backfill(source, output, state, provider=provider)) == 0
    assert json.loads(state.read_text())["next_index"] == len(rows)
    assert not output.exists()


def test_existing_id_is_skipped_and_limit_counts_only_appends(tmp_path):
    source = tmp_path / "source.jsonl"
    output = tmp_path / "derived.jsonl"
    state = tmp_path / "state.json"
    marks = [base_mark(f"M{i}", EPOCH_S + i) for i in range(3)]
    write_jsonl(source, marks)
    existing = dict(marks[0], mark_id=mark_id(marks[0], 0))
    output.write_text(json.dumps(existing) + "\n", encoding="utf-8")

    async def provider(mark):
        return sample_candles(float(mark["t0"]))

    assert run(run_backfill(
        source, output, state, provider=provider, limit=1,
    )) == 1
    assert json.loads(state.read_text())["next_index"] == 2
    assert len(read_jsonl(output)) == 2


def test_unterminated_malformed_output_tail_does_not_absorb_append(tmp_path):
    source = tmp_path / "source.jsonl"
    output = tmp_path / "derived.jsonl"
    state = tmp_path / "state.json"
    mark = base_mark("M", EPOCH_S)
    write_jsonl(source, [mark])
    output.write_text("malformed-tail", encoding="utf-8")

    async def provider(row):
        return sample_candles(float(row["t0"]))

    assert run(run_backfill(source, output, state, provider=provider)) == 1
    lines = output.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "malformed-tail"
    assert json.loads(lines[1])["mark_id"] == mark_id(mark, 0)
