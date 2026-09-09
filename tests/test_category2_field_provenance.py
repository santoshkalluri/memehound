from types import SimpleNamespace

from memehound.models import Token


def test_same_provider_refreshes_preserve_real_conflict_in_sink(tmp_path):
    import json
    from memehound.discovery_contract import ConflictLedger, ConflictRing
    from memehound.field_provenance import write_fields
    from memehound.scanner import ConflictSink

    path = tmp_path / 'conflicts.jsonl'
    sink = ConflictSink(ConflictRing(), ConflictLedger(path))
    tok = Token('M')
    for source, price, at in [('dex-pairs', 1.0, 1000),
                               ('gecko-pairs', 2.0, 1001)]:
        write_fields(tok, {'price_usd': price}, source=source,
                     received_at=at, now=at, conflicts=sink)
    original = sink.ring.conflicts('M')
    assert len(original) == 1
    for i in range(20):
        at = 1002 + i
        write_fields(tok, {'price_usd': 100.0 if i % 2 else 2.0},
                     source='gecko-pairs', received_at=at, now=at, conflicts=sink)
    assert tok.price_usd == 100.0
    assert sink.ring.conflicts('M') == original
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]['incumbent']['provider'] == 'dexscreener'
    assert rows[0]['challenger']['provider'] == 'geckoterminal'


def test_real_write_retains_field_lineage_and_rejects_stale_replacement():
    from memehound.field_provenance import write_fields, snapshot_fields
    tok = Token('M')
    assert write_fields(tok, {'price_usd': 10}, source='dex-pairs',
                        received_at=1000, now=1000) == {'price_usd'}
    assert not write_fields(tok, {'price_usd': 99}, source='gecko-pairs',
                            received_at=1010, provider_at=500, now=1010)
    row = snapshot_fields(tok, ['price_usd', 'fdv'], now=1010)
    assert tok.price_usd == 10
    assert row['price_usd'] == dict(value=10, provider='dexscreener',
        provider_ts=None, receipt_ts=1000, state='fresh',
        authority='canonical-pair', generation=1)
    assert row['fdv']['state'] == 'unknown'
    assert row['fdv']['receipt_ts'] is None
    assert row['fdv']['value'] is None


def test_incumbent_ages_and_explicit_fail_closed_unknown_is_recorded():
    from memehound.field_provenance import write_fields, snapshot_fields
    tok = Token('M')
    write_fields(tok, {'roundtrip_pct': 98}, source='jupiter',
                 received_at=1000, now=1000)
    assert snapshot_fields(tok, ['roundtrip_pct'], now=1400)['roundtrip_pct']['state'] == 'stale'
    write_fields(tok, {'roundtrip_pct': None}, source='jupiter',
                 received_at=1400, now=1400, clear_unknown=True)
    assert tok.roundtrip_pct is None
    assert snapshot_fields(tok, ['roundtrip_pct'], now=1400)['roundtrip_pct']['state'] == 'unknown'


def test_values_are_detached_and_untracked_mutations_do_not_inherit_stamps():
    from memehound.field_provenance import write_fields, snapshot_fields
    tok = Token('M')
    values = ['risk']
    write_fields(tok, {'rug_risks': values}, source='rugcheck', received_at=1000, now=1000)
    values.append('outside')
    assert tok.rug_risks == ['risk']
    tok.rug_risks.append('untracked')
    row = snapshot_fields(tok, ['rug_risks'], now=1001)['rug_risks']
    assert row['state'] == 'unknown'
    assert row['receipt_ts'] is None


def test_contextual_zero_and_one_batch_generation():
    from memehound.field_provenance import write_fields
    tok = Token('M', price_usd=5, liquidity_usd=10, market_cap_usd=100)
    landed = write_fields(tok, {'price_usd': 0, 'liquidity_usd': 0,
        'market_cap_usd': 0}, source='dex', received_at=1000, now=1000,
        allow_zero={'price_usd', 'liquidity_usd'})
    assert landed == {'price_usd', 'liquidity_usd'}
    assert tok.market_cap_usd == 100
    assert {p.generation for p in tok._field_provenance.values()} == {1}


def test_forged_namespace_cannot_grow_provenance_without_bound():
    from memehound.field_provenance import MAX_FIELDS, write_fields
    tok = Token('M')
    write_fields(tok, {f'fomo_x{i}': i + 1 for i in range(MAX_FIELDS + 10)},
                 source='fomo:ws', received_at=1000, now=1000)
    assert len(tok._field_provenance) <= MAX_FIELDS


def test_social_computation_stamps_zero_and_clears_previous_context():
    from memehound.confluence import annotate
    from memehound.field_provenance import snapshot_fields
    tok = Token('M', whale_buy=1, meta_heat=1)
    annotate({tok.mint: tok}, [], {}, now=1000)
    row = snapshot_fields(tok, ['confluence', 'confl'], now=1000)
    assert row['confluence']['value'] == 2
    assert row['confl']['receipt_ts'] == 1000
    tok.whale_buy = tok.meta_heat = 0
    annotate({tok.mint: tok}, [], {}, now=1001)
    assert tok.confl == ''
    assert snapshot_fields(tok, ['confluence'], now=1001)['confluence']['value'] == 0


def test_radar_round_trip_preserves_old_lineage_without_restamping(tmp_path):
    from memehound.app import dump_radar, load_radar
    from memehound.field_provenance import write_fields, snapshot_fields
    tok = Token('M')
    write_fields(tok, {'price_usd': 10, 'pair_address': 'PAIR'},
                 source='dex', received_at=1000, now=1000)
    path = str(tmp_path / 'radar.json')
    dump_radar(path, [tok], 1, 0.1)
    loaded, _ = load_radar(path)
    row = snapshot_fields(loaded[0], ['price_usd'], now=1500)['price_usd']
    assert row['value'] == 10
    assert row['receipt_ts'] == 1000
    assert row['state'] == 'stale'
    assert row['generation'] == 1
