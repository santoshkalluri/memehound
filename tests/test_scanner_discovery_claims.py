"""Retry and freshness contracts at the destructive-discovery boundary."""
import asyncio
import json
import os
import time

import pytest

from memehound import scanner as scanner_module
from memehound.audit import radar_gate
from memehound.models import Token
from memehound.scanner import PRUNE_AFTER_S, Scanner


class AuditSpy:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


def run(coro):
    return asyncio.run(coro)


def scanner_with_offline_sources(cfg, monkeypatch, pairs, audit=None):
    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    cfg._d["enrich_top_n"] = 0
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", pairs)
    return Scanner(cfg, rpc=object(), audit=audit)


def market_row(mint):
    return {
        "symbol": mint,
        "price_usd": 1.0,
        "liquidity_usd": 50_000.0,
        "vol_m5": 5_000.0,
        "vol_h1": 20_000.0,
        "pair_created_ms": int((time.time() - 300) * 1000),
        "pair_address": f"PAIR-{mint}",
        "dex": "test",
    }


def test_empty_pair_response_does_not_refresh_retained_market_fields(
        cfg, monkeypatch):
    async def profiles():
        return ["STALE"]

    async def pairs(_mints):
        return {}

    audit = AuditSpy()
    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs, audit)
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profiles)
    cfg.radar._d["max_stale_s"] = 60
    old_seen = time.time() - 120
    stale = Token(
        mint="STALE", symbol="STALE", price_usd=0.7,
        liquidity_usd=60_000, fdv=700_000, vol_m5=5_000,
        vol_h1=30_000, buys_m5=20, sells_m5=5, chg_m5=5.0,
        pair_created_ms=int((time.time() - 300) * 1000),
        pair_address="PAIR-STALE", dex="test",
    )
    stale.seen_at = old_seen
    stale._pair_market_seen_at = old_seen
    scanner.tokens[stale.mint] = stale

    run(scanner.scan())

    assert scanner.tokens[stale.mint].seen_at == old_seen
    passed, reasons = radar_gate(scanner.tokens[stale.mint], cfg)
    assert not passed and "stale-market" in reasons
    rows = [row for row in audit.rows if row.get("mint") == stale.mint]
    assert rows[-1]["reason"] == "stale-market"
    assert rows[-1]["evidence"]["market_age_s"] >= 60


def test_metadata_only_gmgn_row_does_not_refresh_retained_market(
        cfg, monkeypatch):
    async def gmgn(_cfg):
        return {"GMGN-META": {
            "_sources": {"gmgn-trending-1h"},
            "symbol": "?", "pair_created_ms": 0,
            "gmgn_rank": 1, "chg_m5": 0.0, "chg_h1": 0.0,
        }}

    async def pairs(_mints):
        return {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", gmgn)
    old_seen = time.time() - 600
    incumbent = Token(
        mint="GMGN-META", price_usd=1.0, liquidity_usd=50_000,
        pair_address="DEX-REAL", dex="raydium", seen_at=old_seen,
    )
    incumbent._pair_market_seen_at = old_seen
    scanner.tokens[incumbent.mint] = incumbent

    run(scanner.scan())

    assert scanner.tokens[incumbent.mint].seen_at == old_seen


def test_gmgn_cannot_replace_a_trusted_pair_before_canonical_dex_refresh(
        cfg, monkeypatch):
    async def gmgn(_cfg):
        return {"PAIR-GUARD": {
            "_sources": {"gmgn-hot"},
            "pair_address": "GMGN-BAD", "dex": "unknown",
            "price_usd": 100.0, "liquidity_usd": 1_000_000.0,
            "vol_h24": 99_999_999.0, "buys_m5": 500,
            "sells_m5": 1, "buys_h1": 700, "sells_h1": 2,
            "gmgn_rank": 1,
        }}

    async def pairs(_mints):
        return {"PAIR-GUARD": {
            "pair_address": "DEX-REAL", "dex": "raydium",
            "price_usd": 1.0, "liquidity_usd": 50_000.0,
        }}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", gmgn)
    old_seen = time.time() - 600
    incumbent = Token(
        mint="PAIR-GUARD", pair_address="DEX-REAL", dex="raydium",
        price_usd=1.0, liquidity_usd=50_000.0, seen_at=old_seen,
    )
    incumbent._pair_market_seen_at = old_seen
    scanner.tokens[incumbent.mint] = incumbent

    run(scanner.scan())

    token = scanner.tokens[incumbent.mint]
    assert token.pair_address == "DEX-REAL"
    assert token.price_usd == 1.0
    assert token.liquidity_usd == 50_000.0
    assert token.vol_h24 == 0.0
    assert token.buys_m5 == 0
    assert token.sells_m5 == 0
    assert token.buys_h1 == 0
    assert token.sells_h1 == 0
    assert token.seen_at > old_seen


def test_null_only_pair_row_does_not_ack_claim_or_refresh_market(
        cfg, monkeypatch):
    requests = []
    queue = ["NULLROW"]

    async def pairs(mints):
        requests.append(list(mints))
        if len(requests) == 1:
            return {"NULLROW": {"price_usd": None, "pair_address": ""}}
        return {"NULLROW": market_row("NULLROW")}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    run(scanner.scan())
    first = scanner.tokens["NULLROW"]
    assert first.seen_at == 0
    assert "NULLROW" in scanner._discovery_claims

    run(scanner.scan())
    assert requests == [["NULLROW"], ["NULLROW"]]
    assert "NULLROW" not in scanner._discovery_claims


def test_all_destructive_nominations_retry_empty_then_ack_market_row(
        cfg, monkeypatch):
    requests = []
    attempt = 0

    async def pairs(mints):
        nonlocal attempt
        attempt += 1
        requests.append(list(mints))
        if attempt == 1:
            return {}
        return {mint: market_row(mint) for mint in mints}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    queues = {
        "launch": ["LAUNCH"], "wave": ["WAVE"],
        "first": ["XFIRST"], "ag": ["AG"],
        "foreign": [("FOREIGN", "bonk")],
    }

    def drain(name):
        out, queues[name] = queues[name], []
        return out

    scanner.launch_recheck = lambda: drain("launch")
    scanner.x_wave = lambda: drain("wave")
    scanner.x_first = lambda: drain("first")
    scanner.ag_nominate = lambda: drain("ag")
    scanner.foreign_births = lambda: drain("foreign")

    async def scenario():
        await scanner.scan()
        await scanner.scan()
        await scanner.scan()

    run(scenario())

    expected = {"LAUNCH", "WAVE", "XFIRST", "AG", "FOREIGN"}
    assert set(requests[0]) == expected
    assert set(requests[1]) == expected
    assert requests[2] == []


def test_rejected_pair_switch_is_terminal_for_discovery_claim(
        cfg, monkeypatch):
    requests = []
    queue = ["DUSTSWITCH"]

    async def pairs(mints):
        requests.append(list(mints))
        return {
            mint: {
                "price_usd": 100.0, "liquidity_usd": 100.0,
                "pair_address": "DUST-PAIR", "dex": "test",
            }
            for mint in mints
        }

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    incumbent = Token(
        mint="DUSTSWITCH", price_usd=1.0, liquidity_usd=50_000.0,
        pair_address="REAL-PAIR", dex="test",
    )
    incumbent.seen_at = time.time() - 120
    incumbent._pair_market_seen_at = incumbent.seen_at
    scanner.tokens[incumbent.mint] = incumbent

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.x_wave = drain
    run(scanner.scan())
    run(scanner.scan())

    assert requests == [["DUSTSWITCH"], []]
    assert scanner.tokens[incumbent.mint].pair_address == "REAL-PAIR"
    assert scanner.tokens[incumbent.mint].seen_at == incumbent.seen_at


def test_persistent_discovery_sources_do_not_create_retry_claims(
        cfg, monkeypatch):
    requests = []
    profiles = [["PERSISTENT"], []]

    async def profile_mints():
        return profiles.pop(0)

    async def pairs(mints):
        requests.append(list(mints))
        return {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", profile_mints)

    run(scanner.scan())
    run(scanner.scan())

    assert requests == [["PERSISTENT"], []]


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_destructive_claim_survives_pair_fetch_error_or_cancellation(
        cfg, monkeypatch, failure):
    requests = []
    queue = ["RETRY"]

    async def pairs(mints):
        requests.append(list(mints))
        if len(requests) == 1:
            raise failure("pair fetch interrupted")
        return {mint: market_row(mint) for mint in mints}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain

    async def scenario():
        with pytest.raises(failure):
            await scanner.scan()
        await scanner.scan()
        await scanner.scan()

    run(scenario())

    assert requests == [["RETRY"], ["RETRY"], []]


def test_malformed_destructive_nominations_are_terminal(cfg, monkeypatch):
    requests = []

    async def pairs(mints):
        requests.append(list(mints))
        return {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    scanner.launch_recheck = lambda: ["", None]
    scanner.foreign_births = lambda: [("", "bonk"), (None, "moonshot")]

    run(scanner.scan())

    assert requests == [[]]


def test_discovery_claims_expire_on_registry_lifecycle(cfg, monkeypatch):
    requests = []
    queue = ["AGED"]
    clock = [1_700_000_000.0]
    audit = AuditSpy()
    monkeypatch.setattr(scanner_module.time, "time", lambda: clock[0])

    async def pairs(mints):
        requests.append(list(mints))
        return {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs, audit)

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    run(scanner.scan())
    clock[0] += PRUNE_AFTER_S + 1
    run(scanner.scan())

    assert requests == [["AGED"], []]
    expired = [row for row in audit.rows
               if row.get("action") == "discovery-claim"
               and row.get("decision") == "expire"]
    assert expired and expired[-1]["mint"] == "AGED"


def test_discovery_claim_registry_is_bounded(cfg, monkeypatch):
    requests = []
    monkeypatch.setattr(scanner_module, "DISCOVERY_CLAIM_MAX", 2,
                        raising=False)

    async def pairs(mints):
        requests.append(list(mints))
        return {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    queue = ["ONE", "TWO", "THREE"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    run(scanner.scan())
    run(scanner.scan())

    assert requests == [["ONE", "TWO"], ["ONE", "TWO"]]


def test_discovery_claim_survives_scanner_restart(cfg, monkeypatch, tmp_path):
    cfg._d["data_dir"] = str(tmp_path)
    requests = []
    queue = ["RESTART-CLAIM"]

    async def pairs(mints):
        requests.append(list(mints))
        if len(requests) == 1:
            return {}
        return {mint: market_row(mint) for mint in mints}

    first = scanner_with_offline_sources(cfg, monkeypatch, pairs)

    def drain():
        out, queue[:] = list(queue), []
        return out

    first.launch_recheck = drain
    run(first.scan())

    second = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    run(second.scan())
    run(second.scan())

    assert requests == [["RESTART-CLAIM"], ["RESTART-CLAIM"], []]


def test_one_corrupt_claim_row_does_not_hide_later_valid_rows(
        cfg, monkeypatch, tmp_path):
    cfg._d["data_dir"] = str(tmp_path)
    now = time.time()
    (tmp_path / scanner_module.DISCOVERY_CLAIMS_FILE).write_text(json.dumps({
        "GOOD-BEFORE": {"sources": ["x-wave"], "claimed_at": now},
        "BROKEN": 7,
        "GOOD-AFTER": {"sources": ["ag-alert"], "claimed_at": now},
    }))

    async def pairs(_mints):
        return {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)

    assert set(scanner._discovery_claims) == {"GOOD-BEFORE", "GOOD-AFTER"}


def test_ack_carries_examination_and_rejection_evidence(cfg, monkeypatch):
    """Category 1C: an acknowledgement is a claim about an examination, so
    the audit row must say what the examination concluded — a clean apply
    and a definitively rejected pair downgrade are different receipts."""
    audit = AuditSpy()
    responses = [
        {"DOWNGRADE": {  # examined, definitively rejected: dust switch
            "pair_address": "DUST-PAIR", "dex": "test",
            "price_usd": 100.0, "liquidity_usd": 100.0}},
        {"CLEANAPPLY": market_row("CLEANAPPLY")},
    ]

    async def pairs(mints):
        return responses.pop(0) if mints else {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs, audit)
    incumbent = Token(
        mint="DOWNGRADE", price_usd=1.0, liquidity_usd=50_000.0,
        pair_address="REAL-PAIR", dex="test",
    )
    incumbent.seen_at = time.time() - 120
    incumbent._pair_market_seen_at = incumbent.seen_at
    scanner.tokens[incumbent.mint] = incumbent
    queues = [["DOWNGRADE"], ["CLEANAPPLY"]]

    def drain():
        out = queues.pop(0) if queues else []
        return out

    scanner.x_wave = drain
    run(scanner.scan())
    run(scanner.scan())

    acks = {row["mint"]: row for row in audit.rows
            if row.get("action") == "discovery-claim"
            and row.get("decision") == "ack"}
    assert acks["DOWNGRADE"]["evidence"]["market_applied"] is False
    assert acks["DOWNGRADE"]["evidence"]["rejected"] == \
        "rejected-pair-downgrade"
    assert acks["CLEANAPPLY"]["evidence"]["market_applied"] is True
    assert "rejected" not in acks["CLEANAPPLY"]["evidence"]


def test_newer_nomination_in_flight_is_retained_over_older_examination(
        cfg, monkeypatch):
    """Compare-before-transition: if a newer nomination lands while the
    provider request is in flight, the newer row survives even though the
    older examination completed — and is acknowledged only by ITS OWN
    later examination."""
    audit = AuditSpy()
    scanner_box = {}

    async def pairs(mints):
        if mints and "RACE" in scanner_box.get("inflight", ()):
            # a fresh one-shot nomination arrives mid-request (a later
            # claimed_at than the row the examination started from)
            scanner_box["scanner"]._discovery_claims["RACE"] = {
                "sources": {"x-first"},
                "claimed_at": time.time() + 5,
            }
            scanner_box["scanner"]._claims_dirty = True
            scanner_box["inflight"] = ()
        return {mint: market_row(mint) for mint in mints}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs, audit)
    scanner_box["scanner"] = scanner
    scanner_box["inflight"] = ("RACE",)
    queue = ["RACE"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    run(scanner.scan())

    assert "RACE" in scanner._discovery_claims
    assert scanner._discovery_claims["RACE"]["sources"] == {"x-first"}
    retained = [row for row in audit.rows
                if row.get("action") == "discovery-claim"
                and row.get("decision") == "retain"]
    assert retained and retained[-1]["mint"] == "RACE"
    assert retained[-1]["reason"] == "newer-nomination"

    run(scanner.scan())
    assert "RACE" not in scanner._discovery_claims


def test_cancellation_after_market_row_before_durable_ack_replays(
        cfg, monkeypatch, tmp_path):
    """Cancellation after a durable response but before the acknowledgement
    persists: the claims file still holds the nomination, and a restarted
    scanner replays the examination safely."""
    cfg._d["data_dir"] = str(tmp_path)
    requests = []

    class CancelOnAck(AuditSpy):
        armed = True

        def write(self, stage, action, **fields):
            if (self.armed and action == "discovery-claim"
                    and fields.get("decision") == "ack"):
                self.armed = False
                raise asyncio.CancelledError("shutdown mid-ack")
            super().write(stage, action, **fields)

    audit = CancelOnAck()

    async def pairs(mints):
        requests.append(list(mints))
        return {mint: market_row(mint) for mint in mints}

    first = scanner_with_offline_sources(cfg, monkeypatch, pairs, audit)
    queue = ["MIDACK"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    first.launch_recheck = drain

    async def interrupted():
        with pytest.raises(asyncio.CancelledError):
            await first.scan()

    run(interrupted())
    claims_path = tmp_path / scanner_module.DISCOVERY_CLAIMS_FILE
    assert "MIDACK" in json.loads(claims_path.read_text())

    second = scanner_with_offline_sources(cfg, monkeypatch, pairs,
                                          AuditSpy())
    run(second.scan())
    run(second.scan())
    assert requests == [["MIDACK"], ["MIDACK"], []]
    assert "MIDACK" not in json.loads(claims_path.read_text())


def test_claim_save_failure_keeps_the_old_canonical_obligation(
        cfg, monkeypatch, tmp_path):
    """A work-store save failure never clobbers the durable file: the old
    canonical obligation remains on disk, the dirty flag survives, and the
    next healthy save persists the acknowledgement."""
    cfg._d["data_dir"] = str(tmp_path)
    real_replace = os.replace
    broken = {"on": False}

    def flaky_replace(src, dst):
        if broken["on"] and str(dst).endswith(
                scanner_module.DISCOVERY_CLAIMS_FILE):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(scanner_module.os, "replace", flaky_replace)

    responses = [{}, {"OBLIGE": market_row("OBLIGE")}, {}]

    async def pairs(mints):
        return responses.pop(0) if mints or responses else {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    queue = ["OBLIGE"]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain
    run(scanner.scan())                       # claim created and persisted
    claims_path = tmp_path / scanner_module.DISCOVERY_CLAIMS_FILE
    assert "OBLIGE" in json.loads(claims_path.read_text())

    broken["on"] = True
    run(scanner.scan())                       # acked in memory, save fails
    assert "OBLIGE" not in scanner._discovery_claims
    assert "OBLIGE" in json.loads(claims_path.read_text())   # old truth kept
    assert scanner._claims_dirty is True

    broken["on"] = False
    run(scanner.scan())                       # healthy save persists the ack
    assert "OBLIGE" not in json.loads(claims_path.read_text())


def test_transaction_bucket_merge_policy_is_deliberate():
    """One documented policy for missing/zero canonical transaction buckets,
    never accidental dict merge order (category 1C):

    - a SAME-pair zero volume/liquidity IS the rug signal and overwrites
      (except curve-phase liquidity, whose zero means "no pool to read");
    - a DIFFERENT/absent-pair row's zero buckets are "no data" and preserve
      the incumbent values;
    - change fields always overwrite (zero is a real reading);
    - market_cap_usd always overwrites (virtual-curve zeroing).
    """
    from memehound.scanner import merge_pair_fields

    same = Token(mint="SAME", pair_address="P1", dex="raydium",
                 price_usd=1.0, liquidity_usd=40_000.0, vol_m5=5_000.0,
                 buys_m5=30, sells_m5=10, chg_m5=9.0, market_cap_usd=1e6)
    assert merge_pair_fields(same, {
        "pair_address": "P1", "dex": "raydium", "price_usd": 0.9,
        "liquidity_usd": 0.0, "vol_m5": 0.0, "buys_m5": 0, "sells_m5": 0,
        "chg_m5": 0.0, "market_cap_usd": 0.0,
    })
    assert same.liquidity_usd == 0.0        # same-pair zero = drained
    assert same.vol_m5 == 0.0
    assert same.chg_m5 == 0.0
    assert same.market_cap_usd == 0.0
    assert same.buys_m5 == 30               # zero counts stay "no data"
    assert same.sells_m5 == 10

    curve = Token(mint="CURVE", pair_address="P2", dex="pumpfun",
                  liquidity_usd=8_000.0)
    assert merge_pair_fields(curve, {
        "pair_address": "P2", "dex": "pumpfun", "price_usd": 0.001,
        "liquidity_usd": 0.0,
    })
    assert curve.liquidity_usd == 8_000.0   # curve zero = unknown, not rug

    other = Token(mint="OTHER", pair_address="P3", dex="raydium",
                  price_usd=1.0, liquidity_usd=40_000.0, vol_m5=5_000.0,
                  vol_h1=20_000.0, buys_m5=30)
    assert merge_pair_fields(other, {
        "price_usd": 1.1, "vol_m5": 0.0, "vol_h1": 0.0, "buys_m5": 0,
    }, protect_downgrade=False)
    assert other.price_usd == 1.1
    assert other.vol_m5 == 5_000.0          # absent-pair zeros preserve
    assert other.vol_h1 == 20_000.0
    assert other.buys_m5 == 30


def test_gecko_double_listing_prefers_the_trending_row(cfg, monkeypatch):
    """A mint on BOTH gecko pages resolves by one documented rule: the
    trending row's fields win (it is merged last), and the earlier
    new-pools sighting keeps the source label."""
    async def gecko(kind="new_pools"):
        if kind == "new_pools":
            return {"BOTH": {
                "pair_address": "POOL-NEW", "dex": "gecko",
                "price_usd": 1.0, "liquidity_usd": 10_000.0}}
        return {"BOTH": {
            "pair_address": "POOL-TREND", "dex": "gecko",
            "price_usd": 2.0, "liquidity_usd": 12_000.0}}

    async def pairs(_mints):
        return {}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", gecko)

    run(scanner.scan())

    tok = scanner.tokens["BOTH"]
    assert tok.pair_address == "POOL-TREND"
    assert tok.price_usd == 2.0
    assert "gecko-new" in tok.sources


def test_pair_resolution_timeout_preserves_claim_and_scan_budget(
        cfg, monkeypatch):
    requests = []
    queue = ["TIMEOUT"]
    audit = AuditSpy()
    monkeypatch.setattr(scanner_module, "PAIR_RESOLUTION_TIMEOUT_S", 0.01,
                        raising=False)

    async def pairs(mints):
        requests.append(list(mints))
        if len(requests) == 1:
            await asyncio.sleep(0.05)
            return {}
        return {mint: market_row(mint) for mint in mints}

    scanner = scanner_with_offline_sources(cfg, monkeypatch, pairs, audit)

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner.launch_recheck = drain

    started = time.monotonic()
    run(scanner.scan())
    elapsed = time.monotonic() - started
    run(scanner.scan())
    run(scanner.scan())

    assert elapsed < 0.04
    assert requests == [["TIMEOUT"], ["TIMEOUT"], []]
    timed_out = [row for row in audit.rows
                 if row.get("action") == "pair-resolution"
                 and row.get("reason") == "timeout"]
    assert timed_out and timed_out[-1]["evidence"]["timeout_s"] == 0.01
