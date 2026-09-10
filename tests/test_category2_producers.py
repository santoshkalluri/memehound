"""Category 2 PRODUCERS round attack pins (final Category 2 blocker).

Pinned RED before the features exist. The auditor's finding (owner-
endorsed): only ONE production producer existed — the scan seam at class
3 — so the class-1-priority proof rested on synthetic queue entries;
ConflictRing had no production writer; the collector's new WS telemetry
had no daemon-side relay. Each test injects the fault the round promises
to survive:

- every producer feeds its class FOR REAL: fake trader/scanner state
  (positions / pending / second_look / mention stores / fomo trending
  retention) must land the right mints at the right classes, with
  ``produced_by_class`` counts exact;
- position refresh is capped per cycle, least-recently-enriched first,
  per-mint cooldown across cycles — positions can never monopolize the
  queue away from discovery candidates;
- class 6 is dark unless category2.fomo_evidence, and only ever fills
  the queue's spare half;
- the displacement proof runs REAL producers plus a candidate flood:
  classes 1-2 always admit and serve first, sheds hit the lowest class,
  no synthetic queue stuffing anywhere;
- a material fresh-vs-fresh market refusal records both sides into the
  scanner-held ConflictRing and the capped ledger; stale, zero, unknown,
  sub-threshold and identity refusals record NOTHING; the ring stays
  bounded, the ledger byte-capped, and the 2G shadow record carries the
  conflict end to end;
- the collector's snapshot meta relays verbatim into health fomo.feed
  when present, absent fields stay absent (unknown is not zero), and a
  planted token string in a meta field never lands in health.
"""
import asyncio
import json
import time

import pytest

import test_category2_runtime as rt
import test_fomo_evidence as fomo
from memehound import category2 as c2
from memehound.discovery_contract import ConflictLedger, MarketObservation
from memehound.models import Token


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ harness


class FakeAg:
    """The real attribute shape: AgStamps.mints, mint -> [first_t, count,
    kinds] (memehound/ag_stamps.py)."""

    def __init__(self, mints=None):
        self.mints = dict(mints or {})


class FakeTrader:
    """The real attribute shapes: Trader.second_look (mint -> dict,
    trader.py) and Trader.ag (AgStamps)."""

    def __init__(self, *, second_look=None, ag_mints=None):
        self.second_look = dict(second_look or {})
        self.ag = FakeAg(ag_mints)


class FakeKolbook:
    """The real attribute shape: KolBook._x_sightings, mint ->
    {handle: last_seen_t} (kolbook.py)."""

    def __init__(self, sightings=None):
        self._x_sightings = dict(sightings or {})


class ExplodingProvider:
    """Any attribute touch is a test failure: the dark path must never
    even look at a provider."""

    def __getattr__(self, name):
        raise AssertionError(f"dark producer touched provider .{name}")


def producer_runtime(cfg, scanner, *, bound=64, per_cycle=2, min_s=300,
                     fomo_on=False, enabled=True, **kw):
    section = {"enabled": enabled, "enrichment_offloaded": enabled,
               "queue_bound": bound,
               "positions_refresh_per_cycle": per_cycle,
               "position_refresh_min_s": min_s}
    if fomo_on:
        section["fomo_evidence"] = True
        section["fomo_attach_interval_s"] = 60
        section["fomo_freshness_s"] = 300
    cfg._d["category2"] = section
    runtime = c2.Category2Runtime(cfg, scanner, **kw)
    scanner.category2 = runtime
    return runtime


def by_class(runtime):
    out = {}
    for mint, klass in runtime.queue.entries():
        out.setdefault(klass, set()).add(mint)
    return out


def produced_names(runtime):
    return runtime.health_payload()["counters"]["produced_by_class"]


# ---------------------------------------------- producers feed their classes


def test_each_producer_feeds_its_class_for_real(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()
    for mint in ("POS1", "POS2", "PEND1", "XM1", "AGM1", "SL1", "WT1",
                 "TR1"):
        rt.seed_token(scanner, mint)
    scanner.tokens["WT1"].in_watch = 2
    trader = FakeTrader(
        second_look={"SL1": {"leader_px": 1.0, "t": now, "wallet": "w"}},
        ag_mints={"AGM1": [now - 120, 2, {"call"}]})
    kolbook = FakeKolbook({"XM1": {"cate": now - 60}})
    runtime = producer_runtime(
        cfg, scanner, fomo_on=True,
        positions_fn=lambda: {"POS1", "POS2"},
        pending_fn=lambda: {"PEND1"},
        trader=trader, kolbook=kolbook)
    runtime.fomo.trending_latest = {"TR1": now - 10}

    runtime.produce(now=now)

    assert by_class(runtime) == {
        c2.CLASS_POSITION: {"POS1", "POS2"},
        c2.CLASS_PENDING: {"PEND1"},
        c2.CLASS_MENTION: {"XM1", "AGM1"},
        c2.CLASS_WATCHLIST: {"SL1", "WT1"},
        c2.CLASS_FOMO_TREND: {"TR1"},
    }
    assert runtime.produced_by_class == {
        c2.CLASS_POSITION: 2, c2.CLASS_PENDING: 1, c2.CLASS_MENTION: 2,
        c2.CLASS_WATCHLIST: 2, c2.CLASS_FOMO_TREND: 1}
    assert produced_names(runtime) == {
        "position": 2, "pending": 1, "mention": 2, "watchlist": 2,
        "fomo-trending": 1}


def test_position_cap_and_cooldown_least_recent_first(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    mints = [f"P{i:02d}" for i in range(40)]
    for mint in mints:
        rt.seed_token(scanner, mint)
    runtime = producer_runtime(cfg, scanner, per_cycle=2, min_s=300,
                               positions_fn=lambda: set(mints))
    t0 = time.time()

    runtime.produce(now=t0)
    assert by_class(runtime)[c2.CLASS_POSITION] == {"P00", "P01"}
    runtime.produce(now=t0 + 45)
    assert by_class(runtime)[c2.CLASS_POSITION] == {"P00", "P01",
                                                    "P02", "P03"}
    # 20 cycles cover all 40 exactly once — least-recently-enriched order
    for i in range(2, 20):
        runtime.produce(now=t0 + 45 * i)
    assert runtime.produced_by_class[c2.CLASS_POSITION] == 40
    assert by_class(runtime)[c2.CLASS_POSITION] == set(mints)
    # rotation restarts at the least recent once its cooldown passed
    runtime.produce(now=t0 + 900)
    assert runtime.produced_by_class[c2.CLASS_POSITION] == 42


def test_position_cooldown_blocks_within_min_s(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    for mint in ("A", "B", "C"):
        rt.seed_token(scanner, mint)
    runtime = producer_runtime(cfg, scanner, per_cycle=2, min_s=300,
                               positions_fn=lambda: {"A", "B", "C"})
    t0 = time.time()
    runtime.produce(now=t0)
    runtime.produce(now=t0 + 45)
    assert runtime.produced_by_class[c2.CLASS_POSITION] == 3
    runtime.produce(now=t0 + 90)        # everyone cooling: nothing produced
    assert runtime.produced_by_class[c2.CLASS_POSITION] == 3
    runtime.produce(now=t0 + 345)       # A,B (stamped t0) eligible again
    assert runtime.produced_by_class[c2.CLASS_POSITION] == 5
    assert runtime.queue.deduped >= 2   # still queued: dedupe, not dupes


def test_positions_do_not_monopolize_candidates(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch, top_n=5)
    calls = rt.wire_enrich_sources(monkeypatch)
    mints = [f"P{i:02d}" for i in range(40)]
    for mint in mints:
        rt.seed_token(scanner, mint)
    for i in range(10):
        rt.seed_token(scanner, f"C{i}")
    runtime = producer_runtime(cfg, scanner, per_cycle=2, min_s=300,
                               positions_fn=lambda: set(mints))
    runtime.produce(now=time.time())
    for i in range(10):
        runtime.submit(f"C{i}")         # the scan seam: class-3 candidates
    assert by_class(runtime)[c2.CLASS_POSITION] == {"P00", "P01"}

    run(runtime._cycle())               # its own produce adds P02, P03

    served = set(calls["rug"])
    assert served == {"P00", "P01", "P02", "P03", "C0"}
    assert scanner.tokens["P00"].roundtrip_pct == 96.0
    # candidates kept their seats: the queue is not all positions
    assert by_class(runtime).get(c2.CLASS_POSITION, set()) == set()
    assert len(by_class(runtime)[c2.CLASS_CANDIDATE]) == 9


def test_pending_producer_submits_each_cycle(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    rt.seed_token(scanner, "PEND1")
    runtime = producer_runtime(cfg, scanner,
                               pending_fn=lambda: {"PEND1"})
    t0 = time.time()
    runtime.produce(now=t0)
    runtime.produce(now=t0 + 1)         # no cooldown for pending exits
    assert runtime.produced_by_class[c2.CLASS_PENDING] == 2
    assert by_class(runtime)[c2.CLASS_PENDING] == {"PEND1"}
    assert runtime.queue.deduped == 1


def test_mentions_recent_and_tracked_only(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()
    for mint in ("XM1", "XOLD", "AGM1", "AGOLD"):
        rt.seed_token(scanner, mint)
    trader = FakeTrader(ag_mints={
        "AGM1": [now - 500, 3, {"call"}],
        "AGOLD": [now - 7200, 1, set()],        # beyond the recency lever
    })
    kolbook = FakeKolbook({
        "XM1": {"cate": now - 60},
        "XOLD": {"cate": now - 7200},
        "XGHOST": {"cate": now - 30},           # never tracked: skipped
    })
    runtime = producer_runtime(cfg, scanner, trader=trader,
                               kolbook=kolbook)
    runtime.produce(now=now)
    assert by_class(runtime) == {c2.CLASS_MENTION: {"XM1", "AGM1"}}
    assert runtime.produced_by_class[c2.CLASS_MENTION] == 2


def test_mentioned_position_lands_at_true_class(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()
    for mint in ("P1", "P2", "POSM"):
        rt.seed_token(scanner, mint)
    runtime = producer_runtime(
        cfg, scanner, per_cycle=2,
        positions_fn=lambda: {"P1", "P2", "POSM"},
        kolbook=FakeKolbook({"POSM": {"cate": now - 10}}))
    runtime.produce(now=now)
    # the position producer's cap left POSM out this cycle; the mention
    # producer picked it up — and _true_class still made it class 1
    assert by_class(runtime)[c2.CLASS_POSITION] == {"P1", "P2", "POSM"}
    assert runtime.produced_by_class[c2.CLASS_MENTION] == 1
    assert runtime.produced_by_class[c2.CLASS_POSITION] == 2


def test_watchlist_sources_cadence_and_tracked_filter(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()
    rt.seed_token(scanner, "SL1")
    rt.seed_token(scanner, "WT1").in_watch = 3
    trader = FakeTrader(second_look={
        "SL1": {"leader_px": 1.0, "t": now, "wallet": "w"},
        "SLGONE": {"leader_px": 2.0, "t": now, "wallet": "w"},
    })
    runtime = producer_runtime(cfg, scanner, min_s=300, trader=trader)
    runtime.produce(now=now)
    assert by_class(runtime) == {c2.CLASS_WATCHLIST: {"SL1", "WT1"}}
    assert runtime.produced_by_class[c2.CLASS_WATCHLIST] == 2
    runtime.produce(now=now + 10)       # cooling: the modest cadence
    assert runtime.produced_by_class[c2.CLASS_WATCHLIST] == 2
    runtime.produce(now=now + 301)
    assert runtime.produced_by_class[c2.CLASS_WATCHLIST] == 4


# --------------------------------------------------- class 6 gating/capacity


def test_trending_produces_nothing_when_fomo_evidence_dark(cfg,
                                                           monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    rt.seed_token(scanner, "TR1")
    runtime = producer_runtime(cfg, scanner, fomo_on=False,
                               trader=FakeTrader(), kolbook=FakeKolbook())
    assert runtime.fomo is None         # the structural gate itself
    runtime.produce(now=time.time())
    assert runtime.produced_by_class[c2.CLASS_FOMO_TREND] == 0
    assert len(runtime.queue) == 0


def test_trending_spare_capacity_and_freshness(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()
    for i in range(5):
        rt.seed_token(scanner, f"T{i}")
    rt.seed_token(scanner, "TOLD")
    runtime = producer_runtime(cfg, scanner, bound=8, fomo_on=True)
    runtime.fomo.trending_latest = {
        **{f"T{i}": now - 1 - i for i in range(5)},
        "TOLD": now - 400,              # beyond fomo_freshness_s: dead row
    }
    for i in range(3):
        rt.seed_token(scanner, f"C{i}")
        runtime.submit(f"C{i}")
    runtime.produce(now=now)
    # threshold is half the bound (4): depth 3 leaves ONE spare seat, and
    # the freshest trending row takes it
    assert by_class(runtime)[c2.CLASS_FOMO_TREND] == {"T0"}
    assert runtime.produced_by_class[c2.CLASS_FOMO_TREND] == 1
    runtime.produce(now=now + 301)      # at the threshold: no spare seat
    assert runtime.produced_by_class[c2.CLASS_FOMO_TREND] == 1
    assert "TOLD" not in runtime.queue


def test_trending_retention_rides_the_real_attacher(cfg, monkeypatch):
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    now = time.time()
    fomo.seed_token(scanner, fomo.MINT_TRACKED)
    fomo.seed_token(scanner, fomo.MINT_TRACKED2)
    fomo.seed_token(scanner, fomo.MINT_TRACKED3)
    fomo.ingest(cfg, "trending", [fomo.ranked_row(fomo.MINT_TRACKED)],
                source_at=now - 30, received_at=now - 20)
    fomo.ingest(cfg, "graduated", [fomo.ranked_row(fomo.MINT_TRACKED2)],
                source_at=now - 30, received_at=now - 19)
    fomo.ingest(cfg, "trending", [fomo.ranked_row(fomo.MINT_TRACKED3)],
                source_at=now - 4000, received_at=now - 3990)   # stale
    fomo.ingest(cfg, "trending", [fomo.ranked_row(fomo.MINT_FOMO_ONLY)],
                source_at=now - 30, received_at=now - 18)       # untracked
    runtime = producer_runtime(cfg, scanner, fomo_on=True)

    runtime.fomo.attach_cycle(now=now)

    assert runtime.fomo.trending_latest == {fomo.MINT_TRACKED: now - 20}
    runtime.produce(now=now)
    assert by_class(runtime)[c2.CLASS_FOMO_TREND] == {fomo.MINT_TRACKED}


# --------------------------------------------------- the displacement proof


def displacement_scenario(cfg, monkeypatch):
    """REAL producers running — positions + pending + mentions + watch +
    trending retention — against a 30-candidate scan-seam flood into a
    12-bound queue. No direct queue stuffing anywhere."""
    scanner = rt.offline_scanner(cfg, monkeypatch, top_n=5)
    calls = rt.wire_enrich_sources(monkeypatch)
    now = time.time()
    for mint in ("POS1", "POS2", "PEND1", "SL1", "XM1"):
        rt.seed_token(scanner, mint)
    for i in range(6):
        rt.seed_token(scanner, f"T{i}")
    candidates = [f"C{i:02d}" for i in range(30)]
    for mint in candidates:
        rt.seed_token(scanner, mint)
    runtime = producer_runtime(
        cfg, scanner, bound=12, per_cycle=2, fomo_on=True,
        positions_fn=lambda: {"POS1", "POS2"},
        pending_fn=lambda: {"PEND1"},
        trader=FakeTrader(second_look={
            "SL1": {"leader_px": 1.0, "t": now, "wallet": "w"}}),
        kolbook=FakeKolbook({"XM1": {"cate": now - 30}}))
    runtime.fomo.trending_latest = {f"T{i}": now - 1 - i for i in range(6)}

    runtime.produce(now=now)
    for mint in candidates:
        runtime.submit(mint)            # the scan seam, the real class 3
    return runtime, scanner, calls, now


def assert_displacement_core(runtime):
    classes = by_class(runtime)
    assert classes[c2.CLASS_POSITION] == {"POS1", "POS2"}
    assert classes[c2.CLASS_PENDING] == {"PEND1"}
    assert len(runtime.queue) == runtime.queue.bound
    # sheds hit the lowest classes only — never 1-2
    assert set(runtime.queue.shed_by_class) <= {
        c2.CLASS_CANDIDATE, c2.CLASS_MENTION, c2.CLASS_WATCHLIST,
        c2.CLASS_FOMO_TREND}
    assert c2.CLASS_POSITION not in runtime.queue.shed_by_class
    assert c2.CLASS_PENDING not in runtime.queue.shed_by_class


def test_displacement_with_real_producers(cfg, monkeypatch):
    runtime, scanner, calls, now = displacement_scenario(cfg, monkeypatch)
    assert_displacement_core(runtime)
    assert runtime.queue.shed_by_class == {
        c2.CLASS_FOMO_TREND: 1, c2.CLASS_WATCHLIST: 1,
        c2.CLASS_MENTION: 1, c2.CLASS_CANDIDATE: 21}
    assert runtime.produced_by_class == {
        c2.CLASS_POSITION: 2, c2.CLASS_PENDING: 1, c2.CLASS_MENTION: 1,
        c2.CLASS_WATCHLIST: 1, c2.CLASS_FOMO_TREND: 1}

    run(runtime._cycle())               # classes 1-2 serve FIRST, for real

    assert set(calls["rug"]) == {"POS1", "POS2", "PEND1", "C00", "C01"}
    assert scanner.tokens["POS1"].roundtrip_pct == 96.0
    assert scanner.tokens["PEND1"].roundtrip_pct == 96.0
    assert_displacement_core_after_serve(runtime)


def assert_displacement_core_after_serve(runtime):
    classes = by_class(runtime)
    assert c2.CLASS_POSITION not in classes and c2.CLASS_PENDING \
        not in classes                  # served, not shed
    assert c2.CLASS_POSITION not in runtime.queue.shed_by_class
    assert c2.CLASS_PENDING not in runtime.queue.shed_by_class


# ------------------------------------------------- dark parity + isolation


def test_disabled_flag_builds_zero_producers(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    cfg._d["category2"] = {"enabled": False}

    def explode():
        raise AssertionError("dark producer called a provider fn")

    runtime = c2.Category2Runtime(
        cfg, scanner, positions_fn=explode, pending_fn=explode,
        trader=ExplodingProvider(), kolbook=ExplodingProvider())
    assert runtime.fomo is None
    assert runtime.produce(now=time.time()) == 0
    assert len(runtime.queue) == 0
    assert set(runtime.produced_by_class.values()) == {0}
    assert runtime.producer_errors == 0


def test_producer_crash_counted_scrubbed_never_raised(cfg, monkeypatch):
    secret = "PRODUCER-SECRET-KEY-424242"
    cfg._d["gmgn_key"] = secret
    scanner = rt.offline_scanner(cfg, monkeypatch)
    rt.seed_token(scanner, "PEND1")

    def poisoned():
        raise RuntimeError(f"provider down {secret}")

    runtime = producer_runtime(cfg, scanner, positions_fn=poisoned,
                               pending_fn=lambda: {"PEND1"})
    runtime.produce(now=time.time())
    assert runtime.producer_errors == 1
    assert "provider down" in runtime.last_error
    assert secret not in runtime.last_error
    # the broken producer cost only its own class: pending still flowed
    assert by_class(runtime) == {c2.CLASS_PENDING: {"PEND1"}}


def test_produce_runs_on_the_runtime_cycle(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    rt.wire_enrich_sources(monkeypatch)
    rt.seed_token(scanner, "P1")
    runtime = producer_runtime(cfg, scanner, positions_fn=lambda: {"P1"})
    run(runtime._cycle())               # nothing submitted by hand
    assert runtime.produced_by_class[c2.CLASS_POSITION] == 1
    assert scanner.tokens["P1"].roundtrip_pct == 96.0
    assert runtime.served == 1


def test_health_carries_produced_and_conflict_counters(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    rt.seed_token(scanner, "PEND1")
    runtime = producer_runtime(cfg, scanner,
                               pending_fn=lambda: {"PEND1"})
    runtime.produce(now=time.time())
    payload = runtime.health_payload()
    assert payload["counters"]["produced_by_class"]["pending"] == 1
    assert payload["counters"]["conflicts_recorded"] == 0
    runtime.write_health()              # the block survives the size law
    with open(f"{cfg.data_dir}/category2-health.json",
              encoding="utf-8") as fh:
        snapshot = json.load(fh)
    assert snapshot["counters"]["produced_by_class"]["pending"] == 1


# ------------------------------------------------ ConflictRing production


def fresh_incumbent(scanner, mint, now):
    tok = rt.seed_token(scanner, mint)
    observation = MarketObservation.build(
        source="dex-pairs", received_at=now - 5,
        fields={"price_usd": 1.0, "liquidity_usd": 50_000.0,
                "vol_m5": 5_000.0, "pair_address": f"PAIR-{mint}",
                "dex": "test"})
    from memehound.scanner import apply_market_observation
    apply_market_observation(tok, observation, now=now - 5,
                             conflicts=scanner.conflict_sink)
    assert tok.market_src == "dex-pairs"
    return tok


def challenge(scanner, tok, now, *, price, provider_at=None, source):
    from memehound.scanner import apply_market_observation
    observation = MarketObservation.build(
        source=source, received_at=now - 1,
        provider_at=now - 2 if provider_at is None else provider_at,
        fields={"price_usd": price})
    return apply_market_observation(tok, observation, now=now,
                                    conflicts=scanner.conflict_sink)


def test_material_fresh_fresh_refusal_records_both_sides(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()
    tok = fresh_incumbent(scanner, "CONF", now)

    result = challenge(scanner, tok, now, price=2.0, source="fomo:trending")

    assert result.rejected_reason == "evidence-only-source"
    assert tok.price_usd == 1.0         # the refusal itself still held
    ring_rows = scanner.conflict_ring.conflicts("CONF")
    assert len(ring_rows) == 1
    row = ring_rows[0].to_dict()
    assert row["field"] == "price_usd"
    assert row["incumbent"]["value"] == 1.0
    assert row["incumbent"]["provider"] == "dexscreener"
    assert row["incumbent"]["receipt_ts"] > 0
    assert row["challenger"]["value"] == 2.0
    assert row["challenger"]["provider"] == "fomo"
    assert row["challenger"]["provider_ts"] == pytest.approx(now - 2)
    assert scanner.conflict_sink.recorded == 1

    ledger_path = f"{cfg.data_dir}/evidence-conflicts.jsonl"
    with open(ledger_path, encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh]
    assert rows and rows[-1]["mint"] == "CONF"
    assert rows[-1]["field"] == "price_usd"


def test_non_conflict_refusals_record_nothing(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()

    sub = fresh_incumbent(scanner, "SUB", now)
    challenge(scanner, sub, now, price=1.2, source="fomo:trending")

    stale_ch = fresh_incumbent(scanner, "STALECH", now)
    challenge(scanner, stale_ch, now, price=2.0, provider_at=now - 400,
              source="fomo:trending")

    zero = fresh_incumbent(scanner, "ZERO", now)
    challenge(scanner, zero, now, price=0.0, source="fomo:trending")

    unknown = Token(mint="NOVAL")
    unknown.seen_at = now
    unknown._pair_market_seen_at = now
    scanner.tokens["NOVAL"] = unknown
    challenge(scanner, unknown, now, price=2.0, source="fomo:trending")

    stale_inc = fresh_incumbent(scanner, "STALEINC", now - 4000)
    challenge(scanner, stale_inc, now, price=2.0, source="fomo:trending")

    identity = fresh_incumbent(scanner, "IDENT", now)
    from memehound.scanner import apply_market_observation
    result = apply_market_observation(
        identity,
        MarketObservation.build(
            source="gmgn-hot-1h", received_at=now - 1, provider_at=now - 2,
            fields={"pair_address": "OTHER-PAIR", "dex": "orca"}),
        now=now, conflicts=scanner.conflict_sink)
    assert result.rejected_reason == "untrusted-pair-source"

    assert scanner.conflict_sink.recorded == 0
    for mint in ("SUB", "STALECH", "ZERO", "NOVAL", "STALEINC", "IDENT"):
        assert scanner.conflict_ring.conflicts(mint) == (), mint
    assert not (
        __import__("os").path.exists(
            f"{cfg.data_dir}/evidence-conflicts.jsonl"))


def test_ring_capped_per_mint_and_ledger_byte_capped(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()
    tok = fresh_incumbent(scanner, "CAPPED", now)
    scanner.conflict_sink.ledger = ConflictLedger(
        f"{cfg.data_dir}/evidence-conflicts.jsonl", max_bytes=1500)
    for i in range(12):
        challenge(scanner, tok, now, price=2.0 + i, source="fomo:trending")
    ring_rows = scanner.conflict_ring.conflicts("CAPPED")
    assert len(ring_rows) == 8          # the Phase A cap holds in prod
    assert ring_rows[-1].to_dict()["challenger"]["value"] == 13.0
    assert scanner.conflict_sink.recorded == 12
    import os
    base = f"{cfg.data_dir}/evidence-conflicts.jsonl"
    sizes = [os.path.getsize(p) for p in (base, base + ".1")
             if os.path.exists(p)]
    assert sizes and all(size <= 1500 for size in sizes)


def test_conflict_recorded_through_real_fomo_attach(cfg, monkeypatch):
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    now = time.time()
    tok = fomo.seed_token(scanner, fomo.MINT_TRACKED)
    from memehound.scanner import apply_market_observation
    apply_market_observation(tok, MarketObservation.build(
        source="dex-pairs", received_at=now - 5,
        fields={"pair_address": tok.pair_address, "price_usd": 1.0}),
        now=now)
    # row equals the incumbent on every field except price (2.0 vs 1.0):
    # exactly one material fresh-fresh disagreement. Received AFTER the
    # dex row: since round 2 (2026-09-09) an older receipt is refused as
    # "older-receipt", never recorded as a conflict. Cold re-attack
    # 2026-09-10 (S5): a row the provider STAMPED before the dex receipt
    # is older data too ("older-provider"), so a first row at source_at
    # -30 records nothing; the disagreement is a row stamped after it
    from memehound.fomo_discovery import FomoDiscoveryStore
    store = FomoDiscoveryStore(fomo.store_path(cfg))   # one live collector
    attacher = fomo.make_attacher(cfg, scanner)
    stale = fomo.ranked_row(fomo.MINT_TRACKED, price=2.0, mcap="400000",
                            liq="50000", vol5m=5_000, chg5m=0.03)
    fomo.ingest(cfg, "trending", [stale], source_at=now - 30,
                received_at=now - 3, store=store)
    attacher.attach_cycle(now=now - 2.5)
    assert tok.fomo_price_usd == 2.0    # the evidence still attached
    assert scanner.conflict_ring.conflicts(fomo.MINT_TRACKED) == ()
    row = fomo.ranked_row(fomo.MINT_TRACKED, price=2.0, mcap="400000",
                          liq="50000", vol5m=5_000, chg5m=0.03)
    fomo.ingest(cfg, "trending", [row], source_at=now - 4,
                received_at=now - 2, store=store)
    store.close()

    attacher.attach_cycle(now=now)

    assert tok.fomo_price_usd == 2.0    # the evidence still attached
    assert tok.price_usd == 1.0         # the canonical refusal still held
    ring_rows = scanner.conflict_ring.conflicts(fomo.MINT_TRACKED)
    fields = {conflict.to_dict()["field"] for conflict in ring_rows}
    assert fields == {"price_usd"}
    assert scanner.conflict_sink.recorded == 1


def test_shadow_record_carries_conflicts_end_to_end(cfg, monkeypatch):
    cfg._d["category2"] = {"enabled": True, "enrichment_offloaded": False,
                           "evidence_shadow": True, "queue_bound": 64}
    scanner = rt.offline_scanner(cfg, monkeypatch)
    now = time.time()
    tok = fresh_incumbent(scanner, "SHCONF", now)
    challenge(scanner, tok, now, price=2.0, source="fomo:trending")

    from memehound.evidence_shadow import EvidenceShadow
    shadow = EvidenceShadow(cfg, scanner)
    shadow.enqueue([("SHCONF", tok.score or 0.0, tok.verdict or "", 1,
                     ("pinned",), 0)])
    assert shadow.assemble_pending(now=now) == 1
    record = shadow.latest["SHCONF"]
    assert record.conflicts
    conflict = record.conflicts[0]
    assert conflict["field"] == "price_usd"
    assert conflict["incumbent"]["provider"] == "dexscreener"
    assert conflict["challenger"]["provider"] == "fomo"
    json.dumps(record.to_dict())        # ships through the capped ledger


# ------------------------------------------------------ feed-telemetry relay


NEW_FEED_FIELDS = {
    "reconnects": 3, "subscribe_acks": 7, "acks_pending": 2,
    "resubscriptions": 1, "active_topics": 4, "silent_topics": 6,
    "last_retry_delay_s": 2.5, "next_retry_at": 1_756_700_000.25,
    "rate_limited": None, "socket_count": 2, "connected_sockets": 2,
}


def write_stats_snapshot(cfg, stats, *, updated_at):
    path = fomo.snapshot_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": 1, "status": "connected",
               "started_at": updated_at - 60, "updated_at": updated_at,
               "subscriptions": [], "observations": {}, "stats": stats}
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_feed_meta_relays_verbatim_when_present(cfg, monkeypatch):
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    now = time.time()
    write_stats_snapshot(cfg, {"accepted": 5, "out_of_order": 0,
                               **NEW_FEED_FIELDS}, updated_at=now - 2)
    runtime = producer_runtime(cfg, scanner, fomo_on=True)
    runtime.fomo.attach_cycle(now=now)
    feed = runtime.fomo.health_fragment(now=now)["feed"]
    assert json.dumps(feed, sort_keys=True) == \
        json.dumps(NEW_FEED_FIELDS, sort_keys=True)     # byte-exact
    assert "accepted" not in feed       # only allowlisted relay fields ride

    runtime.write_health(now=now)
    with open(f"{cfg.data_dir}/category2-health.json",
              encoding="utf-8") as fh:
        snapshot = json.load(fh)
    assert snapshot["fomo"]["feed"]["reconnects"] == 3
    assert snapshot["fomo"]["feed"]["rate_limited"] is None


def test_feed_meta_absent_fields_stay_absent(cfg, monkeypatch):
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    now = time.time()
    # today's deployed snapshot shape — the sibling's fields not yet there
    write_stats_snapshot(cfg, {"accepted": 9, "out_of_order": 1,
                               "parse_errors": 0, "reconnects": 2,
                               "server_errors": 0}, updated_at=now - 2)
    attacher = fomo.make_attacher(cfg, scanner)
    attacher.attach_cycle(now=now)
    feed = attacher.health_fragment(now=now)["feed"]
    assert feed == {"reconnects": 2}    # present relays; absent stays out
    for field in NEW_FEED_FIELDS:
        if field != "reconnects":
            assert field not in feed    # unknown is not zero

    # no stats block at all: no feed block at all
    path = fomo.snapshot_path(cfg)
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["stats"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    attacher.attach_cycle(now=now)
    assert "feed" not in attacher.health_fragment(now=now)


def test_feed_meta_planted_token_never_lands_in_health(cfg, monkeypatch):
    secret = "FEED-PLANTED-KEY-135790"
    cfg._d["gmgn_key"] = secret
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    now = time.time()
    write_stats_snapshot(cfg, {"error": secret, "last_error": secret,
                               "reconnects": secret,     # forged type
                               "subscribe_acks": 4}, updated_at=now - 2)
    runtime = producer_runtime(cfg, scanner, fomo_on=True)
    runtime.fomo.attach_cycle(now=now)
    fragment = runtime.fomo.health_fragment(now=now)
    assert fragment["feed"] == {"subscribe_acks": 4}
    assert secret not in json.dumps(fragment)

    runtime.write_health(now=now)
    with open(f"{cfg.data_dir}/category2-health.json",
              encoding="utf-8") as fh:
        raw = fh.read()
    assert secret not in raw
