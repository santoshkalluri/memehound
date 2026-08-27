import asyncio
import base64
import gzip
import json
import os
import struct
import time
from memehound.launch import Launch, LaunchLane, curve_sample, parse_curve
from memehound.launch_history import COLUMNS, LaunchHistoryStore


def _launch(mint="MINT", *, t0=1_700_000_000.0):
    return Launch(mint=mint, creator="CREATOR", curve="CURVE", t0=t0,
                  symbol="TEST")


def _sample(t=1_700_000_100.0):
    return [t, 100, 12.0, 3e-8, 75.0, 1_000_000_000.0, 2250.0, 0]


def _pack_curve(*, supply=1_000_000_000 * 10**6, complete=False):
    raw = b"\x00" * 8 + struct.pack(
        "<QQQQQ?",
        1_000_000_000 * 10**6,
        30 * 10**9,
        800_000_000 * 10**6,
        12 * 10**9,
        supply,
        complete,
    )
    return base64.b64encode(raw).decode()


def test_curve_sample_preserves_raw_inputs_and_marked_market_cap():
    launch = _launch(t0=1_700_000_000.0)
    state = parse_curve(_pack_curve())

    sample = curve_sample(launch, state, 75.0, 1_700_000_100.125)

    assert state["supply_tokens"] == 1_000_000_000.0
    assert sample == [
        1_700_000_100.125,
        100,
        12.0,
        3e-8,
        75.0,
        1_000_000_000.0,
        2250.0,
        0,
    ]


def test_curve_sample_never_turns_missing_sol_usd_into_zero_market_cap():
    launch = _launch(t0=1_700_000_000.0)
    state = parse_curve(_pack_curve(complete=True))

    sample = curve_sample(launch, state, None, 1_700_000_100.0)

    assert sample[4] is None
    assert sample[6] is None
    assert sample[7] == 1


def test_store_finalizes_one_self_describing_record(tmp_path):
    store = LaunchHistoryStore(str(tmp_path), lambda *_: None)
    launch = _launch()
    launch.curve_history = [_sample()]

    assert store.finalize(launch, "graduated", now=1_700_000_200.0)

    path = next((tmp_path / "launch-history").glob("launches-*.jsonl"))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["mint"] == "MINT"
    assert rows[0]["outcome"] == "graduated"
    assert rows[0]["curve_history_v1"] == {
        "columns": list(COLUMNS), "samples": [_sample()]}


def test_store_repairs_only_a_torn_final_line_before_append(tmp_path):
    root = tmp_path / "launch-history"
    root.mkdir()
    day = time.strftime("%Y%m%d", time.gmtime(1_700_000_200.0))
    path = root / f"launches-{day}.jsonl"
    path.write_bytes(b'{"mint":"OLD"}\n{"mint":"TORN"')
    store = LaunchHistoryStore(str(tmp_path), lambda *_: None)
    launch = _launch()
    launch.curve_history = [_sample()]

    assert store.finalize(launch, "faded", now=1_700_000_200.0)

    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["mint"] for row in rows] == ["OLD", "MINT"]


def test_checkpoint_is_atomic_and_previous_run_is_preserved(tmp_path):
    first = LaunchHistoryStore(str(tmp_path), lambda *_: None)
    launch = _launch()
    launch.curve_history = [_sample()]
    assert first.checkpoint({launch.mint: launch}, now=1_700_000_100.0)
    active = tmp_path / "launch-history-active.json"
    assert json.loads(active.read_text())["launches"][0]["mint"] == "MINT"
    assert not list(tmp_path.glob(".*.tmp"))

    second = LaunchHistoryStore(str(tmp_path), lambda *_: None,
                                now=1_700_000_200.0)

    assert not active.exists()
    interrupted = list(
        (tmp_path / "launch-history" / "interrupted").glob("*.json"))
    assert len(interrupted) == 1
    assert json.loads(interrupted[0].read_text())["launches"][0]["mint"] \
        == "MINT"
    assert second.checkpoint({}, now=1_700_000_201.0)
    assert json.loads(active.read_text())["launches"] == []


def test_next_day_atomically_compresses_completed_jsonl(tmp_path):
    day1 = 1_700_000_200.0
    day2 = day1 + 86_400
    store = LaunchHistoryStore(str(tmp_path), lambda *_: None, now=day1)
    launch = _launch()
    launch.curve_history = [_sample()]
    assert store.finalize(launch, "graduated", now=day1)
    raw = next((tmp_path / "launch-history").glob("launches-*.jsonl"))

    later = _launch("LATER", t0=day2 - 10)
    later.curve_history = [_sample(day2)]
    assert store.finalize(later, "faded", now=day2)

    assert not raw.exists()
    compressed = raw.with_suffix(raw.suffix + ".gz")
    assert compressed.exists()
    with gzip.open(compressed, "rt", encoding="utf-8") as fh:
        assert json.loads(fh.readline())["mint"] == "MINT"
    assert not list((tmp_path / "launch-history").glob("*.tmp*"))


def test_bad_old_day_does_not_block_new_day_recording(tmp_path):
    day1 = 1_700_000_200.0
    day2 = day1 + 86_400
    root = tmp_path / "launch-history"
    root.mkdir()
    old_day = time.strftime("%Y%m%d", time.gmtime(day1))
    old = root / f"launches-{old_day}.jsonl"
    old.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
    logs = []
    store = LaunchHistoryStore(str(tmp_path), logs.append, now=day1)
    launch = _launch("LATER", t0=day2 - 10)
    launch.curve_history = [_sample(day2)]

    assert store.finalize(launch, "faded", now=day2)

    new_day = time.strftime("%Y%m%d", time.gmtime(day2))
    new_path = root / f"launches-{new_day}.jsonl"
    assert json.loads(new_path.read_text())["mint"] == "LATER"
    assert old.exists()
    assert store.errors == 1
    assert "compress" in logs[0]


def test_truncated_old_archive_does_not_block_new_launch_record(tmp_path):
    day1 = 1_700_000_200.0
    day2 = day1 + 86_400
    root = tmp_path / "launch-history"
    root.mkdir()
    old_day = time.strftime("%Y%m%d", time.gmtime(day1))
    raw = root / f"launches-{old_day}.jsonl"
    raw.write_text('{"mint":"OLD"}\n', encoding="utf-8")
    raw.with_suffix(raw.suffix + ".gz").write_bytes(
        b"\x1f\x8b\x08\x00TRUNCATED")
    logs = []
    store = LaunchHistoryStore(str(tmp_path), logs.append, now=day1)
    launch = _launch("LATER", t0=day2 - 10)
    launch.curve_history = [_sample(day2)]

    assert store.finalize(launch, "faded", now=day2)

    new_day = time.strftime("%Y%m%d", time.gmtime(day2))
    row = json.loads((root / f"launches-{new_day}.jsonl").read_text())
    assert row["mint"] == "LATER"
    assert store.errors == 1
    assert any("compress" in line for line in logs)


def test_sweep_keeps_legacy_ram_shape_and_records_rich_curve_sample(
        cfg, monkeypatch):
    class Rpc:
        async def get_accounts_b64(self, curves):
            assert curves == ["CURVE"]
            return [{"data": [_pack_curve(), "base64"]}]

    class Trader:
        executor = None
        positions = {}

    class FreshMiner:
        def consider(self, _launch):
            pass

        async def tick(self, _launches, _solp):
            pass

    async def sol_price():
        return 75.0

    monkeypatch.setattr("memehound.launch.S.sol_price", sol_price)
    lane = LaunchLane(cfg, rpc=Rpc(), trader=Trader(), log=lambda *_: None)
    lane.freshminer = FreshMiner()
    launch = Launch(mint="MINT", creator="CREATOR", curve="CURVE",
                    t0=time.time() - 10, symbol="TEST")
    lane.launches[launch.mint] = launch

    asyncio.run(lane._sweep())

    assert len(launch.history) == 1
    assert len(launch.history[0]) == 2
    assert len(launch.curve_history) == 1
    assert launch.curve_history[0][2:] == [
        12.0, 3e-8, 75.0, 1_000_000_000.0, 2250.0, 0]


def test_rich_history_stops_after_launch_window_for_long_held_position(
        cfg, monkeypatch):
    class Rpc:
        async def get_accounts_b64(self, _curves):
            return [{"data": [_pack_curve(), "base64"]}]

    class Trader:
        executor = None
        positions = {"MINT": object()}

        async def tick(self, *_args):
            pass

    class FreshMiner:
        def consider(self, _launch):
            pass

        async def tick(self, _launches, _solp):
            pass

    async def sol_price():
        return 75.0

    monkeypatch.setattr("memehound.launch.S.sol_price", sol_price)
    lane = LaunchLane(cfg, rpc=Rpc(), trader=Trader(), log=lambda *_: None)
    lane.freshminer = FreshMiner()
    launch = Launch(mint="MINT", creator="CREATOR", curve="CURVE",
                    t0=time.time() - 3600, symbol="TEST")
    lane.launches[launch.mint] = launch

    asyncio.run(lane._sweep())

    assert len(launch.history) == 1
    assert launch.curve_history == []


def test_empty_sweep_checkpoints_empty_registry(cfg):
    class Trader:
        executor = None
        positions = {}

    lane = LaunchLane(cfg, rpc=None, trader=Trader(), log=lambda *_: None)

    asyncio.run(lane._sweep())

    active = os.path.join(cfg.data_dir, "launch-history-active.json")
    assert json.load(open(active, encoding="utf-8"))["launches"] == []


def test_unexpected_recorder_failure_cannot_break_outcome_finalization(cfg):
    logs = []

    class Trader:
        executor = None
        positions = {}

    lane = LaunchLane(cfg, rpc=None, trader=Trader(), log=logs.append)
    launch = _launch(t0=time.time() - 100)
    launch.complete = True
    launch.peak_sol = 80.0
    launch.sol_raised = 79.0

    def broken(*_args, **_kwargs):
        raise RuntimeError("recorder exploded")

    lane.history_store.finalize = broken

    asyncio.run(lane._finalize(launch))

    assert launch.outcome_recorded
    assert any("launch history finalize failed" in line for line in logs)


def test_finalize_writes_rich_history_exactly_once(cfg):
    class Trader:
        executor = None
        positions = {}

    lane = LaunchLane(cfg, rpc=None, trader=Trader(), log=lambda *_: None)
    launch = _launch(t0=time.time() - 100)
    launch.complete = True
    launch.peak_sol = 80.0
    launch.sol_raised = 79.0
    launch.curve_history = [_sample()]

    asyncio.run(lane._finalize(launch))
    asyncio.run(lane._finalize(launch))

    path = next((tmp for tmp in
                 (os.path.join(cfg.data_dir, "launch-history"),)
                 if os.path.isdir(tmp)))
    files = [os.path.join(path, name) for name in os.listdir(path)
             if name.endswith(".jsonl")]
    rows = [json.loads(line) for file in files
            for line in open(file, encoding="utf-8")]
    assert len(rows) == 1
    assert rows[0]["mint"] == "MINT"
