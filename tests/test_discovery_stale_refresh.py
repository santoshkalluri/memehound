"""Incremental refresh of trusted pairs that are about to go stale (1B:
"fetch market data incrementally").

Since the source-aware clocks landed, a token that lives only on the GMGN
lists (300s clock) or the v2 hot tier is Dex-re-resolved only when its
clock fires, while ``radar.max_stale_s`` is 180s: measured 2026-09-01,
1,264 distinct gmgn/v2-only mints flipped ``stale-market`` in 24h with
market_age p50 220s. Behind ``discovery.refresh_stale_pairs`` the
incremental epoch re-resolves, oldest-first and bounded, the registry
tokens that hold a trusted pair, are past 0.6 x max_stale_s, would be
radar candidates but for freshness, and were not already served this
epoch. No gate, score or cadence moves.
"""
import asyncio
import hashlib
import math
import time

import pytest

from memehound import config
from memehound import scanner as scanner_module
from memehound import sources as source_module
from memehound.audit import market_data_stale
from memehound.discovery_contract import MarketObservation, SourceOutcome, \
    SourceResult
from memehound.discovery_work import DiscoveryNomination
from memehound.models import Token
from memehound.scanner import IncrementalResult, Scanner, \
    apply_market_observation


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


def dex_row(mint, *, liquidity=50_000.0, vol_m5=5_000.0, price=1.0):
    return {
        "price_usd": price, "liquidity_usd": liquidity, "vol_m5": vol_m5,
        "vol_h1": 20_000.0, "pair_address": _mint(f"pair-{mint}"),
        "dex": "raydium",
        "pair_created_ms": int((time.time() - 600.0) * 1000),
    }


@pytest.fixture
def armed_cfg(cfg):
    cfg._d["discovery"]["inbox_enabled"] = True
    cfg._d["discovery"]["wake_enabled"] = True
    cfg._d["discovery"]["refresh_stale_pairs"] = True
    cfg._d["enrich_top_n"] = 0
    return cfg


def offline_scanner(cfg, monkeypatch, pairs, audit=None):
    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    monkeypatch.setattr(scanner_module.S, "dex_profile_mints", empty_list)
    monkeypatch.setattr(scanner_module.S, "dex_boosted_mints", empty_dict)
    monkeypatch.setattr(scanner_module.S, "gecko_pools", empty_dict)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_tokens", empty_dict)
    monkeypatch.setattr(scanner_module.S, "dex_token_pairs", pairs)
    return Scanner(cfg, rpc=object(), audit=audit or AuditSpy())


def seed_trusted(scanner, mint, *, seen_at, sources=("gmgn-trending-5m",),
                 **row_kw):
    """A registry token holding a trusted Dex pair stamped at ``seen_at``
    whose only discovery sources are GMGN/v2 lists."""
    tok = Token(mint=mint)
    tok.sources |= set(sources)
    result = apply_market_observation(tok, MarketObservation.build(
        source="dex-pairs", received_at=seen_at,
        fields=dex_row(mint, **row_kw)), now=seen_at)
    assert result.market_applied and tok._pair_market_seen_at == seen_at
    tok.seen_at = seen_at
    scanner.tokens[mint] = tok
    return tok


def _counting_pairs(answer=dex_row):
    requested = []

    async def pairs(mints):
        requested.append(tuple(mints))
        return {mint: answer(mint) for mint in mints}

    return pairs, requested


# --------------------------------------------------------------- the gap ---

def test_gmgn_only_token_at_130s_is_refreshed_before_it_goes_stale(
        armed_cfg, monkeypatch):
    mint = _mint("gmgn-only")
    pairs, requested = _counting_pairs()
    audit = AuditSpy()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, audit)
    seen_at = 1_000.0
    tok = seed_trusted(scanner, mint, seen_at=seen_at)
    now = seen_at + 130.0
    assert not market_data_stale(tok, armed_cfg, now)      # not yet stale

    result = run(scanner.resolve_pending(now=now, limit=20))

    assert requested == [(mint,)]
    assert result.refreshed == (mint,)
    assert result.examined == (mint,)
    assert result.attempted == () and result.acknowledged == ()
    assert tok._pair_market_seen_at > seen_at
    assert tok.seen_at == tok._pair_market_seen_at
    assert not market_data_stale(tok, armed_cfg, now + 100.0)
    refresh_rows = [row for row in audit.rows
                    if row["action"] == "pair-refresh"]
    assert len(refresh_rows) == 1
    assert refresh_rows[0]["evidence"]["mints"] == 1
    assert refresh_rows[0]["evidence"]["hits"] == 1


def test_token_under_the_window_is_left_alone(armed_cfg, monkeypatch):
    mint = _mint("fresh-enough")
    pairs, requested = _counting_pairs()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs)
    seed_trusted(scanner, mint, seen_at=1_000.0)
    result = run(scanner.resolve_pending(now=1_100.0, limit=20))  # 100s
    assert requested == [] and result == IncrementalResult()


def test_flag_off_never_refreshes(armed_cfg, monkeypatch):
    armed_cfg._d["discovery"]["refresh_stale_pairs"] = False
    mint = _mint("dark")
    pairs, requested = _counting_pairs()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs)
    assert scanner.refresh_stale_pairs is False
    tok = seed_trusted(scanner, mint, seen_at=1_000.0)
    result = run(scanner.resolve_pending(now=1_170.0, limit=20))
    assert requested == [] and result == IncrementalResult()
    assert tok._pair_market_seen_at == 1_000.0


def test_flag_off_never_refreshes_even_when_the_inbox_batch_runs(
        armed_cfg, monkeypatch):
    """Both exits of resolve_pending stay dark: with a due claim in the
    batch the epoch does its inbox work and nothing more."""
    armed_cfg._d["discovery"]["refresh_stale_pairs"] = False
    claimed = _mint("claimed-dark")
    stale = _mint("stale-dark")
    pairs, requested = _counting_pairs()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs)
    tok = seed_trusted(scanner, stale, seen_at=1_000.0)
    scanner.discovery_work._receipt_clock = lambda: 1_170.0
    scanner.discovery_work.nominate(DiscoveryNomination(
        mint=claimed, source="x-wave", source_at=1_170.0,
        received_at=1_170.0, kind="social"))
    result = run(scanner.resolve_pending(now=1_170.0, limit=20))
    assert requested == [(claimed,)]
    assert result.attempted == (claimed,) and result.refreshed == ()
    assert tok._pair_market_seen_at == 1_000.0


def test_untrusted_or_gate_failing_tokens_are_not_refreshed(
        armed_cfg, monkeypatch):
    """Only tokens that would be radar candidates but for freshness earn
    a refresh: a GMGN-only token with no trusted pair has nothing to
    re-resolve, and a thin token stays thin whatever its freshness."""
    pairs, requested = _counting_pairs()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs)
    thin = _mint("thin")
    seed_trusted(scanner, thin, seen_at=1_000.0, liquidity=100.0)
    untrusted = _mint("untrusted")
    tok = Token(mint=untrusted)
    tok.sources.add("gmgn-trending-5m")
    tok.liquidity_usd, tok.vol_m5, tok.seen_at = 50_000.0, 5_000.0, 1_000.0
    scanner.tokens[untrusted] = tok
    result = run(scanner.resolve_pending(now=1_150.0, limit=20))
    assert requested == [] and result == IncrementalResult()


# ------------------------------------------------------------- the bound ---

def test_bound_holds_oldest_first_and_dex_batches_stay_ceil_bound_over_20(
        armed_cfg, monkeypatch):
    armed_cfg._d["discovery"]["refresh_stale_per_epoch"] = 25
    urls = []

    async def get_json(url, **_kw):
        urls.append(url)
        batch = url.rsplit("/", 1)[1].split(",")
        return {"pairs": [{
            "chainId": "solana", "baseToken": {"address": mint,
                                               "symbol": "T", "name": "T"},
            "pairAddress": _mint(f"pair-{mint}"), "dexId": "raydium",
            "priceUsd": "1.0", "liquidity": {"usd": 50_000.0},
            "volume": {"m5": 5_000.0, "h1": 20_000.0, "h24": 100_000.0},
            "txns": {"m5": {"buys": 10, "sells": 5}},
            "pairCreatedAt": int((time.time() - 600.0) * 1000),
        } for mint in batch]}

    monkeypatch.setattr(source_module.HTTP, "get_json", get_json)
    scanner = offline_scanner(armed_cfg, monkeypatch,
                              source_module.dex_token_pairs)
    mints = [_mint(f"many-{index}") for index in range(40)]
    for index, mint in enumerate(mints):
        # older stamps for lower indexes: index 0 is the stalest
        seed_trusted(scanner, mint, seen_at=1_000.0 + index)

    result = run(scanner.resolve_pending(now=1_200.0, limit=20))

    assert len(result.refreshed) == 25 == scanner.refresh_stale_per_epoch
    assert list(result.refreshed) == mints[:25]           # oldest first
    assert len(urls) == math.ceil(25 / 20) == 2
    assert all("/latest/dex/tokens/" in url for url in urls)
    # the served ones advanced; the rest still wait their turn
    assert all(scanner.tokens[m]._pair_market_seen_at > 1_100.0
               for m in mints[:25])
    assert all(scanner.tokens[m]._pair_market_seen_at < 1_100.0
               for m in mints[25:])
    second = run(scanner.resolve_pending(now=1_201.0, limit=20))
    assert list(second.refreshed) == mints[25:]


def test_token_already_served_this_epoch_is_not_fetched_twice(
        armed_cfg, monkeypatch):
    """An inbox row served by the batch and a mint the epoch's source
    collection just offered are both skipped by the refresh pass."""
    claimed = _mint("claimed")
    offered = _mint("offered")
    plain = _mint("plain")
    pairs, requested = _counting_pairs()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs)
    for mint in (claimed, offered, plain):
        seed_trusted(scanner, mint, seen_at=1_000.0)
    scanner.discovery_work._receipt_clock = lambda: 1_150.0
    scanner.discovery_work.nominate(DiscoveryNomination(
        mint=claimed, source="x-wave", source_at=1_150.0,
        received_at=1_150.0, kind="social"))
    scanner._epoch_found = frozenset({offered})

    result = run(scanner.resolve_pending(now=1_150.0, limit=20))

    flat = [mint for batch in requested for mint in batch]
    assert flat.count(claimed) == 1 and flat.count(offered) == 0
    assert flat.count(plain) == 1
    assert result.attempted == (claimed,)
    assert result.refreshed == (plain,)


def test_source_collection_offers_feed_the_epoch_skip_set(
        armed_cfg, monkeypatch):
    """The skip set is the real one: a mint the due GMGN clock just
    offered is not refreshed in the same epoch (the next epoch may)."""
    armed_cfg._d["discovery"]["source_aware_enabled"] = True
    offered = _mint("gmgn-offered")
    pairs, requested = _counting_pairs()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs)
    clock = {"now": 0.0}
    scanner._discovery_now = lambda: clock["now"]

    def ok(value):
        return SourceResult(SourceOutcome.SUCCESS, value, 1_150.0, 1_150.0)

    async def profiles():
        return ok([])

    async def boosts():
        return ok({})

    async def gecko(_kind):
        return ok({})

    async def gmgn_market(_cfg):
        return ok({offered: {"_sources": {"gmgn-trending-5m"},
                             "gmgn_rank": 1}})

    async def gmgn_flow(_cfg):
        return ok({})

    monkeypatch.setattr(scanner_module.S, "dex_profile_result", profiles)
    monkeypatch.setattr(scanner_module.S, "dex_boosted_result", boosts)
    monkeypatch.setattr(scanner_module.S, "gecko_pools_result", gecko)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_result", gmgn_market)
    monkeypatch.setattr(scanner_module.S, "gmgn_flow_result", gmgn_flow)
    seed_trusted(scanner, offered, seen_at=1_000.0)

    run(scanner.collect_due_sources())            # every clock due at 0
    assert offered in scanner._epoch_found
    result = run(scanner.resolve_pending(now=1_150.0, limit=20))
    assert requested == [] and result.refreshed == ()
    # the following epoch (nothing offered) refreshes it
    clock["now"] = 1.0
    run(scanner.collect_due_sources())
    result = run(scanner.resolve_pending(now=1_151.0, limit=20))
    assert requested == [(offered,)] and result.refreshed == (offered,)


def test_miss_rotates_instead_of_hammering(armed_cfg, monkeypatch):
    """A refresh that comes back empty leaves the token exactly as it was
    and does not re-request it before the window elapses."""
    mint = _mint("gone")
    requested = []

    async def pairs(mints):
        requested.append(tuple(mints))
        return {}

    scanner = offline_scanner(armed_cfg, monkeypatch, pairs)
    tok = seed_trusted(scanner, mint, seen_at=1_000.0)
    run(scanner.resolve_pending(now=1_150.0, limit=20))
    run(scanner.resolve_pending(now=1_155.0, limit=20))
    assert requested == [(mint,)]
    assert tok._pair_market_seen_at == 1_000.0
    run(scanner.resolve_pending(now=1_150.0 + 0.6 * 180 + 1, limit=20))
    assert len(requested) == 2


def test_provider_timeout_leaves_tokens_untouched(armed_cfg, monkeypatch):
    mint = _mint("slow")
    monkeypatch.setattr(scanner_module, "PAIR_RESOLUTION_TIMEOUT_S", 0.05)

    async def pairs(_mints):
        await asyncio.sleep(0.5)
        return {}

    audit = AuditSpy()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, audit)
    tok = seed_trusted(scanner, mint, seen_at=1_000.0)
    result = run(scanner.resolve_pending(now=1_150.0, limit=20))
    assert result.refreshed == () and tok._pair_market_seen_at == 1_000.0
    rows = [row for row in audit.rows if row["action"] == "pair-refresh"]
    assert rows and rows[0]["reason"] == "timeout"


def test_refresh_never_moves_the_source_clocks(armed_cfg, monkeypatch):
    armed_cfg._d["discovery"]["source_aware_enabled"] = True
    mint = _mint("cadence")
    pairs, _requested = _counting_pairs()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs)
    seed_trusted(scanner, mint, seen_at=1_000.0)
    before = {name: (clock.next_due, clock.last_attempt)
              for name, clock in scanner._source_schedule.clocks.items()}
    run(scanner.resolve_pending(now=1_150.0, limit=20))
    after = {name: (clock.next_due, clock.last_attempt)
             for name, clock in scanner._source_schedule.clocks.items()}
    assert after == before


def test_refresh_requires_the_inbox_at_load(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("discovery:\n  refresh_stale_pairs: true\n")
    with pytest.raises(ValueError, match="refresh_stale_pairs"):
        config.load(str(path))


def test_defaults_are_dark(cfg):
    assert cfg.discovery.refresh_stale_pairs is False
    assert cfg.discovery.refresh_stale_per_epoch == 20
