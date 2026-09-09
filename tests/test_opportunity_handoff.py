"""The local handoff must outlive the collector's display snapshot."""
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from memehound.category2 import Category2Runtime
from memehound.models import Token

T = 1_800_000_000
MINT = 'Vote111111111111111111111111111111111111111'


def collector():
    directory = Path('/home/user/private_feeds/scripts')
    if not directory.exists():
        import pytest
        pytest.skip('local deployed collector unavailable')
    sys.path.insert(0, str(directory))
    sys.path.append('/home/user/private_feeds/venv/lib/python3.12/site-packages')
    spec = importlib.util.spec_from_file_location('handoff_collector', directory/'fomo_memehound_feed.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('count', [1, 200])
def test_real_collector_preserves_bars_across_consumer_pause_and_restart(cfg, count):
    feed = collector()
    cfg._d['category2'].update(enabled=True, fomo_evidence=True, opportunity_monitor=True)
    alphabet = '123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz'
    mints = [MINT] + ['1'*30+alphabet[i//58]+alphabet[i%58] for i in range(1000, 999+count)]
    tokens = {mint: Token(mint, first_seen=T-10, sources={'profile'}) for mint in mints}
    scanner = SimpleNamespace(tokens=tokens, price_hist={})
    monitor = Category2Runtime(cfg, scanner, positions_fn=lambda: {}).monitor
    monitor.cycle(now=T)
    directory = Path(cfg.data_dir)
    store = feed.FomoPriceStore(directory/'fomo-latest.json', directory/'candles.jsonl',
        socket_count=2, watchlist=directory/'opportunity-watchlist.json', second_bars=True)
    shards = [store.desired_mints(directory/'no-positions', directory/'no-candidates',
        socket_id=i, limit=100, now=T) for i in (0, 1)]
    assert set(shards[0]) | set(shards[1]) == set(mints)
    assert all(len(shard) <= 100 for shard in shards)
    expected = {}
    for second in range(26):
        for mint in mints:
            for i, price in enumerate((1.0, 1.5, .8, 1.1)):
                at = T + second + .1*(i+1)
                assert store.observe(dict(mint=mint, price_usd=price,
                    event_timestamp=at, block_number=second*4+i), received_at=at)
        for i in (0, 1):
            store.publish(set(shards[i]), socket_id=i, status='connected', now=T+second+1)
        payload = json.loads((directory/'fomo-latest.json').read_text())
        expected.update({(b['mint'], b['second']): b for b in payload['second_bars']})
        if second in (0, 25):
            monitor.cycle(now=T+second+1)
    path = directory/'opportunity-observations.jsonl'
    rows = [json.loads(s) for s in path.read_text().splitlines()]
    assert len(rows) == 26*count
    for row in rows:
        for key, value in expected[(row['mint'], row['second'])].items():
            assert row[key] == value
    assert monitor.history.health(now=T+26)['invalid'] == 0
    before = path.read_bytes()
    monitor.close(now=T+26)
    restarted = Category2Runtime(cfg, scanner, positions_fn=lambda: {}).monitor
    restarted.cycle(now=T+27)
    assert path.read_bytes() == before
    assert all(tok.price_usd == 0 for tok in tokens.values())
    store.close()


def test_handoff_rotation_and_bounded_reads_keep_unread_order(tmp_path, monkeypatch):
    from memehound import opportunity_handoff as mod
    writer = mod.BarWriter(tmp_path, max_bytes=2000)
    reader = mod.BarReader(tmp_path)
    monkeypatch.setattr(mod, 'READ_BYTES', 100)
    seen = []
    for second in range(100, 160):
        row = dict(mint=MINT, second=second, close=1)
        assert writer.append([row]) == {(second, MINT)}
        seen.extend(reader.read(160))
    assert [r['second'] for r in seen] == list(range(100, 160))
    assert sum(p.stat().st_size for p in tmp_path.glob('fomo-second-bars.jsonl*')) <= 2000
    assert reader.overruns == 0
    assert reader.read(160) == []


def test_writer_failure_is_visible_and_completed_bar_retries(tmp_path):
    feed = collector()
    store = feed.FomoPriceStore(tmp_path/'latest.json', tmp_path/'candles.jsonl', second_bars=True)
    store.observe(dict(mint=MINT, price_usd=1, block_number=1), received_at=T+.1)
    store._bar_writer.path.mkdir()
    store.publish({MINT}, status='connected', now=T+1)
    assert store.stats['handoff_write_errors'] == 1
    assert not store._second_recorded
    store._bar_writer.path.rmdir()
    store.publish({MINT}, status='connected', now=T+2)
    assert store._second_recorded == {(T, MINT)}
    assert store.stats['handoff_lost'] == 0
    store.close()


def test_reader_never_falls_back_to_snapshot_after_handoff_disappears(tmp_path):
    from memehound.opportunity_handoff import BarReader, BarWriter
    writer = BarWriter(tmp_path)
    writer.append([dict(mint=MINT, second=T)])
    reader = BarReader(tmp_path)
    assert len(reader.read(T+1)) == 1
    writer.path.unlink()
    assert reader.read(T+2) == []
    assert reader.errors == 1


def test_runtime_does_not_advance_bar_cursor_past_handoff_backlog(cfg, monkeypatch):
    from memehound import opportunity_handoff as mod
    cfg._d['category2'].update(enabled=True, fomo_evidence=True, opportunity_monitor=True)
    tok = Token(MINT, first_seen=T-10, sources={'profile'})
    monitor = Category2Runtime(cfg, SimpleNamespace(tokens={MINT:tok}, price_hist={}),
        positions_fn=lambda: {}).monitor
    feed = collector()
    directory = Path(cfg.data_dir)
    store = feed.FomoPriceStore(directory/'fomo-latest.json', directory/'candles.jsonl', second_bars=True)
    for second in range(26):
        store.observe(dict(mint=MINT, price_usd=1+second/100, block_number=second),
                      received_at=T+second+.1)
        store.publish({MINT}, status='connected', now=T+second+1)
    monkeypatch.setattr(mod, 'READ_BYTES', 1)  # exactly one complete row per cycle
    for i in range(26):
        monitor.cycle(now=T+26+i*.01)
        assert monitor.history._cursor[MINT]['second'] == T+i
    rows = [json.loads(s) for s in (directory/'opportunity-observations.jsonl').read_text().splitlines()]
    assert [row['second'] for row in rows] == list(range(T, T+26))
    store.close()


def test_rotation_between_segment_opens_cannot_deliver_newer_bars_first(tmp_path, monkeypatch):
    from memehound import opportunity_handoff as mod
    rows = [dict(mint=MINT, second=T+i) for i in range(4)]
    size = len((json.dumps(rows[0], separators=(',', ':'))+'\n').encode())
    writer = mod.BarWriter(tmp_path, max_bytes=size*6)
    reader = mod.BarReader(tmp_path)
    writer.append(rows[:3])
    with monkeypatch.context() as patch:
        patch.setattr(mod, 'READ_BYTES', 1)
        assert reader.read(T+4) == rows[:1]
    original = Path.open
    fired = False

    def opening(path, *args, **kwargs):
        nonlocal fired
        if path == writer.path and args == ('rb',) and not fired:
            fired = True
            writer.append(rows[3:])
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', opening)
    assert reader.read(T+4) == rows[1:]
    assert reader.read(T+4) == []
