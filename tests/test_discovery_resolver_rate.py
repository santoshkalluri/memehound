"""Rate-aware second resolver (2026-09-01, after the 21:47-22:05 arming).

Live: the resolver's ~9 extra Gecko calls/min tipped an already degraded
host (429 share 49% the hour before) and starved gecko-lists — a PRIMARY
discovery source on the same 0.45 rps pacer (new_pools 20/27 errored,
trending 21/26, consecutive failures 3, health alert fired). Measured
from the audit (stage='api', reason='api.geckoterminal.com', 24h):
P(429 | k attempts in the preceding 60s) is 0-3% for k<=4 and 21% at
k=5, so Gecko's effective sustainable rate for this process is ~4-5
physical attempts per trailing minute — nowhere near the 27/min the
pacer assumes.

Behind the same ``discovery.second_resolver_enabled`` flag:
(a) ``second_resolver_per_min`` — a sliding-minute bucket for resolver
    calls (RAM only): no 60s window ever holds more than per_min calls;
(b) the resolver yields wholesale while the Gecko host is in 429
    backoff (sources.gecko_backoff_active) or while the scanner's own
    SourceSchedule shows gecko-lists with a failure streak >= 1;
(c) oldest-first stays;
(d) a Gecko 404 is terminal for that mint for 6h (RAM map bounded to
    5,000 entries); transport/429/5xx and empties keep the max_tries
    retry.
Health counters: yielded_backoff, yielded_bucket, terminal_404.
"""
import asyncio
import hashlib

import pytest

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


def not_found():
    return SourceResult(SourceOutcome.EMPTY, {}, 100.0, 100.0, "not-found")


def transient():
    return SourceResult(SourceOutcome.TRANSIENT, {}, 100.0, 100.0,
                        "no-response")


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
    """One fake clock drives ``time.time`` (store settle) AND the
    scanner's monotonic discovery clock (bucket, 404 hold, schedule)."""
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
    # host backoff is off unless a test arms it
    monkeypatch.setattr(scanner_module.S, "gecko_backoff_active",
                        lambda now=None: False)
    scanner = Scanner(cfg, rpc=object(), audit=audit or AuditSpy())
    scanner._test_clock = clock
    scanner._discovery_now = lambda: clock["now"]
    return scanner


def epoch(scanner, now, limit=100):
    scanner._test_clock["now"] = float(now)
    return run(scanner.resolve_pending(now=float(now), limit=limit))


def _nominate(scanner, mint, *, source="birth:bonk", received_at=100.0,
              kind="birth"):
    scanner.discovery_work._receipt_clock = lambda: received_at
    return scanner.discovery_work.nominate(DiscoveryNomination(
        mint=mint, source=source, source_at=received_at,
        received_at=received_at, kind=kind))


def _dex_empty():
    async def pairs(_mints):
        return {}
    return pairs


def _gecko(answer_for, scanner_ref=None):
    """Records (clock-time, mint) per call so windows can be checked."""
    calls = []

    async def gecko(mint):
        now = scanner_ref[0]._test_clock["now"] if scanner_ref else None
        calls.append((now, mint))
        return answer_for(mint)

    return gecko, calls


def _resolves(audit, decision=None):
    return [row for row in audit.rows if row["action"] == "second-resolve"
            and (decision is None or row["decision"] == decision)]


# ------------------------------------------------------------ the bucket ---

def test_bucket_holds_per_min_two_under_flood_with_fake_clock(
        armed_cfg, monkeypatch):
    """50 claims past the threshold, per_min 2 (the default), per_epoch 5:
    no sliding 60s window ever holds more than 2 Gecko calls; <=2 in the
    first minute, <=4 after two minutes — and the bucket DOES refill
    (>=4 calls over four minutes), so this is a rate, not a cap."""
    assert armed_cfg.discovery.second_resolver_per_min == 2
    ref = []
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda _m: empty(), ref)
    audit = AuditSpy()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko, audit)
    ref.append(scanner)
    assert scanner.second_resolver_per_min == 2
    mints = [_mint(f"flood-{index}") for index in range(50)]
    for index, mint in enumerate(mints):
        _nominate(scanner, mint, received_at=100.0 + index)

    now = 100.0
    while now <= 100.0 + 240.0:
        epoch(scanner, now)
        now += 5.0

    assert calls, "resolver never fired"
    first = calls[0][0]
    times = [at for at, _mint in calls]
    assert sum(first <= at < first + 60.0 for at in times) <= 2
    assert sum(first <= at < first + 120.0 for at in times) <= 4
    for at in times:                     # every trailing minute, anywhere
        assert sum(at - 60.0 < other <= at for other in times) <= 2
    assert len(calls) >= 4               # it refilled
    assert [m for _at, m in calls[:2]] == mints[:2]   # oldest first
    health = scanner.discovery_work.health(now=now)["second_resolver"]
    assert health["yielded_bucket"] >= 1
    yields = _resolves(audit, "yield")
    assert yields and all(row["reason"] == "bucket" for row in yields)


def test_bucket_knob_is_honored_and_zero_means_never(armed_cfg,
                                                     monkeypatch):
    armed_cfg._d["discovery"]["second_resolver_per_min"] = 0
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda m: ok(gecko_row(m)))
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, _mint("zero"))
    now = 100.0
    for _ in range(6):
        epoch(scanner, now)
        now += 400.0
    assert calls == []
    health = scanner.discovery_work.health(now=now)["second_resolver"]
    assert health["yielded_bucket"] >= 1 and health["attempts"] == 0


def test_bucket_is_ram_only_and_scoped_to_resolver_calls(armed_cfg,
                                                          monkeypatch):
    """The bucket lives on the scanner, not on disk and not in the store:
    a fresh scanner over the same claims file starts full."""
    armed_cfg._d["discovery"]["second_resolver_per_min"] = 1
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda _m: empty())
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, _mint("ram-a"), received_at=100.0)
    _nominate(scanner, _mint("ram-b"), received_at=101.0)
    epoch(scanner, 100.0)
    epoch(scanner, 110.0)
    assert len(calls) == 1
    again = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    again._test_clock["now"] = 110.0
    # same file, same pending claims; the new scanner's bucket is full
    epoch(again, 130.0)
    assert len(calls) == 2


# ------------------------------------------------------------- the yields ---

def test_yields_entirely_while_gecko_host_in_429_backoff(armed_cfg,
                                                          monkeypatch):
    backoff = {"on": True}
    monkeypatch.setattr(scanner_module.S, "gecko_backoff_active",
                        lambda now=None: backoff["on"])
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda m: ok(gecko_row(m)))
    audit = AuditSpy()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko, audit)
    # offline_scanner pinned the module attribute before we re-patched it
    monkeypatch.setattr(scanner_module.S, "gecko_backoff_active",
                        lambda now=None: backoff["on"])
    mints = [_mint(f"backoff-{i}") for i in range(3)]
    for index, mint in enumerate(mints):
        _nominate(scanner, mint, received_at=100.0 + index)

    epoch(scanner, 100.0)
    epoch(scanner, 200.0)                # eligible, but the host is hot
    epoch(scanner, 300.0)
    assert calls == []
    health = scanner.discovery_work.health(now=300.0)["second_resolver"]
    assert health["yielded_backoff"] == 2 and health["attempts"] == 0
    yields = _resolves(audit, "yield")
    assert [row["reason"] for row in yields] == ["gecko-backoff"] * 2
    # epoch 200: only the first claim had two Dex misses; epoch 300: all
    assert [row["evidence"]["eligible"] for row in yields] == [1, 3]
    # claims kept their ordinary defer; nothing was consumed
    assert all(scanner.discovery_work.get(m) is not None for m in mints)

    backoff["on"] = False
    epoch(scanner, 1000.0)
    assert [m for _at, m in calls] == mints[:2]       # bucket: 2/min


def test_yields_entirely_while_gecko_lists_has_a_failure_streak(
        armed_cfg, monkeypatch):
    """The scanner's OWN SourceSchedule is read — no second clock. One
    gecko-lists failure (streak 1) is enough to yield; a success clears
    it and the resolver resumes."""
    armed_cfg._d["discovery"]["source_aware_enabled"] = True
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda m: ok(gecko_row(m)))
    audit = AuditSpy()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko, audit)
    schedule = scanner._source_schedule
    assert schedule is not None
    mint = _mint("lists-streak")
    _nominate(scanner, mint)
    schedule.note_attempt("gecko-lists", 100.0)
    schedule.note_failure("gecko-lists", 101.0)
    assert schedule.clocks["gecko-lists"].failures == 1

    epoch(scanner, 100.0)
    epoch(scanner, 200.0)
    assert calls == []
    health = scanner.discovery_work.health(now=200.0)["second_resolver"]
    assert health["yielded_backoff"] == 1
    assert [row["reason"] for row in _resolves(audit, "yield")] == [
        "gecko-lists-failing"]

    schedule.note_success("gecko-lists", 250.0)
    epoch(scanner, 300.0)
    assert [m for _at, m in calls] == [mint]


def test_no_yield_counted_when_nothing_is_eligible(armed_cfg, monkeypatch):
    monkeypatch.setattr(scanner_module.S, "gecko_backoff_active",
                        lambda now=None: True)
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda m: ok(gecko_row(m)))
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    monkeypatch.setattr(scanner_module.S, "gecko_backoff_active",
                        lambda now=None: True)
    _nominate(scanner, _mint("not-yet"))
    epoch(scanner, 100.0)                # one Dex failure: not eligible
    health = scanner.discovery_work.health(now=100.0)["second_resolver"]
    assert health["yielded_backoff"] == 0 and calls == []


# ------------------------------------------------------------ 404 terminal ---

def test_404_is_terminal_for_six_hours_transport_is_retried(
        armed_cfg, monkeypatch):
    """A Gecko 404 ("not-found") is one call and then silence for 6h;
    a transport failure on another claim keeps the max_tries retry."""
    armed_cfg._d["discovery"]["second_resolver_per_min"] = 100
    gone = _mint("gone-404")
    flaky = _mint("flaky-transport")
    answers = {gone: not_found, flaky: transient}
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda m: answers[m]())
    audit = AuditSpy()
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko, audit)
    _nominate(scanner, gone, received_at=100.0)
    _nominate(scanner, flaky, received_at=101.0)
    now = 100.0
    for _ in range(9):
        epoch(scanner, now)
        now += 400.0                     # past every store backoff
    got = [m for _at, m in calls]
    assert got.count(gone) == 1
    assert got.count(flaky) == scanner.second_resolver_max_tries == 3
    health = scanner.discovery_work.health(now=now)["second_resolver"]
    assert health["terminal_404"] == 1
    assert health["attempts"] == 4 and health["misses"] == 4
    reasons = [row["reason"] for row in _resolves(audit, "miss")]
    assert reasons.count("gecko-not-found") == 1
    assert reasons.count("gecko-failure") == 3
    # the claim itself keeps the ordinary defer path: still owed
    assert scanner.discovery_work.get(gone) is not None
    assert scanner.discovery_work.get(gone).last_error == "empty-market-row"


def test_404_hold_expires_after_six_hours(armed_cfg, monkeypatch):
    armed_cfg._d["discovery"]["second_resolver_per_min"] = 100
    mint = _mint("hold-expiry")
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda _m: not_found())
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, mint)
    epoch(scanner, 100.0)
    epoch(scanner, 200.0)
    assert len(calls) == 1
    epoch(scanner, 200.0 + 6 * 3600.0 - 1.0)
    assert len(calls) == 1               # still held
    # (+30: the claim's own store backoff after the held epoch is 20s)
    epoch(scanner, 200.0 + 6 * 3600.0 + 30.0)
    assert len(calls) == 2               # hold expired: one more offer


def test_404_map_is_bounded_to_five_thousand_oldest_evicted(armed_cfg,
                                                             monkeypatch):
    pairs = _dex_empty()
    gecko, _calls = _gecko(lambda _m: not_found())
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    assert scanner_module.SECOND_RESOLVER_404_MAX == 5000
    for index in range(5_001):
        scanner._note_second_resolver_404(f"m{index}", now=float(index))
    held = scanner._second_resolver_404
    assert len(held) == 5000
    assert "m0" not in held and "m1" in held and "m5000" in held
    # a repeat 404 refreshes the entry (moves it to the young end)
    scanner._note_second_resolver_404("m1", now=9_000.0)
    scanner._note_second_resolver_404("m5001", now=9_001.0)
    assert "m1" in held and "m2" not in held and len(held) == 5000


def test_404_held_mint_never_counts_a_try_or_a_call(armed_cfg,
                                                     monkeypatch):
    """While held, the mint is invisible to the resolver: no Gecko call,
    no try increment, no yield counted for it."""
    armed_cfg._d["discovery"]["second_resolver_per_min"] = 100
    mint = _mint("held-invisible")
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda _m: not_found())
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, mint)
    epoch(scanner, 100.0)
    epoch(scanner, 200.0)
    tries_after = scanner._second_resolver_tries.get(mint)
    for now in (400.0, 800.0, 1600.0):
        epoch(scanner, now)
    assert len(calls) == 1
    assert scanner._second_resolver_tries.get(mint) == tries_after == 1
    health = scanner.discovery_work.health(now=1600.0)["second_resolver"]
    assert health["yielded_backoff"] == 0 and health["yielded_bucket"] == 0


# ------------------------------------------------------------ the health ---

def test_health_block_carries_the_policy_counters_when_armed(armed_cfg,
                                                              monkeypatch):
    pairs = _dex_empty()
    gecko, _calls = _gecko(lambda m: ok(gecko_row(m)))
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    block = scanner.discovery_work.health(now=100.0)["second_resolver"]
    assert block == {"attempts": 0, "hits": 0, "misses": 0, **ZERO_POLICY}


def test_flag_off_keeps_the_three_key_block_and_makes_no_calls(
        armed_cfg, monkeypatch):
    armed_cfg._d["discovery"]["second_resolver_enabled"] = False
    pairs = _dex_empty()
    gecko, calls = _gecko(lambda m: ok(gecko_row(m)))
    scanner = offline_scanner(armed_cfg, monkeypatch, pairs, gecko)
    _nominate(scanner, _mint("dark"))
    now = 100.0
    for _ in range(4):
        epoch(scanner, now)
        now += 400.0
    assert calls == []
    assert scanner.discovery_work.health(now=now)["second_resolver"] == {
        "attempts": 0, "hits": 0, "misses": 0}


def test_per_min_default_is_two(cfg):
    assert cfg.discovery.second_resolver_per_min == 2


# ------------------------------------------------------- sources adapter ---

def test_gecko_token_pools_404_is_a_not_found_empty(monkeypatch):
    mint = _mint("404")

    async def get_json(_url, *, outcome=None, **_kw):
        if outcome is not None:
            outcome["kind"] = "not_found"
            outcome["status"] = 404
        return None

    monkeypatch.setattr(source_module.HTTP, "get_json", get_json)
    result = run(source_module.gecko_token_pools_result(mint))
    assert result.outcome is SourceOutcome.EMPTY
    assert result.error_code == "not-found" and result.value == {}

    async def transport(_url, *, outcome=None, **_kw):
        if outcome is not None:
            outcome["kind"] = "transport"
        return None

    monkeypatch.setattr(source_module.HTTP, "get_json", transport)
    result = run(source_module.gecko_token_pools_result(mint))
    assert result.outcome is SourceOutcome.TRANSIENT
    assert result.error_code == "no-response"


def test_every_gecko_adapter_arms_the_host_backoff_on_429(monkeypatch):
    """A 429 on ANY Gecko path (lists, tape, resolver) arms one shared
    60s host backoff on the monotonic clock."""
    clock = {"now": 1_000.0}
    monkeypatch.setattr(source_module.time, "monotonic",
                        lambda: clock["now"])
    monkeypatch.setattr(source_module, "_gecko_backoff_until", 0.0)
    assert source_module.gecko_backoff_active() is False
    seen = []

    async def get_json(url, *, on_rate_limit=None, **_kw):
        seen.append(url)
        assert on_rate_limit is not None, url
        on_rate_limit()
        return None

    monkeypatch.setattr(source_module.HTTP, "get_json", get_json)
    run(source_module.gecko_pools_result("new_pools"))
    assert source_module.gecko_backoff_active() is True
    assert source_module.gecko_backoff_active(clock["now"] + 59.0) is True
    assert source_module.gecko_backoff_active(clock["now"] + 60.0) is False
    monkeypatch.setattr(source_module, "_gecko_backoff_until", 0.0)
    run(source_module.gecko_trades("pool"))
    assert source_module.gecko_backoff_active() is True
    monkeypatch.setattr(source_module, "_gecko_backoff_until", 0.0)
    run(source_module.gecko_token_pools_result(_mint("x")))
    assert source_module.gecko_backoff_active() is True
    assert len(seen) == 3
    assert source_module.GECKO_RATE_LIMIT_HOLD_S == 60.0
