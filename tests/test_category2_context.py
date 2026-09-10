import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from memehound.app import App
from memehound.category2 import Category2Runtime
from memehound.models import Token


def rig(cfg):
    cfg._d['category2'].update(enabled=True, evidence_shadow=True)
    tok = Token(mint='MINT', whale_buy=1, meta_heat=1)
    scanner = SimpleNamespace(tokens={tok.mint: tok},
        observation_generation=lambda mint: 7,
        v2hot=SimpleNamespace(mints=lambda: {}))
    calls = []
    trader = SimpleNamespace(shadow=SimpleNamespace(marks=[]),
        route_evidence=lambda mint, now: {'bag_probe': {'status': 'unknown',
            'observed_at': now - 1, 'provider_at': None}})
    kolbook = SimpleNamespace(poll=lambda *a: calls.append('poll'))
    rt = Category2Runtime(cfg, scanner, trader=trader, kolbook=kolbook)
    rt.defer_shadow_context = True
    return rt, tok, calls


def entry(tok):
    return (tok.mint, tok.score, tok.verdict, 1, (), 7)


def test_full_pass_prepares_social_before_shadow_wake(cfg):
    rt, tok, calls = rig(cfg)
    assert rt.shadow_enqueue((entry(tok),)) == 'staged'
    assert not rt.shadow.wake.is_set()
    rt.prepare_context()
    assert calls == ['poll']
    assert tok.confluence == 2
    assert rt.shadow.wake.is_set()
    tok.confluence = 99
    tok.confl = 'changed-after-capture'
    rt.shadow.assemble_pending()
    record = rt.shadow.latest[tok.mint]
    assert record.social['confluence'] == 2
    assert record.social['confl'] == 'whale+wave'
    assert record.sellability['routes']['bag_probe']['status'] == 'unknown'
    assert record.freshness['context_prepared_at'] > 0
    assert rt.health_payload()['context']['cycles'] == 1


def test_staged_batches_are_bounded_and_replaced(cfg):
    rt, tok, calls = rig(cfg)
    rt.shadow_enqueue((entry(tok),))
    rt.shadow_enqueue((entry(tok),))
    rt.prepare_context()
    rt.shadow.assemble_pending()
    assert rt.shadow.records_built == 1
    assert rt.health_payload()['context']['batches_replaced'] == 1


def test_prepared_record_freezes_all_sections_and_nested_values(cfg):
    rt, tok, _ = rig(cfg)
    now = time.time()
    tok.price_usd = 10
    tok.rug_score = 5
    tok.rug_risks = ['original']
    tok.whale_net_sol = 1
    tok.roundtrip_pct = 95
    tok.seen_at = now - 2
    tok.fomo_received_at = now - 3
    tok.fomo_price_usd = 10
    tok.sources = {'original'}
    conflict = {'field': 'price_usd', 'values': [10, 11]}
    rt.scanner.conflict_ring = SimpleNamespace(conflicts=lambda mint: [conflict])
    rt.shadow_enqueue((entry(tok),))
    rt.prepare_context()
    tok.price_usd = 99
    tok.rug_score = 80
    tok.rug_risks.append('later')
    tok.whale_net_sol = -10
    tok.roundtrip_pct = 0
    tok.seen_at = now
    tok.fomo_received_at = now
    tok.fomo_price_usd = 99
    tok.sources.add('later')
    conflict['values'].append(99)
    rt.shadow.assemble_pending(now=now + 1)
    saved = json.loads((Path(cfg.data_dir) / 'evidence-shadow.jsonl').read_text())
    assert saved['market']['price_usd'] == 10
    assert saved['market']['sources'] == ['original']
    # cold review 2026-09-10 (F2): each fomo value rides with its own lineage
    assert saved['market']['fomo']['price_usd']['value'] == 10
    assert saved['security']['rug_score'] == 5
    assert saved['security']['rug_risks'] == ['original']
    assert saved['flow']['whale_net_sol'] == 1
    assert saved['sellability']['roundtrip_pct'] == 95
    assert saved['conflicts'] == [{'field': 'price_usd', 'values': [10, 11]}]
    assert saved['freshness']['seen_age_s'] == 3
    assert saved['freshness']['fomo_received_age_s'] == 4
    assert saved['freshness']['snapshot_scope'] == 'prepared_full_record'
    assert rt.shadow.health_fragment()['frozen_records'] == 1


def test_context_rejects_rank_outputs_already_changed_before_capture(cfg):
    rt, tok, _ = rig(cfg)
    rt.shadow_enqueue((entry(tok),))
    tok.score += 1
    rt.prepare_context()
    assert rt.shadow.assemble_pending() == 0
    assert rt.shadow.health_fragment()['context_stale'] == 1


def test_field_lineage_is_frozen_with_record_and_reages_at_assembly(cfg):
    from memehound.field_provenance import write_fields
    rt, tok, _ = rig(cfg)
    now = time.time()
    write_fields(tok, {'price_usd': 10}, source='dex',
                 received_at=now - 170, now=now)
    rt.shadow_enqueue((entry(tok),))
    rt.prepare_context()
    write_fields(tok, {'price_usd': 99}, source='gecko',
                 received_at=now, now=now)
    rt.shadow.assemble_pending(now=now + 20)
    row = rt.shadow.latest[tok.mint].to_dict()
    assert row['provenance']['price_usd']['value'] == 10
    assert row['provenance']['price_usd']['provider'] == 'dexscreener'
    assert row['provenance']['price_usd']['receipt_ts'] == now - 170
    assert row['provenance']['price_usd']['state'] == 'stale'
    assert row['provenance']['fdv']['state'] == 'unknown'


def test_app_prepares_before_strategy_and_keeps_second_look(cfg, monkeypatch):
    rt, tok, calls = rig(cfg)
    app = App.__new__(App)
    app.category2, app.scanner, app.trader = rt, rt.scanner, rt.trader
    app.kolbook = rt.kolbook
    app.audit = None
    app._scan_stage_start = lambda *a: 0
    app._scan_stage_done = lambda *a: None
    app._record_radar_candles = lambda: None
    app._publish_radar = lambda: None
    app._strategy_targets = lambda: [tok]
    app._mark_strategies_evaluated = lambda *a: None
    app._build_maintenance_snapshot = lambda *a: None

    async def scan():
        rt.shadow_enqueue((entry(tok),))
        return [tok]

    async def sol_price():
        assert not rt.shadow.wake.is_set()
        return 100

    async def strategies(targets, solp, *, second_look):
        assert calls == ['poll']
        assert tok.confluence == 2
        assert rt.shadow.wake.is_set()
        assert second_look is True
        calls.append('strategy')
        return set()

    async def offer(snapshot):
        pass

    rt.scanner.scan = scan
    app._run_ranked_strategies = strategies
    app._offer_maintenance = offer
    monkeypatch.setattr('memehound.app.S.sol_price', sol_price)
    asyncio.run(app.scan_cycle())
    assert calls == ['poll', 'strategy']


def test_strategy_pass_does_not_poll_or_construct_context(cfg):
    rt, tok, calls = rig(cfg)
    app = App.__new__(App)
    app.scanner, app.trader, app.kolbook = rt.scanner, rt.trader, rt.kolbook
    app.audit = None
    app.log = lambda *a: None

    async def second_look(solp):
        calls.append('second-look')

    app.trader.run_second_look = second_look
    asyncio.run(app._run_ranked_strategies([], 100, second_look=True))
    assert calls == ['second-look']
    assert not tok.confluence


def test_real_trader_routes_reach_archived_record_without_token_route(cfg):
    from memehound.trader import Trader
    rt, tok, calls = rig(cfg)
    trader = Trader(cfg, cfg.data_dir)
    position = SimpleNamespace(mint=tok.mint, qty=10.0, decimals=6)
    trader.positions[tok.mint] = position
    quote = {'outAmount': '100000000'}
    observed_at = time.time() - 1
    trader.prime_route_quote(position, 10_000_000, quote, 100, observed_at)
    rt.shadow.routes_fn = trader.route_evidence
    rt.shadow_enqueue((entry(tok),))
    rt.prepare_context()
    quote['outAmount'] = '1'
    position.qty = 1
    assert not hasattr(tok, 'route')
    rt.shadow.assemble_pending()
    rows = [json.loads(s) for s in
            (Path(cfg.data_dir) / 'evidence-shadow.jsonl').read_text().splitlines()]
    assert len(rows) == 1
    saved = rows[0]['sellability']['routes']['position_quote']
    assert saved['out_amount_raw'] == 100000000
    assert saved['amount_raw'] == 10_000_000
    assert saved['observed_at'] == observed_at
    assert saved['provider_at'] is None
    assert rows[0]['social']['confluence'] == 2
    assert rows[0]['generation'] == 7
