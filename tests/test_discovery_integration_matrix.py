"""End-to-end matrix for the fully armed 1B port (all three stages on).

One nomination per source class lands in DiscoveryWorkStore, wakes the
serialized owner within the wake bound, passes admission/fairness,
examines through the merge authority, and acknowledges exactly once.
Fomo (evidence-only) proves the inverse: durable, silent, untouched.
"""
import asyncio
import hashlib
import time

import pytest

from memehound import scanner as scanner_module
from memehound.app import App
from memehound.discovery_work import DiscoveryNomination
from memehound.scanner import Scanner


def run(coro):
    return asyncio.run(coro)


def _mint(label: str) -> str:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    digest = hashlib.sha256(label.encode()).digest()
    number = int.from_bytes(digest, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = alphabet[remainder] + encoded
    return "1" * (len(digest) - len(digest.lstrip(b"\0"))) + encoded


class AuditSpy:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


@pytest.fixture
def armed_cfg(cfg):
    cfg._d["discovery"]["inbox_enabled"] = True
    cfg._d["discovery"]["source_aware_enabled"] = True
    cfg._d["discovery"]["wake_enabled"] = True
    cfg._d["discovery"]["fairness_enabled"] = True
    cfg._d["enrich_top_n"] = 0
    return cfg


def _quiet_providers(monkeypatch):
    from memehound.discovery_contract import SourceOutcome, SourceResult

    async def empty_list():
        at = time.time()
        return SourceResult(SourceOutcome.EMPTY, [], at, at)

    async def empty_map(*_args, **_kwargs):
        at = time.time()
        return SourceResult(SourceOutcome.EMPTY, {}, at, at)

    monkeypatch.setattr(scanner_module.S, "dex_profile_result", empty_list)
    monkeypatch.setattr(scanner_module.S, "dex_boosted_result", empty_map)
    monkeypatch.setattr(scanner_module.S, "gecko_pools_result", empty_map)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_result", empty_map)
    monkeypatch.setattr(scanner_module.S, "gmgn_flow_result", empty_map)


def _armed_app(cfg, monkeypatch, pairs):
    monkeypatch.setattr(scanner_module.S, "dex_token_pairs", pairs)
    audit = AuditSpy()
    scanner = Scanner(cfg, rpc=object(), audit=audit)
    scanner.v2hot.mints = lambda: {}
    app = App.__new__(App)
    app.cfg = cfg
    app.scanner = scanner
    app.ranked = []
    app.sol = 80.0
    app.audit = audit
    app._evaluated_obs_gen = {}
    app._discovery_wake = asyncio.Event()
    app._publish_discovery_health = lambda: None
    app._publish_radar = lambda: None
    app._build_maintenance_snapshot = lambda _sol: object()

    async def offer(_snapshot):
        return None

    app._offer_maintenance = offer

    async def strategies(tokens, _sol, *, second_look):
        del tokens, second_look
        return set()

    app._run_ranked_strategies = strategies
    return app, scanner, audit


CLASSES = [
    # (label, source, channel): channel "callback" rides the event drain,
    # "recovered" the 1D drain, "submit" the App/Fomo policy ingress
    ("event-social", "x-wave", "callback"),
    ("event-recheck", "launch-recheck", "callback"),
    ("event-birth", "birth:bonk", "callback"),
    ("recovery-backfill", "pumpportal-backfill:create", "recovered"),
    ("dex-class", "profile", "submit"),
    ("gecko-class", "gecko-new", "submit"),
    ("gmgn-class", "gmgn-trending-1m", "submit"),
    ("v2-class", "v2:cto", "submit"),
]


@pytest.mark.parametrize("label,source,channel", CLASSES)
def test_nomination_lands_wakes_examines_through_authority_and_acks_once(
        armed_cfg, monkeypatch, label, source, channel):
    mint = _mint(f"matrix-{label}")
    _quiet_providers(monkeypatch)
    fetches = []

    async def pairs(mints):
        fetches.append(tuple(mints))
        return {m: {
            "price_usd": 1.0, "liquidity_usd": 50_000.0, "vol_m5": 5_000.0,
            "pair_address": _mint(f"matrix-pair-{label}"), "dex": "test",
        } for m in mints}

    app, scanner, audit = _armed_app(armed_cfg, monkeypatch, pairs)

    if channel == "callback":
        queue = [mint] if not source.startswith("birth:") else [
            (mint, source.split(":", 1)[1])]

        def drain():
            out, queue[:] = list(queue), []
            return out

        if source == "x-wave":
            scanner.x_wave = drain
        elif source == "launch-recheck":
            scanner.launch_recheck = drain
        else:
            scanner.foreign_births = drain
        # the event drain runs inside the (collect) phase of an epoch
        run(app._run_incremental_discovery_epoch())
    elif channel == "recovered":
        queue = [(mint, source)]

        def drain():
            out, queue[:] = list(queue), []
            return out

        scanner.recovered_nominations = drain
        run(app._run_incremental_discovery_epoch())
    else:
        result = app.submit_discovery_nomination(DiscoveryNomination(
            mint=mint, source=source, source_at=time.time(),
            received_at=time.time(), kind="candidate"))
        assert result.value == "new"
        assert app._discovery_wake.is_set()     # the owner is woken
        run(app._run_incremental_discovery_epoch())

    # examined through the authority: an anchored canonical apply stamped
    # trusted pair-market freshness and propagated seen_at
    tok = scanner.tokens[mint]
    assert tok.price_usd == 1.0
    assert tok._pair_market_seen_at > 0
    assert tok.seen_at == tok._pair_market_seen_at
    # ...and acked exactly once
    acks = [row for row in audit.rows
            if row.get("mint") == mint and row["decision"] == "ack"]
    assert len(acks) == 1
    assert acks[0]["reason"] == "market-row"
    assert source in acks[0]["evidence"]["sources"]
    assert scanner.discovery_work.get(mint) is None
    assert scanner._claims_by_source == {}

    # a second epoch finds nothing to do and never re-examines
    before = len(fetches)
    run(app._run_incremental_discovery_epoch())
    assert len(fetches) == before


def test_fomo_evidence_lands_durably_but_never_wakes_or_examines(
        armed_cfg, monkeypatch):
    mint = _mint("matrix-fomo")
    _quiet_providers(monkeypatch)

    async def pairs(_mints):
        raise AssertionError("evidence-only work reached Dex")

    app, scanner, audit = _armed_app(armed_cfg, monkeypatch, pairs)

    result = app.submit_discovery_nomination(DiscoveryNomination(
        mint=mint, source="fomo:trending", source_at=time.time(),
        received_at=time.time(), kind="dataset"))

    assert result.value == "new"
    assert not app._discovery_wake.is_set()
    run(app._run_incremental_discovery_epoch())

    work = scanner.discovery_work.get(mint)
    assert work is not None                    # durable provenance
    assert work.candidate_sources == frozenset()
    assert mint not in scanner.tokens
    assert not any(row.get("mint") == mint and row["decision"] == "ack"
                   for row in audit.rows)


def test_armed_owner_services_a_submission_within_the_wake_bound(
        armed_cfg, monkeypatch):
    """Real-time wake proof, time-scaled: with the wake bound at 0.2s a
    submitted nomination is examined and acked well inside one second.
    The production bound (5s) is the same mechanism with a larger knob;
    the deadline arithmetic is pinned in the owner-delay test."""
    armed_cfg._d["discovery"]["incremental_wake_s"] = 0.2
    armed_cfg._d["scan_interval_s"] = 3600      # no full epoch interferes
    mint = _mint("matrix-wake-bound")
    _quiet_providers(monkeypatch)
    acked = asyncio.Event()

    async def pairs(mints):
        return {m: {
            "price_usd": 1.0, "liquidity_usd": 50_000.0, "vol_m5": 5_000.0,
            "pair_address": _mint("matrix-wake-pair"), "dex": "test",
        } for m in mints}

    app, scanner, audit = _armed_app(armed_cfg, monkeypatch, pairs)

    async def scan_cycle():
        return None

    app.scan_cycle = scan_cycle
    app.headless = False
    app.log = lambda *_a, **_k: None
    app._write_runtime_audit = lambda *_a, **_k: None
    app._maintenance_evidence = lambda _epoch: {}

    async def scenario():
        stop = asyncio.Event()
        owner = asyncio.create_task(app._discovery_owner_loop(stop))
        await asyncio.sleep(0.05)               # owner reaches its sleep
        submitted_at = time.monotonic()
        app.submit_discovery_nomination(DiscoveryNomination(
            mint=mint, source="x-wave", source_at=time.time(),
            received_at=time.time(), kind="social"))

        async def watch():
            while scanner.discovery_work.get(mint) is not None:
                await asyncio.sleep(0.01)
            acked.set()

        watcher = asyncio.create_task(watch())
        try:
            await asyncio.wait_for(acked.wait(), timeout=2.0)
        finally:
            elapsed = time.monotonic() - submitted_at
            stop.set()
            wake = app.__dict__.get("_discovery_wake")
            if wake is not None:
                wake.set()
            watcher.cancel()
            await asyncio.gather(owner, watcher, return_exceptions=True)
        return elapsed

    elapsed = run(scenario())
    assert elapsed < 1.0
    acks = [row for row in audit.rows
            if row.get("mint") == mint and row["decision"] == "ack"]
    assert len(acks) == 1


def test_migration_at_scale_loses_zero_claims(cfg, monkeypatch, tmp_path):
    """The swap's zero-loss proof at production-like size: 500 v1 claims
    (actives, parks, multi-source rows) all present after the swap, park
    state intact, offered/withheld correctly, and the v2 rewrite
    round-trips every one of them."""
    import json
    import os

    cfg._d["discovery"]["inbox_enabled"] = True
    cfg._d["enrich_top_n"] = 0
    now = time.time()
    rows = {}
    expected_parked = set()
    for index in range(500):
        mint = _mint(f"scale-{index}")
        sources = ["x-wave"] if index % 3 else ["ag-alert", "birth:bonk"]
        row = {"sources": sources, "claimed_at": now - index}
        if index % 7 == 0:
            row["deferred"] = True
            expected_parked.add(mint)
        rows[mint] = row
    os.makedirs(cfg.data_dir, exist_ok=True)
    claims_path = os.path.join(cfg.data_dir, "discovery-claims.json")
    with open(claims_path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh)

    async def pairs(_mints):
        return {}

    monkeypatch.setattr(scanner_module.S, "dex_token_pairs", pairs)
    scanner = Scanner(cfg, rpc=object())

    migrated = scanner.discovery_work.snapshot()
    assert len(migrated) == 500                       # zero claims lost
    assert {mint for mint, work in migrated.items()
            if work.parked} == expected_parked
    for mint, row in rows.items():
        work = migrated[mint]
        assert work.sources == frozenset(row["sources"])
        assert work.first_received_at == pytest.approx(row["claimed_at"])
        assert work.candidate_sources == frozenset(row["sources"])

    # force one durable mutation so the v2 rewrite lands, then reload
    any_active = next(m for m, w in migrated.items() if not w.parked)
    assert scanner.discovery_work.defer(
        migrated[any_active], now=now, error="retry")
    with open(claims_path, encoding="utf-8") as fh:
        rewritten = json.load(fh)
    assert rewritten["version"] == 2
    assert len(rewritten["items"]) == 500
    from memehound.discovery_work import DiscoveryWorkStore
    reloaded = DiscoveryWorkStore(claims_path, max_items=5000)
    assert len(reloaded.snapshot()) == 500
    assert {mint for mint, work in reloaded.snapshot().items()
            if work.parked} == expected_parked
