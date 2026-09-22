"""The category 1B inbox swap: DiscoveryWorkStore behind the legacy seam.

One commit swaps scanner._discovery_claims for the durable inbox behind
``discovery.inbox_enabled`` (default false). These pins prove the swap is
lossless (every pending claim and every FIX-5 parked claim migrates), that
claim-ack semantics survive whole (compare-before-transition, an empty
examination never consumes, ack-after-examination through the merge
authority), that the 1E admission verdicts (source-cap park, durable
displacement, reserves) act on the store, and that flag-off keeps the
legacy registry and the v1 file format byte-for-byte.
"""
import asyncio
import hashlib
import json
import time

import pytest

from memehound import scanner as scanner_module
from memehound.discovery_work import DiscoveryWorkStore
from memehound.scanner import PRUNE_AFTER_S, Scanner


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
        "symbol": "T", "price_usd": 1.0, "liquidity_usd": 50_000.0,
        "vol_m5": 5_000.0, "vol_h1": 20_000.0,
        "pair_created_ms": int((time.time() - 300) * 1000),
        "pair_address": _mint(f"pair-{mint}"), "dex": "test",
    }


@pytest.fixture
def inbox_cfg(cfg):
    cfg._d["discovery"]["inbox_enabled"] = True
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


def claims_path(cfg):
    import os
    return os.path.join(cfg.data_dir, scanner_module.DISCOVERY_CLAIMS_FILE)


def write_v1_claims(cfg, rows):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(claims_path(cfg), "w", encoding="utf-8") as fh:
        json.dump(rows, fh)


# ------------------------------------------------------------- migration ----

def test_migration_carries_every_pending_and_parked_claim_losslessly(
        inbox_cfg, monkeypatch):
    """The swap's core proof: a live v1 registry (active claims, FIX-5
    parked claims, a multi-source row) enters DiscoveryWorkStore with zero
    claims lost, parked rows still parked, ages preserved."""
    now = time.time()
    active_a = _mint("migrate-active-a")
    active_b = _mint("migrate-active-b")
    parked = _mint("migrate-parked")
    write_v1_claims(inbox_cfg, {
        active_a: {"sources": ["x-wave"], "claimed_at": now - 600},
        active_b: {"sources": ["ag-alert", "launch-recheck"],
                   "claimed_at": now - 300},
        parked: {"sources": ["birth:bonk"], "claimed_at": now - 100,
                 "deferred": True},
    })

    async def pairs(_mints):
        return {}

    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs)

    store_rows = scanner.discovery_work.snapshot()
    assert set(store_rows) == {active_a, active_b, parked}
    assert store_rows[active_a].candidate_sources == frozenset({"x-wave"})
    assert store_rows[active_a].first_received_at == pytest.approx(now - 600)
    assert store_rows[active_b].candidate_sources == frozenset(
        {"ag-alert", "launch-recheck"})
    assert store_rows[parked].parked
    # the admission counters mirror the migrated ACTIVE rows only
    assert scanner._claims_by_source == {
        "x-wave": 1, "ag-alert": 1, "launch-recheck": 1}
    # a restart before any scan still reads every row, park intact
    reread = DiscoveryWorkStore(claims_path(inbox_cfg), max_items=100)
    assert set(reread.snapshot()) == {active_a, active_b, parked}
    assert reread.get(parked).parked

    found = run(scanner._discover())
    # legacy parity: with enforcement off there is no cap, so the parked
    # row re-admits immediately (audited) and everything is offered
    assert set(found) == {active_a, active_b, parked}
    assert found[active_b] == {"ag-alert", "launch-recheck"}
    assert not scanner.discovery_work.get(parked).parked

    # and the rewrite is schema v2 with every claim intact
    raw = json.loads(open(claims_path(inbox_cfg)).read())
    assert raw["version"] == 2
    assert set(raw["items"]) == {active_a, active_b, parked}
    restarted = DiscoveryWorkStore(claims_path(inbox_cfg), max_items=100)
    assert set(restarted.snapshot()) == {active_a, active_b, parked}


def test_migration_expires_aged_rows_with_audit_not_silence(
        inbox_cfg, monkeypatch):
    now = time.time()
    fresh = _mint("migrate-fresh")
    aged = _mint("migrate-aged")
    write_v1_claims(inbox_cfg, {
        fresh: {"sources": ["x-wave"], "claimed_at": now - 60},
        aged: {"sources": ["ag-alert"], "claimed_at": now - PRUNE_AFTER_S - 60},
    })

    async def pairs(_mints):
        return {}

    audit = AuditSpy()
    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs, audit)
    assert scanner.discovery_work.get(aged) is not None   # loaded, not lost

    found = run(scanner._discover())

    assert set(found) == {fresh}
    assert scanner.discovery_work.get(aged) is None
    expired = [row for row in audit.rows
               if row.get("mint") == aged and row["decision"] == "expire"]
    assert expired and expired[0]["reason"] == "nomination-aged-out"
    assert scanner._claims_by_source == {"x-wave": 1}


# ------------------------------------------------- claim-ack semantics ------

def test_armed_empty_examination_never_consumes_then_market_row_acks(
        inbox_cfg, monkeypatch):
    """Ack-after-examination on the store: the empty look retries, the
    anchored market row acknowledges exactly once — via the authority.
    #15 (2026-09-21): the empty look now DEFERS the row under the bounded
    backoff (it used to stay due and be re-asked every full epoch); the
    backoff here is a millisecond so the next scan finds it due again."""
    inbox_cfg._d["discovery"]["retry_base_s"] = 0.001
    requests = []
    attempt = 0

    async def pairs(mints):
        nonlocal attempt
        attempt += 1
        requests.append(sorted(mints))
        if attempt == 1:
            return {}
        return {mint: market_row(mint) for mint in mints}

    audit = AuditSpy()
    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs, audit)
    queues = {
        "launch": [_mint("ack-launch")], "wave": [_mint("ack-wave")],
        "first": [_mint("ack-first")], "ag": [_mint("ack-ag")],
        "foreign": [(_mint("ack-foreign"), "bonk")],
        "recovered": [(_mint("ack-recovered"), "pumpportal-backfill:create")],
    }
    expected = {queues[k][0] if k != "foreign" and k != "recovered"
                else queues[k][0][0] for k in queues}

    def drain(name):
        out, queues[name] = queues[name], []
        return out

    scanner.launch_recheck = lambda: drain("launch")
    scanner.x_wave = lambda: drain("wave")
    scanner.x_first = lambda: drain("first")
    scanner.ag_nominate = lambda: drain("ag")
    scanner.foreign_births = lambda: drain("foreign")
    scanner.recovered_nominations = lambda: drain("recovered")

    run(scanner.scan())
    assert set(requests[0]) == expected
    # the empty look consumed nothing: all six survive, owed under backoff
    rows = scanner.discovery_work.snapshot()
    assert set(rows) == expected
    assert all(row.attempts == 1 and row.last_error == "empty-market-row"
               for row in rows.values())
    time.sleep(0.01)                       # past the millisecond backoff

    run(scanner.scan())
    assert set(requests[1]) == expected
    assert scanner.discovery_work.snapshot() == {}
    acks = [row for row in audit.rows if row["decision"] == "ack"]
    assert {row["mint"] for row in acks} == expected
    assert all(row["reason"] == "market-row" for row in acks)

    run(scanner.scan())
    assert requests[2] == []
    assert scanner._claims_by_source == {}


def test_armed_identity_only_row_does_not_ack_a_claim(
        inbox_cfg, monkeypatch):
    """The valuation-anchor pin (b3414ac) carries into the store path: a
    bare {pair_address, dex} answer is not an examination."""
    mint = _mint("identity-only")

    async def pairs(mints):
        return {m: {"pair_address": _mint("identity-pair"), "dex": "test"}
                for m in mints}

    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs)
    scanner.x_wave = lambda: [mint]

    run(scanner.scan())

    work = scanner.discovery_work.get(mint)
    assert work is not None                      # still owed
    assert scanner.tokens[mint].seen_at == 0.0   # and no freshness invented


def test_armed_newer_generation_in_flight_is_retained_over_older_examination(
        inbox_cfg, monkeypatch):
    """Compare-before-transition via store generations: a policy
    renomination landing while the pair request is in flight survives the
    older examination's ack."""
    mint = _mint("retain-newer")
    scanner_box = {}

    async def pairs(mints):
        scanner = scanner_box["scanner"]
        # the durable row was acked-and-renominated while in flight:
        # simulate by acking the current generation and renominating
        work = scanner.discovery_work.get(mint)
        assert work is not None
        assert scanner.discovery_work.ack(work)
        from memehound.discovery_work import DiscoveryNomination
        scanner.discovery_work.nominate(DiscoveryNomination(
            mint=mint, source="ag-alert", source_at=time.time(),
            received_at=time.time(), kind="curated"))
        return {m: market_row(m) for m in mints}

    audit = AuditSpy()
    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs, audit)
    scanner_box["scanner"] = scanner
    scanner.x_wave = lambda: [mint]

    run(scanner.scan())

    work = scanner.discovery_work.get(mint)
    assert work is not None                    # the NEWER row is retained
    assert work.sources == frozenset({"ag-alert"})
    retained = [row for row in audit.rows
                if row.get("mint") == mint and row["decision"] == "retain"]
    assert retained and retained[0]["reason"] == "newer-nomination"


def test_armed_claim_survives_cancellation_and_restart(
        inbox_cfg, monkeypatch):
    mint = _mint("survive-cancel")
    started = asyncio.Event()

    async def hanging_pairs(_mints):
        started.set()
        await asyncio.Future()

    scanner = offline_scanner(inbox_cfg, monkeypatch, hanging_pairs)
    scanner.x_wave = lambda: [mint]

    async def scenario():
        task = asyncio.create_task(scanner.scan())
        await started.wait()
        # durable BEFORE the fetch could be cancelled
        raw = json.loads(open(claims_path(inbox_cfg)).read())
        assert mint in raw.get("items", raw)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())

    # a fresh process (restart) still owes the nomination
    reloaded = Scanner(inbox_cfg, rpc=object())
    assert reloaded.discovery_work.get(mint) is not None
    assert reloaded._claims_by_source == {"x-wave": 1}


# --------------------------------------------- 1E admission on the store ----

def enforced(cfg):
    cfg._d["discovery"]["fairness_enabled"] = True
    return cfg


def test_armed_source_capped_one_shot_is_parked_not_destroyed(
        inbox_cfg, monkeypatch):
    """FIX-5 on the store: the capped durable one-shot parks (durable on
    disk, exempt from examination) and re-admits as the source drains."""
    enforced(inbox_cfg)
    inbox_cfg._d["discovery"]["source_claim_max"] = 1
    first = _mint("park-first")
    second = _mint("park-second")
    resolved = []

    async def pairs(mints):
        resolved.append(sorted(mints))
        return {m: market_row(m) for m in mints}

    audit = AuditSpy()
    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs, audit)
    queue = [[first, second], []]
    scanner.x_wave = lambda: queue.pop(0) if queue else []

    run(scanner.scan())

    # first admitted+acked; second parked, untouched by Dex
    assert resolved[0] == [first]
    parked_work = scanner.discovery_work.get(second)
    assert parked_work is not None and parked_work.parked
    park_rows = [row for row in audit.rows
                 if row.get("mint") == second and row["decision"] == "defer"]
    assert park_rows and park_rows[0]["reason"] == "source-cap-park"
    # durable: the park survives a restart
    assert DiscoveryWorkStore(
        claims_path(inbox_cfg), max_items=100).get(second).parked

    run(scanner.scan())          # the cap drained (first acked): re-admit
    assert resolved[1] == [second]
    admits = [row for row in audit.rows
              if row.get("mint") == second and row["decision"] == "admit"]
    assert admits and admits[0]["reason"] == "source-cap-drained"
    assert scanner.discovery_work.snapshot() == {}


def test_armed_source_capped_reconstructible_still_refuses_outright(
        inbox_cfg, monkeypatch):
    enforced(inbox_cfg)
    inbox_cfg._d["discovery"]["source_claim_max"] = 1

    async def pairs(mints):
        return {m: market_row(m) for m in mints}

    audit = AuditSpy()
    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs, audit)
    kept = _mint("recon-kept")
    refused = _mint("recon-refused")
    # reconstructible sources reach admission through the v2 hot feed
    scanner.v2hot.mints = lambda: {}
    scanner._claims_by_source["v2:watch"] = 1     # cap already consumed
    verdict = scanner._admit_new_claim(refused, "v2:watch", time.time())

    assert verdict == "refuse"
    rows = [row for row in audit.rows if row.get("mint") == refused]
    assert rows and rows[0]["reason"] == "source-cap"
    del kept


def test_armed_full_registry_sheds_oldest_reconstructible_for_a_durable(
        inbox_cfg, monkeypatch):
    """Durable displacement acts on the store: shed is durable, audited,
    counted as LOST — and never touches another durable."""
    enforced(inbox_cfg)
    inbox_cfg._d["discovery"]["work_limit"] = 3
    inbox_cfg._d["discovery"]["reconstructible_reserve"] = 1

    async def pairs(_mints):
        return {}

    audit = AuditSpy()
    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs, audit)
    from memehound.discovery_work import DiscoveryNomination

    def nominate(mint, source, at):
        scanner.discovery_work._receipt_clock = lambda: at
        scanner.discovery_work.nominate(DiscoveryNomination(
            mint=mint, source=source, source_at=at, received_at=at,
            kind="candidate"))

    old_list = _mint("shed-old-list")
    new_list = _mint("shed-new-list")
    durable_row = _mint("shed-durable")
    nominate(old_list, "gecko-new", 100.0)
    nominate(new_list, "gmgn-trending-1m", 200.0)
    nominate(durable_row, "x-wave", 300.0)
    scanner._claims_by_source = {"gecko-new": 1, "gmgn-trending-1m": 1,
                                 "x-wave": 1}

    incoming = _mint("shed-incoming")
    verdict = scanner._admit_new_claim(incoming, "ag-alert", 400.0)

    assert verdict == "admit"
    assert scanner.discovery_work.get(old_list) is None      # oldest shed
    assert scanner.discovery_work.get(new_list) is not None  # reserve floor
    assert scanner.discovery_work.get(durable_row) is not None
    shed_rows = [row for row in audit.rows
                 if row.get("mint") == old_list and row["decision"] == "shed"]
    assert shed_rows and shed_rows[0]["reason"] == "durable-displacement"
    assert shed_rows[0]["evidence"]["displaced_by"] == incoming
    health = scanner.discovery_work.health(now=400.0)
    assert health["shed_total"] == 1 and health["lost_total"] == 1


def test_armed_durable_reserve_refuses_reconstructible_at_ceiling(
        inbox_cfg, monkeypatch):
    enforced(inbox_cfg)
    inbox_cfg._d["discovery"]["work_limit"] = 4
    inbox_cfg._d["discovery"]["durable_reserve"] = 2

    async def pairs(_mints):
        return {}

    audit = AuditSpy()
    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs, audit)
    from memehound.discovery_work import DiscoveryNomination
    filler = _mint("reserve-filler")
    scanner.discovery_work.nominate(DiscoveryNomination(
        mint=filler, source="x-wave", source_at=1.0, received_at=1.0,
        kind="social"))
    scanner.discovery_work.nominate(DiscoveryNomination(
        mint=_mint("reserve-filler-2"), source="ag-alert", source_at=1.0,
        received_at=1.0, kind="curated"))

    refused = _mint("reserve-refused")
    verdict = scanner._admit_new_claim(refused, "v2:watch", 2.0)

    assert verdict == "refuse"
    rows = [row for row in audit.rows if row.get("mint") == refused]
    assert rows and rows[0]["reason"] == "durable-reserve"
    # a durable one-shot still has room
    assert scanner._admit_new_claim(_mint("reserve-durable"), "x-wave",
                                    2.0) == "admit"


def test_armed_invalid_mint_is_a_terminal_audited_drop(
        inbox_cfg, monkeypatch):
    async def pairs(mints):
        return {m: market_row(m) for m in mints}

    audit = AuditSpy()
    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs, audit)
    scanner.launch_recheck = lambda: ["", None, "not-base58!"]

    found = run(scanner._discover())

    assert found == {}
    assert scanner.discovery_work.snapshot() == {}
    drops = [row for row in audit.rows if row["decision"] == "drop"]
    assert drops and drops[0]["reason"] == "invalid-mint"


def test_armed_callback_drain_persists_in_one_atomic_rewrite(
        inbox_cfg, monkeypatch):
    async def pairs(_mints):
        return {}

    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs)
    scanner.launch_recheck = lambda: [_mint("batch-launch")]
    scanner.x_wave = lambda: [_mint("batch-wave")]
    scanner.x_first = lambda: [_mint("batch-first")]
    scanner.ag_nominate = lambda: [_mint("batch-ag")]
    scanner.foreign_births = lambda: [(_mint("batch-foreign"), "bonk")]
    scanner.recovered_nominations = lambda: [
        (_mint("batch-recovered"), "pumpportal-backfill:migration")]
    writes = []
    write_items = scanner.discovery_work._write_items

    def counted(items, totals=None):
        writes.append(tuple(items))
        return write_items(items, totals)

    monkeypatch.setattr(scanner.discovery_work, "_write_items", counted)

    run(scanner._discover())

    assert len(writes) == 1
    assert scanner.discovery_work.pending_count == 6
    work = scanner.discovery_work.get(_mint("batch-recovered"))
    assert work.kinds == frozenset({"recovery"})
    assert work.candidate_sources == frozenset(
        {"pumpportal-backfill:migration"})


def test_armed_save_failure_keeps_the_obligation_and_retries(
        inbox_cfg, monkeypatch):
    mint = _mint("save-failure")
    calls = {"fail": True}
    real_replace = scanner_module.os.replace

    def flaky_replace(src, dst):
        if calls["fail"] and str(dst).endswith("discovery-claims.json"):
            raise OSError("disk full")
        return real_replace(src, dst)

    async def pairs(_mints):
        return {}

    scanner = offline_scanner(inbox_cfg, monkeypatch, pairs)
    monkeypatch.setattr(scanner_module.os, "replace", flaky_replace)
    monkeypatch.setattr("memehound.discovery_work.os.replace", flaky_replace)
    scanner.x_wave = lambda: [mint]

    run(scanner._discover())        # save fails; scan survives

    assert scanner.discovery_work.get(mint) is not None   # obligation kept
    assert scanner.discovery_work.mutation_locked

    calls["fail"] = False
    run(scanner._discover())        # the next pass flushes the dirty state

    assert not scanner.discovery_work.mutation_locked
    raw = json.loads(open(claims_path(inbox_cfg)).read())
    assert mint in raw["items"]


# ------------------------------------------------------------- flag off -----

def test_flag_off_keeps_the_legacy_registry_and_v1_file(cfg, monkeypatch):
    """Byte-identity outside the flag: no store, v1 schema on disk, the
    legacy dict drives everything (its own 29-test suite pins behavior)."""
    import os

    async def pairs(mints):
        return {}

    os.makedirs(cfg.data_dir, exist_ok=True)
    scanner = offline_scanner(cfg, monkeypatch, pairs)
    assert scanner.discovery_work is None
    scanner.x_wave = lambda: ["LEGACY-ANYTEXT"]     # legacy accepts any text

    run(scanner.scan())

    raw = json.loads(open(claims_path(cfg)).read())
    assert "version" not in raw
    assert raw["LEGACY-ANYTEXT"]["sources"] == ["x-wave"]
