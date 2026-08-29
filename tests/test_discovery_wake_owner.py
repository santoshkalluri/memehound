"""The serialized discovery owner and incremental resolution (1B stage 3).

Adapted from the category 1B branch: the owner serializes full scans and
due-only incremental epochs in one task and wakes within
``incremental_wake_s`` for pending durable work. Incremental resolution
keeps main's ack-after-examination — an anchored market observation
acknowledges the generation it examined through the merge authority;
nothing else consumes. The branch's strategy-step journal is replaced by
main's own once-per-changed-generation dedupe (`strategy_dedupe`).
"""
import asyncio
import hashlib
import json
import time

import pytest

from memehound import scanner as scanner_module
from memehound.app import App
from memehound.discovery_work import DiscoveryNomination
from memehound.scanner import IncrementalResult, Scanner


class AuditSpy:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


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


def market_row(mint):
    return {
        "price_usd": 1.0, "liquidity_usd": 50_000.0, "vol_m5": 5_000.0,
        "pair_address": _mint(f"pair-{mint}"), "dex": "test",
    }


@pytest.fixture
def wake_cfg(cfg):
    cfg._d["discovery"]["inbox_enabled"] = True
    cfg._d["discovery"]["wake_enabled"] = True
    cfg._d["enrich_top_n"] = 0
    return cfg


def offline_scanner(cfg, monkeypatch, pairs, audit=None):
    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", pairs)
    return Scanner(cfg, rpc=object(), audit=audit)


def _nominate(scanner, mint, *, source="x-wave", received_at=100.0,
              kind="social"):
    scanner.discovery_work._receipt_clock = lambda: received_at
    return scanner.discovery_work.nominate(DiscoveryNomination(
        mint=mint, source=source, source_at=received_at,
        received_at=received_at, kind=kind))


class RecordingAudit:
    def __init__(self):
        self.rows = []

    def write(self, *args, **kwargs):
        self.rows.append((args, kwargs))


# ---------------------------------------------------- incremental resolve ---

def test_incremental_resolution_takes_only_bounded_due_mints(
        wake_cfg, monkeypatch):
    """20-mint batches, one durable settle per batch, ack on the anchored
    examination (main's rule — the branch retained for a strategy journal
    the port replaces with strategy_dedupe)."""
    requested = []

    async def pairs(mints):
        requested.append(tuple(mints))
        return {mint: market_row(mint) for mint in mints}

    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    mints = tuple(_mint(f"bounded-{index}") for index in range(25))
    for mint in mints:
        _nominate(scanner, mint)
    writes = []
    write_items = scanner.discovery_work._write_items

    def counted(items, totals=None):
        writes.append(tuple(items))
        return write_items(items, totals)

    monkeypatch.setattr(scanner.discovery_work, "_write_items", counted)

    first_snapshot = scanner.discovery_work.due(now=100.0, limit=20)
    first = run(scanner.resolve_pending(now=100.0, limit=100))
    assert first.attempted_generations == tuple(
        (work.mint, work._generation) for work in first_snapshot)
    assert len(writes) == 1                     # one settle per batch
    assert len(first.acknowledged) == 20
    second = run(scanner.resolve_pending(now=100.0, limit=100))

    assert tuple(map(len, requested)) == (20, 5)
    assert len(second.acknowledged) == 5
    assert scanner.discovery_work.pending_count == 0
    assert scanner._claims_by_source == {}


def test_incremental_resolution_fetches_only_new_changed_or_retry_due_work(
        wake_cfg, monkeypatch):
    first_mint = _mint("retry-due")
    second_mint = _mint("new")
    requested = []

    async def pairs(mints):
        requested.append(tuple(mints))
        if list(mints) == [second_mint]:
            return {second_mint: market_row(second_mint)}
        return {}

    monkeypatch.setattr(scanner_module.time, "time", lambda: 100.0)
    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    _nominate(scanner, first_mint)

    run(scanner.resolve_pending(now=100.0, limit=20))       # defers +5s
    run(scanner.resolve_pending(now=104.9, limit=20))       # not due yet
    _nominate(scanner, second_mint, received_at=104.9)
    run(scanner.resolve_pending(now=104.9, limit=20))       # only the new
    run(scanner.resolve_pending(now=105.0, limit=20))       # retry due

    assert requested == [(first_mint,), (second_mint,), (first_mint,)]


@pytest.mark.parametrize("outcome", ["empty", "429", "5xx", "timeout"])
def test_incremental_provider_failures_defer_without_acknowledgement(
        wake_cfg, monkeypatch, outcome):
    mint = _mint(f"failure-{outcome}")
    monkeypatch.setattr(scanner_module.time, "time", lambda: 100.0)

    async def pairs(_mints):
        if outcome == "empty":
            return {}
        if outcome == "timeout":
            await asyncio.sleep(0.2)
            return {}
        raise RuntimeError(outcome)

    if outcome == "timeout":
        monkeypatch.setattr(
            scanner_module, "PAIR_RESOLUTION_TIMEOUT_S", 0.01)
    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    _nominate(scanner, mint)

    result = run(scanner.resolve_pending(now=100.0, limit=20))

    work = scanner.discovery_work.get(mint)
    assert work is not None
    assert work.attempts == 1
    assert work.next_attempt_at == 105.0
    assert result.acknowledged == ()
    assert result.deferred == (mint,)


def test_incremental_cancellation_persists_defer_before_reraising(
        wake_cfg, monkeypatch):
    mint = _mint("cancelled")
    monkeypatch.setattr(scanner_module.time, "time", lambda: 100.0)
    started = asyncio.Event()

    async def pairs(_mints):
        started.set()
        await asyncio.Future()

    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    _nominate(scanner, mint)

    async def scenario():
        task = asyncio.create_task(
            scanner.resolve_pending(now=100.0, limit=20))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())

    persisted = json.loads(open(
        scanner._claims_path, encoding="utf-8").read())
    row = persisted["items"][mint]
    assert row["attempts"] == 1
    assert row["next_attempt_at"] == 105.0


def test_incremental_identity_only_row_defers_and_invents_no_freshness(
        wake_cfg, monkeypatch):
    """The valuation-anchor pin holds in the wake path: a bare identity
    answer is not an examination and never consumes the claim."""
    mint = _mint("identity-only-wake")
    monkeypatch.setattr(scanner_module.time, "time", lambda: 100.0)

    async def pairs(mints):
        return {m: {"pair_address": _mint("identity-pair"), "dex": "test"}
                for m in mints}

    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    _nominate(scanner, mint)

    result = run(scanner.resolve_pending(now=100.0, limit=20))

    assert result.acknowledged == ()
    assert result.deferred == (mint,)
    assert result.examined == ()
    assert mint not in scanner.tokens       # nothing merged, nothing fresh
    work = scanner.discovery_work.get(mint)
    assert work is not None and work.last_error == "empty-market-row"


def test_concurrent_nomination_survives_an_older_fetch_generation(
        wake_cfg, monkeypatch):
    """Port adaptation: the market truth from a genuine Dex answer is
    APPLIED (main's semantics — fresh data is fresh data) while the ROW
    is retained for the newer generation and re-examined next pass."""
    mint = _mint("concurrent-generation")
    requests = []
    scanner_box = {}

    async def pairs(mints):
        requests.append(tuple(mints))
        if len(requests) == 1:
            _nominate(scanner_box["scanner"], mint, source="ag-alert",
                      received_at=101.0, kind="curated")
        return {mint: market_row(mint)}

    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    scanner_box["scanner"] = scanner
    _nominate(scanner, mint)

    first = run(scanner.resolve_pending(now=100.0, limit=20))
    current = scanner.discovery_work.get(mint)
    assert first.acknowledged == ()                # older look consumed nothing
    assert first.examined == (mint,)               # but the truth landed
    assert scanner.tokens[mint].price_usd == 1.0
    assert current is not None
    assert current.sources == frozenset({"x-wave", "ag-alert"})

    second = run(scanner.resolve_pending(now=101.0, limit=20))
    assert second.acknowledged == (mint,)
    assert requests == [(mint,), (mint,)]
    assert scanner.discovery_work.get(mint) is None


def test_pure_evidence_only_work_never_calls_dex_or_mutates_tokens(
        wake_cfg, monkeypatch):
    mint = _mint("pure-evidence-only")
    calls = []

    async def unexpected_pairs(mints):
        calls.append(tuple(mints))
        raise AssertionError("pure evidence reached Dex")

    scanner = offline_scanner(wake_cfg, monkeypatch, unexpected_pairs)
    before = dict(scanner.tokens)
    scanner.discovery_work.nominate(DiscoveryNomination(
        mint=mint, source="fomo:dataset", source_at=100.0,
        received_at=100.0, kind="evidence", evidence_only=True))

    result = run(scanner.resolve_pending(now=10_000.0, limit=20))

    assert result == IncrementalResult()
    assert scanner.tokens == before
    assert scanner.discovery_work.get(mint) is not None
    assert calls == []


# ----------------------------------------------------------- fomo ingress ---

def test_fake_fomo_nomination_uses_only_source_neutral_ingress(
        wake_cfg, monkeypatch):
    """The Fomo compatibility contract end to end: an evidence-only
    submission is durable provenance, wakes nothing, polls nothing, and
    stays out of Token.sources and the policy lanes."""
    mint = _mint("fake-fomo-nomination")
    calls = []

    async def pairs(mints):
        calls.append(tuple(mints))
        return {mint: market_row(mint)}

    async def unexpected(*_args, **_kwargs):
        raise AssertionError("ingress polled a scheduled source")

    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    monkeypatch.setattr(scanner_module.S, "dex_profile_result", unexpected)
    monkeypatch.setattr(scanner_module.S, "gecko_pools_result", unexpected)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_result", unexpected)
    monkeypatch.setattr(scanner_module.S, "gmgn_flow_result", unexpected)
    _nominate(scanner, mint)
    app = App.__new__(App)
    app.cfg = wake_cfg
    app.scanner = scanner
    app._discovery_wake = asyncio.Event()
    app._publish_discovery_health = lambda: None

    result = app.submit_discovery_nomination(DiscoveryNomination(
        mint=mint, source="fomo:fake", source_at=100.0,
        received_at=100.0, kind="optional-producer"))
    resolved = run(scanner.resolve_pending(now=time.time() + 1, limit=20))

    assert result.value == "merged"
    assert not app._discovery_wake.is_set()      # evidence never wakes
    assert resolved.acknowledged == (mint,)
    assert scanner.tokens[mint].sources == {"x-wave"}
    assert calls and calls[0] == (mint,)


def test_policy_submission_wakes_the_owner_and_passes_admission(
        wake_cfg, monkeypatch):
    mint = _mint("policy-submission")

    async def pairs(mints):
        return {m: market_row(m) for m in mints}

    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    app = App.__new__(App)
    app.cfg = wake_cfg
    app.scanner = scanner
    app._discovery_wake = asyncio.Event()
    app._publish_discovery_health = lambda: None

    result = app.submit_discovery_nomination(DiscoveryNomination(
        mint=mint, source="x-wave", source_at=100.0,
        received_at=100.0, kind="social"))

    assert result.value == "new"
    assert app._discovery_wake.is_set()
    assert app._discovery_wake_requested_at is not None
    work = scanner.discovery_work.get(mint)
    assert work is not None and work.candidate_sources == {"x-wave"}
    assert scanner._claims_by_source == {"x-wave": 1}


def test_capped_policy_submission_parks_and_never_wakes_for_nothing(
        wake_cfg, monkeypatch):
    """FIX-5 through the ingress: a source-capped durable submission
    parks — owed, not due — and the owner has nothing to wake for."""
    wake_cfg._d["discovery"]["fairness_enabled"] = True
    wake_cfg._d["discovery"]["source_claim_max"] = 1

    async def pairs(_mints):
        return {}

    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    app = App.__new__(App)
    app.cfg = wake_cfg
    app.scanner = scanner
    app._discovery_wake = asyncio.Event()
    app._publish_discovery_health = lambda: None

    first = app.submit_discovery_nomination(DiscoveryNomination(
        mint=_mint("cap-first"), source="x-wave", source_at=1.0,
        received_at=1.0, kind="social"))
    app._discovery_wake.clear()
    second = app.submit_discovery_nomination(DiscoveryNomination(
        mint=_mint("cap-second"), source="x-wave", source_at=2.0,
        received_at=2.0, kind="social"))

    assert first.value == "new" and second.value == "new"
    parked = scanner.discovery_work.get(_mint("cap-second"))
    assert parked is not None and parked.parked
    horizon = time.time() + 10_000.0
    assert [w.mint for w in scanner.discovery_work.due(
        now=horizon, limit=10)] == [_mint("cap-first")]


def test_optional_provenance_is_byte_equivalent_for_score_and_eligibility(
        wake_cfg, monkeypatch, tmp_path):
    mint = _mint("optional-score-equivalence")

    async def pairs(_mints):
        return {mint: market_row(mint)}

    monkeypatch.setattr(scanner_module.time, "time", lambda: 100.0)
    monkeypatch.setattr(scanner_module.S, "dex_token_pairs", pairs)
    snapshots = []
    eligibility = []
    for name, include_optional in (("control", False), ("optional", True)):
        data_dir = tmp_path / name
        data_dir.mkdir()
        wake_cfg._d["data_dir"] = str(data_dir)
        scanner = Scanner(wake_cfg, rpc=object())
        _nominate(scanner, mint)
        if include_optional:
            scanner.discovery_work.nominate(DiscoveryNomination(
                mint=mint, source="fomo:fake", source_at=100.0,
                received_at=100.0, kind="evidence"))
        result = run(scanner.resolve_pending(now=100.0, limit=20))
        assert result.examined == (mint,)
        token = scanner.tokens[mint]
        scanner_module.safety.score(token, wake_cfg)
        snapshots.append(json.dumps(
            scanner_module.token_snapshot(token), sort_keys=True,
            separators=(",", ":")).encode())
        eligibility.append(scanner._radar_ok(token, 100.0))

    assert snapshots[0] == snapshots[1]
    assert eligibility[0] == eligibility[1]


# ------------------------------------------------------------- the owner ----

def test_discovery_owner_serializes_full_and_pending_incremental_epochs(
        wake_cfg):
    async def scenario():
        full_entered = asyncio.Event()
        release_full = asyncio.Event()
        incremental_done = asyncio.Event()
        stop = asyncio.Event()
        active = 0
        max_active = 0
        order = []

        class Work:
            pending = False
            mutation_locked = False

            def due(self, *, now, limit):
                del now, limit
                return (object(),) if self.pending else ()

        class FakeScanner:
            scans = 0
            last_scan_s = 0.0
            discovery_work = Work()

            def source_work_due(self, _now=None):
                return False

            def next_source_due_at(self):
                return None

            def due_source_requested_at(self, _now=None):
                return None

        scanner = FakeScanner()

        app = App.__new__(App)
        app.cfg = wake_cfg
        app.cfg._d["scan_interval_s"] = 30
        app.cfg._d["scan_timeout_s"] = 120
        app.audit = RecordingAudit()
        app.headless = False
        app.ranked = []
        app.scanner = scanner
        app._discovery_wake = asyncio.Event()
        app._publish_discovery_health = lambda: None

        async def incremental():
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            order.append("incremental")
            scanner.discovery_work.pending = False
            active -= 1
            incremental_done.set()
            stop.set()
            return IncrementalResult()

        app._run_incremental_discovery_epoch = incremental

        async def scan_cycle():
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            order.append("full-start")
            full_entered.set()
            await release_full.wait()
            order.append("full-end")
            active -= 1

        app.scan_cycle = scan_cycle
        owner = asyncio.create_task(app._discovery_owner_loop(stop))
        try:
            await asyncio.wait_for(full_entered.wait(), timeout=1)
            scanner.discovery_work.pending = True
            app._discovery_wake.set()
            app._discovery_wake.set()
            await asyncio.sleep(0)
            assert order == ["full-start"]
            release_full.set()
            await asyncio.wait_for(incremental_done.wait(), timeout=1)
            await owner
        finally:
            stop.set()
            release_full.set()
            await asyncio.gather(owner, return_exceptions=True)

        assert order == ["full-start", "full-end", "incremental"]
        assert max_active == 1

    run(scenario())


def test_owner_delay_is_bounded_by_the_wake_interval(wake_cfg):
    """The <=5s promise: whatever else is scheduled, the owner sleeps at
    most incremental_wake_s before re-checking for pending work."""
    app = App.__new__(App)
    app.cfg = wake_cfg

    class FakeScanner:
        discovery_work = None

    app.scanner = FakeScanner()

    delay = app._next_discovery_owner_delay(now=0.0, next_full_at=30.0)
    assert delay == 5.0

    wake_cfg._d["discovery"]["incremental_wake_s"] = 2
    assert app._next_discovery_owner_delay(0.0, 30.0) == 2.0
    # an imminent full epoch shortens the sleep further
    assert app._next_discovery_owner_delay(29.5, 30.0) == pytest.approx(0.5)


def test_incremental_epoch_runs_changed_strategies_once_and_consumes_wakes(
        wake_cfg, monkeypatch):
    """A nomination resolves, re-ranks and runs the ranked strategies for
    the changed set exactly once (strategy_dedupe); its wake request is
    consumed by the servicing epoch."""
    wake_cfg._d["discovery"]["strategy_dedupe"] = True
    mint = _mint("epoch-changed")

    async def pairs(mints):
        return {m: market_row(m) for m in mints}

    scanner = offline_scanner(wake_cfg, monkeypatch, pairs)
    monkeypatch.setattr(scanner, "_radar_ok", lambda *_args: True)
    monkeypatch.setattr(scanner_module.safety, "score",
                        lambda *_args: None)
    app = App.__new__(App)
    app.cfg = wake_cfg
    app.scanner = scanner
    app.ranked = []
    app.sol = 80.0
    app.audit = scanner.audit
    app._evaluated_obs_gen = {}
    app._discovery_wake = asyncio.Event()
    app._publish_discovery_health = lambda: None
    app._publish_radar = lambda: None
    app._build_maintenance_snapshot = lambda _sol: object()

    async def offer(_snapshot):
        return None

    app._offer_maintenance = offer
    strategy_calls = []

    async def strategies(tokens, _sol, *, second_look):
        strategy_calls.append(
            (tuple(token.mint for token in tokens), second_look))
        return set()

    app._run_ranked_strategies = strategies

    result = app.submit_discovery_nomination(DiscoveryNomination(
        mint=mint, source="x-wave", source_at=100.0, received_at=100.0,
        kind="social"))
    assert result.value == "new"
    assert app._capture_discovery_wakes()

    first = run(app._run_incremental_discovery_epoch())
    assert first.acknowledged == (mint,)
    assert first.changed == (mint,)
    assert strategy_calls == [((mint,), False)]
    assert app._capture_discovery_wakes() == frozenset()
    assert [t.mint for t in app.ranked] == [mint]

    # the SAME unchanged observation never runs the strategies again
    second = run(app._run_incremental_discovery_epoch())
    assert second == IncrementalResult()
    assert strategy_calls == [((mint,), False)]


def test_flag_off_owner_dispatch_uses_the_legacy_loop(cfg):
    app = App.__new__(App)
    app.cfg = cfg
    seen = []

    async def legacy(stop):
        seen.append("legacy")
        del stop

    async def owner(stop):
        seen.append("owner")
        del stop

    app._discovery_loop = legacy
    app._discovery_owner_loop = owner

    run(app._configured_discovery_loop(asyncio.Event()))
    assert seen == ["legacy"]

    cfg._d["discovery"]["inbox_enabled"] = True
    cfg._d["discovery"]["wake_enabled"] = True
    run(app._configured_discovery_loop(asyncio.Event()))
    assert seen == ["legacy", "owner"]
