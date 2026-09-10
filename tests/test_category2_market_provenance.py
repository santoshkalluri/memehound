"""Production market writes obey 2B without replacing Category 1 authority."""
import copy
import asyncio
from collections import deque
from types import SimpleNamespace

import pytest

from memehound.audit import NullAudit
from memehound.discovery_contract import MarketObservation
from memehound.models import Token
from memehound.scanner import PairObservation, Scanner, apply_market_observation

T = 1_800_000_000.0


def observe(tok, fields, *, source='dex-pairs', received_at=T,
            provider_at=None, now=T, conflicts=None):
    return apply_market_observation(tok, MarketObservation.build(
        source=source, received_at=received_at, provider_at=provider_at,
        fields=fields), now=now, conflicts=conflicts)


def seeded():
    tok = Token('MINT')
    observe(tok, dict(pair_address='POOL', dex='raydium', price_usd=10,
                      liquidity_usd=1000, vol_m5=200, symbol='OLD'))
    return tok


def test_market_write_carries_actual_per_field_receipts():
    tok = Token('MINT')
    observe(tok, dict(price_usd=10, market_cap_usd=100),
            received_at=T-2, provider_at=T-3)
    fields = getattr(tok, '_field_provenance', {})
    assert {'price_usd', 'market_cap_usd'} <= fields.keys()
    price = fields['price_usd']
    assert price.value == tok.price_usd == 10
    assert price.provider == 'dexscreener'
    assert price.receipt_ts == T-2
    assert price.provider_ts == T-3
    assert price.generation == fields['market_cap_usd'].generation > 0


def test_old_provider_price_cannot_replace_fresh_market_or_refresh_it():
    tok = seeded()
    result = observe(tok, dict(pair_address='POOL', price_usd=99),
                     received_at=T+1, provider_at=T-1000, now=T+1)
    assert tok.price_usd == 10
    assert result.observed_at is None
    assert tok._pair_market_seen_at == T


def test_accepted_metadata_cannot_launder_a_rejected_price_anchor():
    tok = seeded()
    result = observe(tok, dict(pair_address='POOL', price_usd=99, name='NAME'),
                     received_at=T+1, provider_at=T-1000, now=T+1)
    assert tok.price_usd == 10
    assert tok.name == 'NAME'
    assert result.supporting_applied
    assert result.observed_at is None
    assert tok._pair_market_seen_at == T


def test_provenance_rejection_keeps_pair_switch_atomic():
    tok = seeded()
    before = copy.deepcopy(vars(tok))
    result = observe(tok, dict(pair_address='OTHER', dex='pumpswap',
        price_usd=20, liquidity_usd=1000, symbol='NEW'),
        provider_at=T-1000, received_at=T+1, now=T+1)
    assert tok.pair_address == 'POOL'
    assert tok.dex == 'raydium'
    assert tok.price_usd == 10
    assert tok.symbol == 'OLD'
    assert result.observed_at is None
    assert vars(tok) == before


def test_pair_downgrade_does_not_change_provenance():
    tok = seeded()
    before = copy.deepcopy(vars(tok))
    result = observe(tok, dict(pair_address='DUST', price_usd=10,
                              liquidity_usd=1), now=T+1, received_at=T+1)
    assert result.rejected_reason == 'rejected-pair-downgrade'
    assert vars(tok) == before


@pytest.mark.parametrize('dex, expected', [('raydium', 0), ('pumpfun', 1000)])
def test_contextual_same_pair_zero_keeps_existing_rug_and_curve_rules(dex, expected):
    tok = Token('MINT')
    observe(tok, dict(pair_address='POOL', dex=dex, price_usd=10,
                     liquidity_usd=1000, vol_m5=200, market_cap_usd=100))
    observe(tok, dict(pair_address='POOL', dex=dex, price_usd=0,
                     liquidity_usd=0, vol_m5=0, market_cap_usd=0, chg_m30=0),
            received_at=T+1, now=T+1)
    assert tok.liquidity_usd == expected
    assert tok.price_usd == tok.vol_m5 == tok.chg_m30 == 0
    assert tok.market_cap_usd == 100
    assert tok._field_provenance['price_usd'].value == 0


def test_existing_provider_authority_and_fill_only_rules_remain():
    tok = seeded()
    observe(tok, dict(pair_address='POOL', price_usd=11), source='gecko-trend')
    assert tok.price_usd == 11
    observe(tok, dict(pair_address='POOL', price_usd=12), source='gmgn-hot-1h')
    assert tok.price_usd == 12
    observe(tok, dict(pair_address='OTHER', price_usd=13), source='gmgn-hot-1h')
    assert tok.price_usd == 12
    observe(tok, dict(price_usd=99, symbol='EVIL', name='FILLED'), source='fomo:trending')
    assert tok.price_usd == 12 and tok.symbol == 'OLD' and tok.name == 'FILLED'
    assert tok._field_provenance['price_usd'].provider == 'gmgn'


def test_conflicts_use_actual_individual_field_provenance():
    tok = seeded()
    noted = []
    sink = SimpleNamespace(note=lambda mint, conflict: noted.append(conflict))
    observe(tok, {'pair_address': 'POOL', 'price_usd': 20},
            source='gecko-trend', received_at=T+1, now=T+1, conflicts=sink)
    prices = [c for c in noted if c.field == 'price_usd']
    assert len(prices) == 1
    assert prices[0].incumbent.provider == 'dexscreener'
    assert prices[0].incumbent.receipt_ts == T
    assert prices[0].challenger.provider == 'geckoterminal'


def test_pair_switch_cannot_partially_commit_at_provenance_capacity():
    from memehound.field_provenance import MAX_FIELDS
    tok = seeded()
    book = tok._field_provenance
    while len(book) < MAX_FIELDS-1:
        book[f'legacy_{len(book)}'] = book['price_usd']
    before = copy.deepcopy(vars(tok))
    result = observe(tok, dict(pair_address='OTHER', dex='pumpswap',
        price_usd=20, liquidity_usd=1000, fdv=100, market_cap_usd=100),
        received_at=T+1, now=T+1)
    assert not result.market_applied
    assert vars(tok) == before


def test_refused_conflict_does_not_relabel_a_retained_price():
    tok = seeded()
    observe(tok, {'pair_address': 'POOL', 'liquidity_usd': 2000},
            source='gecko-trend', received_at=T+1, now=T+1)
    assert tok.market_src == 'gecko-trend'
    noted = []
    sink = SimpleNamespace(note=lambda mint, conflict: noted.append(conflict))
    observe(tok, {'price_usd': 20}, source='fomo:trending',
            received_at=T+2, now=T+2, conflicts=sink)
    assert len(noted) == 1
    assert noted[0].incumbent.provider == 'dexscreener'
    assert noted[0].incumbent.receipt_ts == T
    assert noted[0].challenger.provider == 'fomo'


def test_boost_max_and_signal_union_keep_received_time(monkeypatch):
    from memehound.field_provenance import write_fields
    tok = Token('MINT', boosts=5)
    write_fields(tok, {'gmgn_signal_types': {'old'}}, source='gmgn-flow',
                 received_at=T-10, now=T-10)
    scanner = Scanner.__new__(Scanner)
    scanner.tokens = {tok.mint: tok}
    scanner.price_hist = {}
    scanner.conflict_sink = None
    scanner.audit = NullAudit()
    monkeypatch.setattr('memehound.scanner.time.time', lambda: T+100)
    # An already-collected row must retain its receipt when evaluation is delayed.
    boost = SimpleNamespace(mint=tok.mint, sources=frozenset({'boost'}),
                            fields={'boosts': 7}, lane='boost', received_at=T)
    signal = SimpleNamespace(mint=tok.mint, sources=frozenset({'gmgn-flow'}),
        fields={'gmgn_signal_types': {'new'}}, lane='gmgn', received_at=T)
    # The production path intentionally requires the exact transport type.
    for item in (boost, signal):
        row = PairObservation(item.mint, item.sources, item.fields, item.lane)
        object.__setattr__(row, 'received_at', item.received_at)
        scanner._evaluate_discovery((row,))
    assert tok.boosts == 7
    assert tok.gmgn_signal_types == {'old', 'new'}
    assert tok._field_provenance['boosts'].receipt_ts == T
    assert tok._field_provenance['gmgn_signal_types'].receipt_ts == T-10


def test_scanner_union_marks_legacy_contribution_partial(monkeypatch):
    from memehound.field_provenance import snapshot_fields
    tok = Token('MINT')
    tok.gmgn_signal_types = {'old'}
    scanner = Scanner.__new__(Scanner)
    scanner.tokens = {tok.mint: tok}
    scanner.price_hist = {}
    scanner.conflict_sink = None
    scanner.audit = NullAudit()
    monkeypatch.setattr('memehound.scanner.time.time', lambda: T)
    scanner._evaluate_discovery((PairObservation(tok.mint, frozenset({'gmgn-flow'}),
        {'gmgn_signal_types': {'new'}}, 'gmgn', received_at=T),))
    assert tok.gmgn_signal_types == {'old', 'new'}
    # cold review 2026-09-10 (F6): stamped with the incoming receipt and
    # marked partial (the legacy member has no receipt of its own)
    field = snapshot_fields(tok, ['gmgn_signal_types'], now=T)['gmgn_signal_types']
    assert field['receipt_ts'] == T and field['state'] != 'unknown'
    assert field['lineage'] == 'partial'


@pytest.mark.parametrize('stamp', [None, float('nan'), 'bad', True])
def test_scanner_union_refuses_invalid_field_receipt(monkeypatch, stamp):
    tok = Token('MINT')
    tok.gmgn_signal_types = {'old'}
    scanner = Scanner.__new__(Scanner)
    scanner.tokens = {tok.mint: tok}
    scanner.price_hist = {}
    scanner.conflict_sink = None
    scanner.audit = NullAudit()
    monkeypatch.setattr('memehound.scanner.time.time', lambda: T)
    scanner._evaluate_discovery((PairObservation(tok.mint, frozenset({'gmgn-flow'}),
        {'gmgn_signal_types': {'new'}}, 'gmgn', received_at=T,
        field_received_at={'gmgn_signal_types': stamp}),))
    assert tok.gmgn_signal_types == {'old'}


def test_computed_history_and_graduation_are_stamped_at_computation(monkeypatch):
    from memehound.scanner import merge_pair_fields, note_price_sample
    monkeypatch.setattr('memehound.scanner.time.time', lambda: T)
    tok = Token('MINT', price_usd=2, dex='pumpfun', pair_address='CURVE')
    history = {tok.mint: deque([(T-1800, 1)], maxlen=120)}
    note_price_sample(history, tok, T)
    assert tok.chg_m30 == 100
    assert tok._field_provenance['chg_m30'].provider == 'local'
    assert tok._field_provenance['chg_m30'].receipt_ts == T
    merge_pair_fields(tok, dict(pair_address='POOL', dex='pumpswap',
        liquidity_usd=1000, pair_created_ms=(T-10)*1000), protect_downgrade=False)
    assert tok.graduated_at == T-10
    assert tok._field_provenance['graduated_at'].receipt_ts == T


def test_actual_scan_records_local_derived_fields(cfg, monkeypatch):
    from tests.test_scanner_discovery_claims import scanner_with_offline_sources
    monkeypatch.setattr('memehound.scanner.time.time', lambda: T)

    async def pairs(mints):
        return {mint: dict(pair_address='POOL', dex='raydium', price_usd=1,
            liquidity_usd=50000, vol_m5=5000, vol_h1=20000,
            pair_created_ms=(T-300)*1000) for mint in mints}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    tok = Token('MINT', price_usd=1, liquidity_usd=50000, vol_m5=5000,
        vol_h1=20000, pair_address='POOL', dex='raydium', seen_at=T,
        pair_created_ms=(T-300)*1000)
    scanner.tokens[tok.mint] = tok
    scanner.history[tok.mint] = deque([0, 0, 0], maxlen=30)
    scanner._radar_ok = lambda *args: True
    scanner._reexamine_candidates = lambda *args: []

    def ranked(token, cfg):
        token.score, token.momentum = 20, 10

    monkeypatch.setattr('memehound.scanner.safety.score', ranked)
    monkeypatch.setattr('memehound.scanner.safety.combine', lambda token: None)
    assert asyncio.run(scanner.scan()) == [tok]
    assert tok.trend == 20 and tok.momentum == 15
    for field in ('shakeout', 'meta_heat', 'trend', 'momentum', 'spark'):
        prov = tok._field_provenance[field]
        assert prov.value == getattr(tok, field)
        assert prov.provider == 'local' and prov.receipt_ts == T


@pytest.mark.parametrize('through_poll', [False, True])
def test_old_rank_lane_cannot_age_fresh_price_lane(monkeypatch, through_poll):
    tok = seeded()
    scanner = Scanner.__new__(Scanner)
    scanner.tokens = {tok.mint: tok}
    scanner.price_hist = {}
    scanner.conflict_sink = None
    scanner.audit = NullAudit()
    monkeypatch.setattr('memehound.scanner.time.time', lambda: T+1)
    rows = (
        PairObservation(tok.mint, frozenset({'gmgn-market'}),
                        {'gmgn_rank': 1}, 'gmgn', received_at=T-1000),
        PairObservation(tok.mint, frozenset({'gmgn-flow'}),
                        {'pair_address': 'POOL', 'price_usd': 20},
                        'gmgn', received_at=T+1),
    )
    if through_poll:
        from memehound.discovery_contract import SourceOutcome, SourceResult
        scanner.cfg = SimpleNamespace(gmgn=None)

        async def market(_cfg):
            return SourceResult(SourceOutcome.SUCCESS,
                {tok.mint: {'_sources': {'gmgn-market'}, 'gmgn_rank': 1}},
                T-1001, T-1000)

        async def flow(_cfg):
            return SourceResult(SourceOutcome.SUCCESS,
                {tok.mint: {'_sources': {'gmgn-flow'},
                            'pair_address': 'POOL', 'price_usd': 20}}, T, T+1)

        monkeypatch.setattr('memehound.scanner.S.gmgn_market_result', market)
        monkeypatch.setattr('memehound.scanner.S.gmgn_flow_result', flow)
        rows = asyncio.run(scanner._poll_gmgn_lists(flow=True, market=True))
    merged = scanner._merge_gmgn_observations(rows)
    scanner._evaluate_discovery(merged)
    assert tok.price_usd == 20
    assert tok._field_provenance['price_usd'].receipt_ts == T+1
    assert tok._field_provenance['gmgn_rank'].receipt_ts == T-1000


def test_gmgn_receipts_follow_existing_last_max_min_and_union_winners():
    from memehound.sources import merge_gmgn_parts
    parts = [
        {'MINT': {'_sources': {'gmgn-market'}, 'price_usd': 1,
                  'gmgn_rank': 1, 'vol_m5': 500, 'symbol': 'FIRST',
                  'gmgn_signal_types': {'a'}}},
        {'MINT': {'_sources': {'gmgn-flow'}, 'price_usd': 2,
                  'gmgn_rank': 4, 'vol_m5': 100, 'symbol': 'SECOND',
                  'gmgn_signal_types': {'b'}}},
    ]
    expected = merge_gmgn_parts(parts)
    receipts = {}
    actual = merge_gmgn_parts(parts, part_receipts=[T-1000, T],
                              field_receipts=receipts)
    assert actual == expected
    assert actual['MINT']['gmgn_signal_types'] == {'a', 'b'}
    assert receipts['MINT'] == dict(price_usd=T, gmgn_rank=T-1000,
        vol_m5=T-1000, symbol=T-1000, gmgn_signal_types=T-1000)


def test_delayed_accepted_anchor_does_not_invent_a_new_receipt():
    tok = Token('MINT')
    result = observe(tok, {'price_usd': 10}, received_at=T-10, now=T)
    assert result.observed_at == T-10
    assert tok._pair_market_seen_at == T-10


@pytest.mark.parametrize('stamp', [None, float('nan'), 'bad', True])
def test_invalid_field_receipt_does_not_fall_back_to_fresh_row_clock(stamp):
    tok = seeded()
    observation = MarketObservation.build(source='dex-pairs', received_at=T+1,
                                           fields={'price_usd': 99})
    result = apply_market_observation(tok, observation, now=T+1,
                                      field_received_at={'price_usd': stamp})
    assert tok.price_usd == 10
    assert result.observed_at is None


def test_field_without_override_uses_actual_collection_receipt():
    tok = Token('MINT')
    observation = MarketObservation.build(source='dex-pairs', received_at=T-10,
                                           fields={'price_usd': 10})
    result = apply_market_observation(tok, observation, now=T, field_received_at={})
    assert result.observed_at == T-10
    assert tok._field_provenance['price_usd'].receipt_ts == T-10


def test_replayed_market_receipt_does_not_add_new_price_history(monkeypatch):
    monkeypatch.setattr('memehound.scanner.time.time', lambda: T)
    tok = Token('MINT')
    history = {}
    observation = MarketObservation.build(source='gmgn-market', received_at=T-10,
        fields={'pair_address': 'POOL', 'price_usd': 10})
    for evaluated_at in (T, T+1):
        result = apply_market_observation(tok, observation, now=evaluated_at,
                                           price_hist=history)
        assert result.observed_at == T-10
    assert tok.seen_at == T-10
    assert list(history[tok.mint]) == [(T-10, 10)]
