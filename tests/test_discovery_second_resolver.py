"""Second resolver for claims DexScreener never answers (1B: "collect
nominations from every source, never lose coins").

Live 2026-09-01: 85 pending claims, 84 at the 8-attempt cap, every one
``empty-market-row`` — DexScreener is the only resolver and it never
answers for foreign launchpad births. Behind
``discovery.second_resolver_enabled`` a claim that failed Dex
``second_resolver_after_attempts`` times is offered ONCE per epoch to
GeckoTerminal's token->pools endpoint; the deepest pool becomes a
canonical ``gecko`` observation and acks through the SAME settle path
the Dex row uses. Gecko empty keeps the ordinary defer/expire path.
"""
import asyncio
import hashlib

import pytest

from memehound import config
from memehound import scanner as scanner_module
from memehound import sources as source_module
from memehound.discovery_contract import SourceOutcome, SourceResult
from memehound.discovery_work import DiscoveryNomination
from memehound.scanner import Scanner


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


def gecko_row(mint):
    return {
        "symbol": "GK", "name": "GK",
        "price_usd": 0.002, "liquidity_usd": 12_000.0, "vol_m5": 900.0,
        "vol_h24": 40_000.0, "pair_address": _mint(f"gecko-pool-{mint}"),
        "dex": "gecko",
    }


def ok(value):
    return SourceResult(SourceOutcome.SUCCESS, value, 100.0, 100.0)


def empty():
    return SourceResult(SourceOutcome.EMPTY, {}, 100.0, 100.0)


# rate-aware resolver (2026-09-01): the armed block carries three more
# counters from zero; the dark block keeps the three keys exactly
ZERO_POLICY = {"yielded_backoff": 0, "yielded_bucket": 0, "terminal_404": 0}


@pytest.fixture
def armed_cfg(cfg):
    cfg._d["discovery"]["inbox_enabled"] = True
    cfg._d["discovery"]["wake_enabled"] = True
    cfg._d["discovery"]["second_resolver_enabled"] = True
    cfg._d["discovery"]["incremental_batch_mints"] = 100
    cfg._d["enrich_top_n"] = 0
    return cfg


def offline_scanner(cfg, monkeypatch, pairs, gecko, audit=None):
    """The store settles on ``time.time``: pin it to the epoch clock the
    tests drive (``epoch`` below) so backoffs land on that clock."""
    clock = {"now": 100.0}
    monkeypatch.setattr(scanner_module.time, "time", lambda: clock["now"])

    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    monkeypatch.setattr(scanner_module.S, "dex_profile_mints", empty_list)
    monkeypatch.setattr(scanner_module.S, "dex_boosted_mints", empty_dict)
    monkeypatch.setattr(scanner_module.S, "gecko_pools", empty_dict)
    monkeypatch.setattr(scanner_module.S, "gmgn_market_tokens", empty_dict)
    monkeypatch.setattr(scanner_module.S, "dex_token_pairs", pairs)
    monkeypatch.setattr(scanner_module.S, "gecko_token_pools_result", gecko)
    monkeypatch.setattr(scanner_module.S, "gecko_backoff_active",
                        lambda now=None: False)
    scanner = Scanner(cfg, rpc=object(), audit=audit or AuditSpy())
    scanner._test_clock = clock
    scanner._discovery_now = lambda: clock["now"]
    return scanner


def epoch(scanner, now, limit=20):
    scanner._test_clock["now"] = float(now)
    return run(scanner.resolve_pending(now=float(now), limit=limit))


def _nominate(scanner, mint, *, source="birth:bonk", received_at=100.0,
              kind="birth"):
    scanner.discovery_work._receipt_clock = lambda: received_at
    return scanner.discovery_work.nominate(DiscoveryNomination(
        mint=mint, source=source, source_at=received_at,
        received_at=received_at, kind=kind))


def _dex_empty():
    requested = []

    async def pairs(mints):
        requested.append(tuple(mints))
        return {}

    return pairs, requested


def _gecko(answer_for):
    calls = []

    async def gecko(mint):
        calls.append(mint)
        return answer_for(mint)

    return gecko, calls


# ------------------------------------------------------------- the ack law ---

def test_claim_failing_dex_twice_is_offered_to_gecko_once_and_acks(
        armed_cfg, monkeypatch):
    """Dex empty, Dex empty -> ONE Gecko call in that second epoch; the
    anchored pool row acks the claim through the shared settle path
    (audit ``ack``/``market-row``), the token carries a trusted gecko
    pair, and the claim is gone."""
    mint = _mint("bonk-birth")
    pairs, requested = _dex_empty()
    gecko, calls = _gecko(lambda m: ok(gecko_row(m)))
    audit = AuditSpy()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko, audit)
    _nominate(scanner, mint)

    first = epoch(scanner, 100.0, 20)
    assert calls == []                       # one failure is not enough
    assert first.deferred == (mint,)
    second = epoch(scanner, 200.0, 20)

    assert calls == [mint]
    assert second.acknowledged == (mint,)
    assert second.examined == (mint,) and second.changed == (mint,)
    assert scanner.discovery_work.get(mint) is None
    assert scanner._claims_by_source == {}
    tok = scanner.tokens[mint]
    assert tok._pair_market_seen_at > 0
    assert tok.market_src == "gecko-pools"
    assert tok.pair_address == gecko_row(mint)["pair_address"]
    acks = [row for row in audit.rows if row["action"] == "discovery-claim"
            and row["decision"] == "ack"]
    assert len(acks) == 1 and acks[0]["reason"] == "market-row"
    assert acks[0]["evidence"]["market_applied"] is True
    resolves = [row for row in audit.rows
                if row["action"] == "second-resolve"]
    assert [row["reason"] for row in resolves] == ["gecko-hit"]
    health = scanner.discovery_work.health(now=200.0)
    assert health["second_resolver"] == {
        "attempts": 1, "hits": 1, "misses": 0, **ZERO_POLICY}


def test_gecko_empty_keeps_the_normal_defer_path(armed_cfg, monkeypatch):
    """No new terminal state: a Gecko miss is the same ``empty-market-row``
    defer with the same backoff the Dex miss produces."""
    mint = _mint("gecko-empty")
    pairs, _requested = _dex_empty()
    gecko, calls = _gecko(lambda _m: empty())
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, mint)

    epoch(scanner, 100.0, 20)
    result = epoch(scanner, 200.0, 20)

    assert calls == [mint]
    assert result.deferred == (mint,) and result.acknowledged == ()
    work = scanner.discovery_work.get(mint)
    assert work is not None
    assert work.attempts == 2
    assert work.last_error == "empty-market-row"
    assert work.next_attempt_at == 200.0 + 5.0 * (2 ** 1)
    assert mint not in scanner.tokens          # no market row, no token
    health = scanner.discovery_work.health(now=200.0)
    assert health["second_resolver"] == {
        "attempts": 1, "hits": 0, "misses": 1, **ZERO_POLICY}


def test_identity_only_gecko_row_never_acks(armed_cfg, monkeypatch):
    """The ack law is reused, not reimplemented: a pool row with identity
    but no market anchor is not an examination."""
    mint = _mint("identity-only")
    pairs, _requested = _dex_empty()
    gecko, calls = _gecko(lambda m: ok({
        "pair_address": _mint(f"pool-{m}"), "dex": "gecko"}))
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, mint)

    epoch(scanner, 100.0, 20)
    result = epoch(scanner, 200.0, 20)

    assert calls == [mint]
    assert result.acknowledged == () and result.deferred == (mint,)
    assert scanner.discovery_work.get(mint) is not None
    assert scanner.discovery_work.get(mint).attempts == 2


@pytest.mark.parametrize("failure", ["raise", "timeout", "non-result"])
def test_gecko_failure_is_a_miss_that_defers(armed_cfg, monkeypatch,
                                             failure):
    mint = _mint(f"gecko-{failure}")
    pairs, _requested = _dex_empty()
    monkeypatch.setattr(scanner_module, "SECOND_RESOLVER_TIMEOUT_S", 0.05)

    async def gecko(_mint):
        if failure == "raise":
            raise RuntimeError("boom")
        if failure == "timeout":
            await asyncio.sleep(0.5)
        return object()

    monkeypatch.setattr(scanner_module.S, "gecko_token_pools_result", gecko)
    audit = AuditSpy()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko, audit)
    _nominate(scanner, mint)

    epoch(scanner, 100.0, 20)
    result = epoch(scanner, 200.0, 20)

    assert result.deferred == (mint,) and result.acknowledged == ()
    assert scanner.discovery_work.get(mint).attempts == 2
    health = scanner.discovery_work.health(now=200.0)
    assert health["second_resolver"] == {
        "attempts": 1, "hits": 0, "misses": 1, **ZERO_POLICY}
    reasons = [row["reason"] for row in audit.rows
               if row["action"] == "second-resolve"]
    assert reasons == ["gecko-failure"]


# ------------------------------------------------------------ the bounds ---

def test_per_epoch_bound_holds_under_fifty_pending_oldest_first(
        armed_cfg, monkeypatch):
    """50 claims all past the attempt threshold: exactly
    ``second_resolver_per_epoch`` Gecko calls per epoch, the oldest
    nominations first; the remaining claims defer as before. The
    per-minute bucket (2026-09-01) is opened wide here so this test
    keeps measuring the per-epoch bound alone."""
    armed_cfg._d["discovery"]["second_resolver_per_min"] = 1000
    pairs, _requested = _dex_empty()
    gecko, calls = _gecko(lambda _m: empty())
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    mints = [_mint(f"flood-{index}") for index in range(50)]
    for index, mint in enumerate(mints):
        _nominate(scanner, mint, received_at=100.0 + index)

    epoch(scanner, 200.0, 100)     # attempts 1
    assert calls == []
    result = epoch(scanner, 300.0, 100)  # 2 -> gecko

    assert len(calls) == 5 == scanner.second_resolver_per_epoch
    assert calls == mints[:5]                 # oldest first_received_at
    assert len(result.deferred) == 50
    health = scanner.discovery_work.health(now=300.0)
    assert health["second_resolver"] == {
        "attempts": 5, "hits": 0, "misses": 5, **ZERO_POLICY}
    # next epoch: the five already tried rotate behind the untried
    epoch(scanner, 400.0, 100)
    assert calls[5:] == mints[5:10]


def test_per_claim_try_cap_stops_burning_gecko(armed_cfg, monkeypatch):
    """``second_resolver_max_tries`` misses per claim, then Gecko is left
    alone for it — the claim itself keeps its ordinary defer/expire."""
    mint = _mint("cap")
    pairs, _requested = _dex_empty()
    gecko, calls = _gecko(lambda _m: empty())
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, mint)
    now = 100.0
    for _ in range(8):
        epoch(scanner, now, 20)
        now += 400.0
    assert len(calls) == scanner.second_resolver_max_tries == 3
    work = scanner.discovery_work.get(mint)
    assert work is not None and work.attempts == 8
    assert work.last_error == "empty-market-row"


def test_after_attempts_knob_is_honored(armed_cfg, monkeypatch):
    armed_cfg._d["discovery"]["second_resolver_after_attempts"] = 4
    mint = _mint("after-four")
    pairs, _requested = _dex_empty()
    gecko, calls = _gecko(lambda m: ok(gecko_row(m)))
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, mint)
    now = 100.0
    for _ in range(3):
        epoch(scanner, now, 20)
        now += 400.0
    assert calls == []
    result = epoch(scanner, now, 20)
    assert calls == [mint] and result.acknowledged == (mint,)


# ------------------------------------------------------------ flag off ---

def test_flag_off_makes_zero_gecko_calls_and_defers_exactly_as_today(
        armed_cfg, monkeypatch):
    armed_cfg._d["discovery"]["second_resolver_enabled"] = False
    mint = _mint("dark")
    pairs, requested = _dex_empty()
    gecko, calls = _gecko(lambda m: ok(gecko_row(m)))
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    assert scanner.second_resolver_enabled is False
    _nominate(scanner, mint)
    now = 100.0
    for _ in range(4):
        epoch(scanner, now, 20)
        now += 400.0
    assert calls == []
    assert requested == [(mint,)] * 4
    work = scanner.discovery_work.get(mint)
    assert work.attempts == 4 and work.last_error == "empty-market-row"
    assert scanner.discovery_work.health(now=now)["second_resolver"] == {
        "attempts": 0, "hits": 0, "misses": 0}


def test_second_resolver_requires_the_inbox_at_load(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("discovery:\n  second_resolver_enabled: true\n")
    with pytest.raises(ValueError, match="second_resolver_enabled"):
        config.load(str(path))
    path.write_text("discovery:\n  second_resolver_enabled: 1\n")
    with pytest.raises(ValueError, match="must be boolean"):
        config.load(str(path))


def test_defaults_are_dark(cfg):
    dcfg = cfg.discovery
    assert dcfg.second_resolver_enabled is False
    assert dcfg.second_resolver_per_epoch == 5
    assert dcfg.second_resolver_after_attempts == 2
    assert dcfg.second_resolver_max_tries == 3
    assert dcfg.second_resolver_per_min == 2


# ------------------------------------------------------- sources adapter ---

def _pool(mint, *, base, liquidity, vol_h24, address):
    return {
        "attributes": {
            "name": "GK / SOL", "address": address,
            "base_token_price_usd": "0.002", "reserve_in_usd": str(liquidity),
            "fdv_usd": "100000", "market_cap_usd": "100000",
            "volume_usd": {"m5": "10", "h1": "100", "h24": str(vol_h24)},
            "transactions": {"m5": {"buys": 1, "sells": 1},
                             "h1": {"buys": 5, "sells": 5}},
            "price_change_percentage": {"m5": "1.0", "h1": "2.0",
                                        "h24": "3.0"},
            "pool_created_at": "2026-09-01T00:00:00Z",
        },
        "relationships": {
            "base_token": {"data": {"id": f"solana_{base}"}},
        },
    }


def test_gecko_token_pools_result_keeps_the_deepest_base_pool(monkeypatch):
    mint = _mint("token-pools")
    other = _mint("other-token")
    urls = []

    async def get_json(url, **_kw):
        urls.append(url)
        return {"data": [
            _pool(mint, base=mint, liquidity=50.0, vol_h24=10.0,
                  address="dust"),
            _pool(mint, base=other, liquidity=9_000_000.0, vol_h24=1e6,
                  address="quote-side"),     # mint is the QUOTE here
            _pool(mint, base=mint, liquidity=20_000.0, vol_h24=5_000.0,
                  address="real"),
        ]}

    monkeypatch.setattr(source_module.HTTP, "get_json", get_json)
    result = run(source_module.gecko_token_pools_result(mint))

    assert urls == [f"{source_module.GECKO}/networks/solana/tokens/{mint}"
                    "/pools?page=1"]
    assert result.outcome is SourceOutcome.SUCCESS
    row = result.value
    assert row["pair_address"] == "real"
    # no relationships.dex in the fixture: unknown, never the "gecko"
    # placeholder (cold review 2026-09-10 F1)
    assert row["liquidity_usd"] == 20_000.0 and row["dex"] == ""
    assert row["price_usd"] == 0.002


def test_gecko_token_pools_result_empty_and_transient(monkeypatch):
    mint = _mint("nothing")

    async def none(_url, **_kw):
        return None

    monkeypatch.setattr(source_module.HTTP, "get_json", none)
    result = run(source_module.gecko_token_pools_result(mint))
    assert result.outcome is SourceOutcome.TRANSIENT and result.value == {}

    async def empty_data(_url, **_kw):
        return {"data": []}

    monkeypatch.setattr(source_module.HTTP, "get_json", empty_data)
    result = run(source_module.gecko_token_pools_result(mint))
    assert result.outcome is SourceOutcome.EMPTY and result.value == {}
