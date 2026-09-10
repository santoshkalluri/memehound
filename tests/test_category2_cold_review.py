"""Category 2 cold-review closure (2026-09-10). A cold adversarial review
of "the bot's picture of each coin is live, honest, traceable" named
seven paths; each test here injected the fault on the real classes and
went red before its fix landed.

F1  per-mint conflict ring flooded by identity/text and window-jitter
    "conflicts" (dex "gecko" placeholder, pump/pumpfun, name, vol_m5...)
    until the price/liquidity conflict was evicted before the record froze.
F2  the record's market.fomo block stamped market_cap_usd with the LAST
    row's receipt while the value came from an older trending row.
F3  a newer receipt with an OLDER provider time replaced a fresher
    reading (Fomo trending source_at -200 s over a ws tick at -10 s).
F4  the candidate class (3, the scan seam) had no health row.
F5  evidence retention was rate-dependent and un-floored.
F6  write_union over an unstamped legacy set popped the field's lineage.
F7  top10 clear-then-fallback regressed to a reading older than the one
    just cleared.
"""
import asyncio
import json
import os
import time

import pytest

import test_category2_runtime as rt
import test_fomo_evidence as fomo
from test_category2_enrichment_provenance import providers  # noqa: F401
from memehound.discovery_contract import (
    ConflictLedger, ConflictRing, FieldProvenance, FieldState,
    MarketAuthority, merge_provenance,
)
from memehound.field_provenance import (
    refusal_counts, snapshot_fields, write_fields, write_union,
)
from memehound.models import Token

MINT = fomo.MINT_TRACKED


def run(coro):
    return asyncio.run(coro)


def _prov(value, *, provider, provider_ts, receipt_ts,
          state=FieldState.FRESH):
    return FieldProvenance(value=value, provider=provider,
                           provider_ts=provider_ts, receipt_ts=receipt_ts,
                           state=state, authority=MarketAuthority.CANONICAL_PAIR)


# ------------------------------------------------------------------ F1


def test_identity_flood_never_evicts_a_price_conflict_from_the_frozen_record(
        cfg, monkeypatch):
    from memehound.evidence_shadow import EvidenceShadow
    from memehound.scanner import ConflictSink
    scanner = rt.offline_scanner(cfg, monkeypatch)
    tok = rt.seed_token(scanner, "FLOOD")
    sink = ConflictSink(ConflictRing(), ConflictLedger(os.devnull))
    scanner.conflict_ring, scanner.conflict_sink = sink.ring, sink
    now = time.time()
    # one genuine two-story price disagreement, fresh vs fresh
    assert write_fields(tok, {"price_usd": 1.0}, source="dex-pairs",
                        received_at=now - 4, now=now, conflicts=sink)
    assert write_fields(tok, {"price_usd": 2.0}, source="gecko-new",
                        received_at=now - 3, now=now, conflicts=sink)
    assert [c.field for c in sink.ring.conflicts("FLOOD")] == ["price_usd"]
    # then 20 identity/text mismatches and 20 window-jitter deltas land
    for i in range(20):
        src = "dex-pairs" if i % 2 else "gecko-new"
        write_fields(tok, {"dex": "pumpfun" if i % 2 else "gecko",
                           "name": f"Coin {i}"},
                     source=src, received_at=now - 2 + i * 0.01, now=now,
                     conflicts=sink)
        write_fields(tok, {"vol_m5": 1_000.0 * (i + 1),
                           "chg_m5": 5.0 * (i + 1)},
                     source=src, received_at=now - 2 + i * 0.01, now=now,
                     conflicts=sink)
    fields = [c.field for c in sink.ring.conflicts("FLOOD")]
    assert "price_usd" in fields
    assert not {"dex", "name", "vol_m5", "chg_m5"} & set(fields)
    # and the frozen evidence record still carries it
    shadow = EvidenceShadow(cfg, scanner)
    entry = ("FLOOD", tok.score, tok.verdict, 1, (),
             scanner.observation_generation("FLOOD"))
    shadow.enqueue(shadow.capture_context((entry,)))
    shadow.assemble_pending(now=now)
    frozen = [c["field"] for c in shadow.latest["FLOOD"].conflicts]
    assert "price_usd" in frozen


def test_latest_conflict_per_field_survives_a_flood_of_other_real_fields():
    ring = ConflictRing()
    price = merge_provenance("price_usd", _prov(1.0, provider="dexscreener",
                                                provider_ts=None,
                                                receipt_ts=100.0),
                             _prov(2.0, provider="geckoterminal",
                                   provider_ts=None, receipt_ts=101.0),
                             now=101.0).conflict
    assert price is not None
    ring.note("M", price)
    # 20 genuine liquidity/mcap/fdv/vol_h24 conflicts push through the
    # 8-deep ring; the price conflict is retained per (mint, field)
    for i in range(20):
        field = ("liquidity_usd", "market_cap_usd", "fdv", "vol_h24")[i % 4]
        conflict = merge_provenance(
            field, _prov(1_000.0, provider="dexscreener", provider_ts=None,
                         receipt_ts=100.0 + i),
            _prov(9_000.0 + i, provider="geckoterminal", provider_ts=None,
                  receipt_ts=101.0 + i), now=102.0 + i).conflict
        assert conflict is not None
        ring.note("M", conflict)
    held = ring.conflicts("M")
    assert any(c.field == "price_usd" for c in held)
    assert len(held) <= 8 + 16
    assert [c.noted_at for c in held] == sorted(c.noted_at for c in held)
    # per-field memory is bounded: 16 fields per mint, oldest-noted first
    for i in range(30):
        ring.note("B", merge_provenance(
            f"gmgn_field_{i}", _prov(1.0, provider="dexscreener",
                                     provider_ts=None, receipt_ts=1.0 + i),
            _prov(2.0, provider="geckoterminal", provider_ts=None,
                  receipt_ts=2.0 + i), now=3.0 + i).conflict)
    assert len(ring.conflicts("B")) <= 16


def test_one_conflict_threshold_and_excluded_fields_are_shared():
    from memehound import discovery_contract as dc, scanner
    assert scanner.CONFLICT_MATERIAL_REL_DELTA == dc.CONFLICT_MATERIAL_REL_DIFF
    assert set(scanner._CONFLICT_IDENTITY_FIELDS) <= set(
        dc.CONFLICT_EXCLUDED_FIELDS)
    for field in ("dex", "name", "symbol", "socials", "pair_address",
                  "vol_m5", "chg_m5", "buys_m5", "chg_h1"):
        assert field in dc.CONFLICT_EXCLUDED_FIELDS, field
    for field in ("price_usd", "liquidity_usd", "market_cap_usd", "fdv",
                  "vol_h24"):
        assert field not in dc.CONFLICT_EXCLUDED_FIELDS, field


def test_gecko_never_writes_a_placeholder_dex_and_pump_aliases_normalise():
    from memehound import sources
    row = {"attributes": {"name": "X / SOL", "base_token_price_usd": "1",
                          "reserve_in_usd": "100", "address": "POOL"},
           "relationships": {"base_token": {"data": {"id": "solana_MINTX"}},
                             "dex": {"data": {"id": "pump-fun"}}}}
    _mint, fields = sources._gecko_pool_row(row)
    assert fields["dex"] == "pumpfun"
    del row["relationships"]["dex"]
    _mint, fields = sources._gecko_pool_row(row)
    assert fields["dex"] == ""                 # unknown, never "gecko"
    assert sources.normalize_dex("pump") == "pumpfun"
    assert sources.normalize_dex("Pump.fun") == "pumpfun"
    assert sources.normalize_dex("gecko") == ""
    assert sources.normalize_dex("pumpswap") == "pumpswap"
    assert sources.normalize_dex(None) == ""
    assert sources._rank_fields({"exchange": "pump"}, "gmgn-hot-1h")["dex"] \
        == "pumpfun"
    assert sources._apply_pool_fields({"exchange": "pump"})["dex"] == "pumpfun"


# ------------------------------------------------------------------ F2


def _attach_ws_trending_ws(cfg, monkeypatch, *, now):
    from memehound.fomo_discovery import FomoDiscoveryStore
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    tok = fomo.seed_token(scanner, MINT, seen=now - 300)
    store = FomoDiscoveryStore(fomo.store_path(cfg))   # a live collector
    attacher = fomo.make_attacher(cfg, scanner)         # keeps the WAL alive
    fomo.write_snapshot(cfg, {MINT: fomo.ws_row(
        3.0, event_at=now - 60, received_at=now - 58)}, updated_at=now - 57)
    attacher.attach_cycle(now=now - 50)
    row = fomo.ranked_row(MINT, price=2.9, mcap="400000", liq="50000")
    fomo.ingest(cfg, "trending", [row], source_at=now - 40,
                received_at=now - 38, store=store)
    attacher.attach_cycle(now=now - 30)
    store.close()
    fomo.write_snapshot(cfg, {MINT: fomo.ws_row(
        3.1, event_at=now - 12, received_at=now - 10)}, updated_at=now - 9)
    attacher.attach_cycle(now=now)
    assert tok.fomo_price_usd == 3.1
    assert tok.fomo_received_at == now - 10
    assert tok.fomo_market_cap_usd == 400_000.0
    return scanner, tok


def test_fomo_block_pairs_each_value_with_its_own_receipt(cfg, monkeypatch):
    from memehound.evidence_shadow import EvidenceShadow
    now = time.time()
    scanner, tok = _attach_ws_trending_ws(cfg, monkeypatch, now=now)
    shadow = EvidenceShadow(cfg, scanner)
    entry = (MINT, tok.score, tok.verdict, 1, (),
             scanner.observation_generation(MINT))
    # frozen (production) path and the live diagnostic path agree
    shadow.enqueue(shadow.capture_context((entry,)))
    shadow.assemble_pending(now=now)
    frozen = shadow.latest[MINT].market["fomo"]
    shadow.enqueue((entry,))
    shadow.assemble_pending(now=now)
    live = shadow.latest[MINT].market["fomo"]
    for block in (frozen, live):
        mcap = block["market_cap_usd"]
        assert mcap["value"] == 400_000.0
        assert mcap["received_at"] == now - 38      # its OWN receipt
        assert mcap["source_at"] == now - 40
        assert mcap["source"] == "fomo"
        price = block["price_usd"]
        assert price["value"] == 3.1
        assert price["received_at"] == now - 10
        assert price["source_at"] == now - 12
        assert block["liquidity_usd"]["received_at"] == now - 38
        # the block-level stamps describe the latest attach only
        assert block["source"] == "fomo:ws"
        assert block["received_at"] == now - 10
        assert block["source_at"] == now - 12
    saved = json.loads(open(os.path.join(cfg.data_dir,
                                         "evidence-shadow.jsonl")).readline())
    assert saved["market"]["fomo"]["market_cap_usd"]["received_at"] == now - 38


# ------------------------------------------------------------------ F3


def test_newer_receipt_with_older_provider_time_is_refused():
    before = refusal_counts().get("older-provider", 0)
    incumbent = _prov(3.0, provider="fomo", provider_ts=990.0,
                      receipt_ts=995.0)
    challenger = _prov(2.0, provider="fomo", provider_ts=800.0,
                       receipt_ts=999.0)
    result = merge_provenance("fomo_price_usd", incumbent, challenger,
                              now=1000.0)
    assert not result.accepted
    assert result.reason == "older-provider"
    assert result.conflict is None
    # equal provider time (the same row again) and a missing provider
    # time on either side stay admitted
    assert merge_provenance("fomo_price_usd", incumbent,
                            _prov(2.0, provider="fomo", provider_ts=990.0,
                                  receipt_ts=999.0), now=1000.0).accepted
    assert merge_provenance("fomo_price_usd", incumbent,
                            _prov(2.0, provider="fomo", provider_ts=None,
                                  receipt_ts=999.0), now=1000.0).accepted
    # the field writer counts it by reason
    tok = Token("M")
    assert write_fields(tok, {"fomo_price_usd": 3.0}, source="fomo:ws",
                        received_at=995.0, provider_at=990.0, now=1000.0)
    assert not write_fields(tok, {"fomo_price_usd": 2.0},
                            source="fomo:trending", received_at=999.0,
                            provider_at=800.0, now=1000.0)
    assert tok.fomo_price_usd == 3.0
    assert refusal_counts()["older-provider"] == before + 1


def test_trending_row_with_older_source_time_cannot_replace_a_ws_tick(
        cfg, monkeypatch):
    from memehound.fomo_discovery import FomoDiscoveryStore
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    now = time.time()
    tok = fomo.seed_token(scanner, MINT, seen=now - 300)
    store = FomoDiscoveryStore(fomo.store_path(cfg))
    attacher = fomo.make_attacher(cfg, scanner)
    fomo.write_snapshot(cfg, {MINT: fomo.ws_row(
        3.0, event_at=now - 10, received_at=now - 8)}, updated_at=now - 7)
    attacher.attach_cycle(now=now - 5)
    row = fomo.ranked_row(MINT, price=2.0, mcap="400000", liq="50000")
    fomo.ingest(cfg, "trending", [row], source_at=now - 200,
                received_at=now - 1, store=store)
    attacher.attach_cycle(now=now)
    store.close()
    assert tok.fomo_price_usd == 3.0
    assert tok.fomo_source_at == now - 10
    assert tok.fomo_received_at == now - 8
    assert tok.fomo_source == "fomo:ws"
    # fields the ws tick never carried still attach, with their own stamps
    assert tok.fomo_market_cap_usd == 400_000.0
    lineage = snapshot_fields(tok, ["fomo_market_cap_usd"], now=now)
    assert lineage["fomo_market_cap_usd"]["provider_ts"] == now - 200


# ------------------------------------------------------------------ F4


def test_candidate_class_has_a_health_row_with_seam_ages(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    rt.wire_enrich_sources(monkeypatch)
    rt.seed_token(scanner, "CAND")
    runtime = make = rt.make_runtime(cfg, scanner)
    base = time.time()
    fresh = runtime.health_payload(now=base)["classes"]["candidate"]
    assert fresh["armed"] is True
    assert fresh["submitted"] == 0 and fresh["served"] == 0
    assert fresh["last_submitted_age_s"] is None
    assert fresh["last_served_age_s"] is None
    assert runtime.submit("CAND", now=base - 30) == "admitted"
    row = runtime.health_payload(now=base)["classes"]["candidate"]
    assert row["submitted"] == 1
    assert row["last_submitted_age_s"] == pytest.approx(30.0, abs=0.01)
    assert row["last_served_age_s"] is None
    run(runtime._cycle())
    row = runtime.health_payload(now=time.time())["classes"]["candidate"]
    assert row["served"] == 1
    assert row["last_served_age_s"] is not None
    assert row["last_served_age_s"] < 5.0
    # the seam is not a producer: never listed as starved
    assert "candidate" not in runtime.health_payload(
        now=base + 100_000)["starved_classes"]
    assert make is runtime


# ------------------------------------------------------------------ F5


def _shadow(cfg, monkeypatch, **section):
    from memehound.evidence_shadow import EvidenceShadow
    cfg._d["category2"] = {"enabled": True, "evidence_shadow": True,
                           "queue_bound": 64, **section}
    scanner = rt.offline_scanner(cfg, monkeypatch)
    return EvidenceShadow(cfg, scanner)


def test_retention_is_floored_and_measured(cfg, monkeypatch):
    from memehound import config
    from memehound.evidence_shadow import (
        MAX_SHADOW_ROTATIONS, MIN_SHADOW_ROTATIONS)
    assert MIN_SHADOW_ROTATIONS == 4 and MAX_SHADOW_ROTATIONS == 48
    assert config.DEFAULTS["category2"]["evidence_shadow_min_minutes"] == 20
    shadow = _shadow(cfg, monkeypatch, evidence_shadow_rotations=1)
    assert shadow.ledger.rotations == 4              # floored, not refused
    now = time.time()
    health = shadow.health_fragment(now=now)
    assert health["oldest_record_age_s"] is None     # nothing on disk yet
    assert health["configured_rotations"] == 1
    assert health["effective_rotations"] == 4
    assert health["retention_floor_min"] == 20
    assert health["artifact_rate_bps"] is None
    shadow.ledger.append({"cycle": 1, "assembled_at": now - 100.0})
    shadow.ledger.append({"cycle": 2, "assembled_at": now - 50.0})
    assert shadow.health_fragment(now=now)["oldest_record_age_s"] \
        == pytest.approx(100.0, abs=0.01)
    # after a rotation the oldest generation is the one that answers
    shadow.ledger._rotate()
    shadow.ledger._size = 0
    shadow.ledger.append({"cycle": 3, "assembled_at": now - 10.0})
    assert shadow.health_fragment(now=now)["oldest_record_age_s"] \
        == pytest.approx(100.0, abs=0.01)


def test_min_minutes_raises_effective_rotations_with_the_measured_rate(
        cfg, monkeypatch):
    shadow = _shadow(cfg, monkeypatch, evidence_shadow_rotations=12,
                     evidence_shadow_max_bytes=4_000_000,
                     evidence_shadow_min_minutes=20)
    now = time.time()
    assert shadow.ledger.rotations == 12
    # 27 KB/s: 20 min needs 32.4 MB = 8.1 files -> 9 rotations (retained
    # bytes modelled at their worst, rotations x max_bytes — re-attack
    # S3), below the configured 12: nothing changes. Rate projections
    # need 300 s of history (S3: one lumpy first cycle must not
    # provision disk forever)
    shadow.artifact_bytes_written = 27_000 * 600
    shadow.rate_started_at = now - 600
    shadow._adjust_retention(now)
    assert shadow.ledger.rotations == 12
    # 47 KB/s: 20 min needs 56.4 MB = 14.1 files -> 15 rotations, above
    # the configured 12: raised
    shadow.artifact_bytes_written = 47_000 * 600
    shadow._adjust_retention(now)
    assert shadow.ledger.rotations == 15
    assert shadow.health_fragment(now=now)["effective_rotations"] == 15
    assert shadow.health_fragment(now=now)["artifact_rate_bps"] \
        == pytest.approx(47_000.0, rel=0.01)
    # the rate falling back never lowers what is already kept
    shadow.artifact_bytes_written = 1_000 * 600
    shadow._adjust_retention(now)
    assert shadow.ledger.rotations == 15
    # and an absurd rate is capped at the maximum
    shadow.artifact_bytes_written = 10_000_000 * 600
    shadow._adjust_retention(now)
    assert shadow.ledger.rotations == 48
    # too little history to measure: no adjustment yet
    fresh = _shadow(cfg, monkeypatch, evidence_shadow_rotations=12)
    fresh.artifact_bytes_written = 10_000_000
    fresh.rate_started_at = now - 5
    fresh._adjust_retention(now)
    assert fresh.ledger.rotations == 12


def test_retention_knobs_load_and_validate(tmp_path):
    import yaml
    from memehound import config
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"category2": {
        "evidence_shadow_rotations": 1, "evidence_shadow_min_minutes": 5}}),
        encoding="utf-8")
    loaded = config.load(str(path))
    assert loaded.category2.evidence_shadow_rotations == 1
    assert loaded.category2.evidence_shadow_min_minutes == 5
    path.write_text(yaml.safe_dump({"category2": {
        "evidence_shadow_min_minutes": 0}}), encoding="utf-8")
    with pytest.raises(ValueError, match="evidence_shadow_min_minutes"):
        config.load(str(path))


# ------------------------------------------------------------------ F6


def test_union_over_a_legacy_set_keeps_lineage_marked_partial():
    tok = Token("M")
    tok.gmgn_signal_types = {1, 2}          # legacy, unstamped
    assert write_union(tok, "gmgn_signal_types", {3}, source="gmgn-deep",
                       received_at=1_000.0, now=1_001.0)
    assert tok.gmgn_signal_types == {1, 2, 3}
    assert "gmgn_signal_types" in tok._field_provenance
    row = snapshot_fields(tok, ["gmgn_signal_types"], now=1_001.0)[
        "gmgn_signal_types"]
    assert row["value"] == [1, 2, 3]
    assert row["provider"] == "gmgn"
    assert row["receipt_ts"] == 1_000.0
    assert row["state"] != "unknown"
    assert row["lineage"] == "partial"
    # a later union over the now-stamped set keeps the marker (the old
    # members still have no receipt of their own)
    assert write_union(tok, "gmgn_signal_types", {4}, source="gmgn-deep",
                       received_at=1_010.0, now=1_011.0)
    row = snapshot_fields(tok, ["gmgn_signal_types"], now=1_011.0)[
        "gmgn_signal_types"]
    assert row["lineage"] == "partial"
    assert row["receipt_ts"] == 1_000.0      # retained members keep the
                                             # earliest receipt (unchanged)
    # a whole-set write from one response clears the marker
    assert write_fields(tok, {"gmgn_signal_types": {7}}, source="gmgn-deep",
                        received_at=1_020.0, now=1_021.0)
    row = snapshot_fields(tok, ["gmgn_signal_types"], now=1_021.0)[
        "gmgn_signal_types"]
    assert "lineage" not in row
    # an untracked overwrite still reads as unknown, never partial
    tok.gmgn_signal_types = {9}
    row = snapshot_fields(tok, ["gmgn_signal_types"], now=1_021.0)[
        "gmgn_signal_types"]
    assert row["state"] == "unknown" and "lineage" not in row


# ------------------------------------------------------------------ F7


def test_top10_fallback_never_regresses_past_the_cleared_reading(
        providers, cfg):
    enricher, tok, clock, values, _calls = providers
    cfg._d["gmgn"]["deep_ttl_s"] = 3_600      # the deep row stays cached
    run(enricher.enrich(tok))
    assert tok.top10_pct == 12.0 and tok.top10_src == "rpc"
    rpc_receipt = tok._field_provenance["top10_pct"].receipt_ts
    gmgn_receipt = tok._field_provenance["gmgn_top10_holder_rate"].receipt_ts
    assert gmgn_receipt < rpc_receipt
    # the holder read fails: the cached gmgn rate is OLDER than the
    # reading just cleared, so the slot stays an explicit unknown
    values["top10"] = None
    clock[0] += 700
    run(enricher.enrich(tok))
    assert tok.top10_pct is None
    assert tok.top10_src == ""
    row = snapshot_fields(tok, ["top10_pct"])["top10_pct"]
    assert row["value"] is None and row["provider"] == "rpc"
    # a NEWER gmgn rate (deep re-fetched after the clear) may cover
    cfg._d["gmgn"]["deep_ttl_s"] = 600
    clock[0] += 700
    run(enricher.enrich(tok))
    assert tok.top10_pct == 50.0
    assert tok.top10_src == "gmgn-deep-fallback"
    fallback = tok._field_provenance["top10_pct"]
    assert fallback.provider == "gmgn"
    assert fallback.receipt_ts == \
        tok._field_provenance["gmgn_top10_holder_rate"].receipt_ts
    assert fallback.receipt_ts > rpc_receipt


# =================================================================
# Cold re-attack 2026-09-10 (S3-S8). The reviewer re-ran the promise on
# the real classes after F1-F7 landed; each test below went red first.
#
# S3  retention floor beaten by a rate spike / a restart burst; a
#     negative evidence_shadow_min_minutes silently disabled the floor.
# S4  the per-field conflict map (16 slots) could evict the price
#     conflict: text/dict/set/window fields formed "conflicts".
# S5  the older-provider rule was blind when the incumbent carried no
#     provider stamp: data stamped before the incumbent's RECEIPT won.
# S6  diagnosis-only prepares (refused evidence rows) inflated the
#     health refusal counters.
# S7  fomo_block_number rode across attach rows in the record's block.
# S8  an older reading was admitted after an explicit unknown.
# =================================================================


def _simulate_retention(shadow, profile, *, step=30.0):
    """Drive the real adjuster with a (seconds, bytes/s) profile and
    return the WORST kept window (s) seen after the first retention
    period — the age of the youngest record the ledger could have
    dropped, modelled as rotations x max_bytes retained bytes."""
    max_bytes = shadow.ledger._max_bytes
    shadow.rate_started_at = 0.0
    shadow.artifact_bytes_written = 0
    samples = [(0.0, 0)]
    t, worst = 0.0, None
    for secs, bps in profile:
        for _ in range(int(secs // step)):
            t += step
            shadow.artifact_bytes_written += int(bps * step)
            samples.append((t, shadow.artifact_bytes_written))
            shadow._adjust_retention(t)
            retained = shadow.ledger.rotations * max_bytes
            oldest_offset = shadow.artifact_bytes_written - retained
            if oldest_offset <= 0:
                kept = t
            else:
                kept = None
                for (t0, b0), (t1, b1) in zip(samples, samples[1:]):
                    if b1 >= oldest_offset > b0:
                        kept = t - (t0 + (t1 - t0) * (oldest_offset - b0)
                                    / float(b1 - b0))
                        break
                assert kept is not None
            floor = min(t, shadow.retention_min_s)
            worst = floor - kept if worst is None else max(worst, floor - kept)
    return worst


def test_retention_survives_a_rate_spike_and_a_restart_burst(cfg, monkeypatch):
    # live numbers: ~27 KB/s baseline, spikes above 2x seen on busy runs
    shadow = _shadow(cfg, monkeypatch, evidence_shadow_rotations=12)
    assert _simulate_retention(shadow, [(3600, 27_000), (1200, 60_000)]) \
        <= 31.0                                   # one step of slack
    assert shadow.ledger.rotations >= 18          # 20 min at 60 KB/s
    # a long quiet run does not anchor the boot average below the spike
    shadow = _shadow(cfg, monkeypatch, evidence_shadow_rotations=12)
    assert _simulate_retention(shadow, [(4 * 3600, 27_000),
                                        (1200, 60_000)]) <= 31.0
    # a restart burst (200 KB/s for 50 s) then the normal rate: nothing
    # younger than the floor is ever dropped, and the burst does not
    # provision the maximum on its own
    shadow = _shadow(cfg, monkeypatch, evidence_shadow_rotations=12)
    assert _simulate_retention(shadow, [(60, 200_000), (1800, 27_000)]) \
        <= 31.0
    assert shadow.ledger.rotations < 48
    health = shadow.health_fragment(now=1860.0)
    assert health["artifact_rate_recent_bps"] == pytest.approx(27_000, rel=0.05)
    assert health["artifact_rate_bps"] < health["artifact_rate_recent_bps"] * 2


def test_retention_floor_knob_rejects_negatives_and_fractions(cfg, monkeypatch,
                                                              tmp_path):
    import yaml
    from memehound import config
    shadow = _shadow(cfg, monkeypatch, evidence_shadow_min_minutes=-5)
    assert shadow.retention_min_s == 20 * 60.0    # the default, not -300
    shadow = _shadow(cfg, monkeypatch, evidence_shadow_min_minutes=0.2)
    assert shadow.retention_min_s == 20 * 60.0
    shadow = _shadow(cfg, monkeypatch, evidence_shadow_min_minutes=5)
    assert shadow.retention_min_s == 300.0
    path = tmp_path / "config.yaml"
    for bad in (-5, 0.5):
        path.write_text(yaml.safe_dump({"category2": {
            "evidence_shadow_min_minutes": bad}}), encoding="utf-8")
        with pytest.raises(ValueError, match="evidence_shadow_min_minutes"):
            config.load(str(path))


# ------------------------------------------------------------------ S4


def test_material_conflicts_survive_text_set_and_window_fields():
    from memehound.discovery_contract import (
        CONFLICT_EXCLUDED_FIELDS, CONFLICT_RESERVED_FIELDS)
    from memehound.source_contract import FIELD_CONTRACTS
    assert CONFLICT_RESERVED_FIELDS == frozenset(
        {"price_usd", "liquidity_usd", "market_cap_usd", "fdv", "vol_h24"})
    assert {"whale_buy", "whale_net_sol", "dolphin_net_sol", "large_buyers",
            "flow_breadth", "tape_organic"} <= CONFLICT_EXCLUDED_FIELDS
    # a non-numeric value is never a conflict, whatever the field
    for field, a, b in (("phase", "pump", "dump"),
                        ("inflow_proven", {"w": 1.0}, {"w": 9.0}),
                        ("smart_buyers", {"a"}, {"b"}),
                        ("gmgn_signal_types", [1], [2])):
        result = merge_provenance(
            field, _prov(a, provider="tape", provider_ts=None, receipt_ts=100.0),
            _prov(b, provider="geckoterminal", provider_ts=None,
                  receipt_ts=101.0), now=101.0)
        assert result.accepted and result.conflict is None, field
    # 25 conflicts on other fields (every real multi-provider field that
    # can still conflict, then synthetic ones) never evict the price one
    ring = ConflictRing()
    price = merge_provenance("price_usd", _prov(1.0, provider="dexscreener",
                                                provider_ts=None,
                                                receipt_ts=100.0),
                             _prov(2.0, provider="geckoterminal",
                                   provider_ts=None, receipt_ts=101.0),
                             now=101.0).conflict
    assert price is not None
    ring.note("M", price)
    others = [f for f in FIELD_CONTRACTS
              if f not in CONFLICT_EXCLUDED_FIELDS
              and f not in CONFLICT_RESERVED_FIELDS
              and len(FIELD_CONTRACTS[f].providers) > 1]
    others += [f"other_{i}" for i in range(25)]
    noted = 0
    for i, field in enumerate(others):
        conflict = merge_provenance(
            field, _prov(1.0, provider="rpc", provider_ts=None,
                         receipt_ts=100.0 + i),
            _prov(2.0, provider="gmgn", provider_ts=None,
                  receipt_ts=101.0 + i), now=102.0 + i).conflict
        if conflict is not None:
            ring.note("M", conflict)
            noted += 1
    assert noted >= 25
    held = ring.conflicts("M")
    assert any(c.field == "price_usd" for c in held)
    assert len(held) <= 8 + 16
    # a newer conflict on the SAME reserved field still replaces it
    newer = merge_provenance("price_usd", _prov(1.0, provider="dexscreener",
                                                provider_ts=None,
                                                receipt_ts=500.0),
                             _prov(3.0, provider="geckoterminal",
                                   provider_ts=None, receipt_ts=501.0),
                             now=501.0).conflict
    ring.note("M", newer)
    prices = [c for c in ring.conflicts("M") if c.field == "price_usd"]
    assert len(prices) == 1 and prices[0].challenger.value == 3.0


# ------------------------------------------------------------------ S5


def test_provider_time_before_the_incumbent_receipt_is_refused():
    from memehound.discovery_contract import MarketObservation
    from memehound.scanner import apply_market_observation
    before = refusal_counts().get("older-provider", 0)
    incumbent = _prov(1.0, provider="fomo", provider_ts=None,
                      receipt_ts=970.0)                     # held since -30
    result = merge_provenance("fomo_price_usd", incumbent,
                              _prov(2.0, provider="fomo", provider_ts=800.0,
                                    receipt_ts=999.0), now=1000.0)
    assert not result.accepted and result.reason == "older-provider"
    # stamped at or after the incumbent's receipt: applies
    for provider_ts in (970.0, 975.0):
        assert merge_provenance("fomo_price_usd", incumbent,
                                _prov(2.0, provider="fomo",
                                      provider_ts=provider_ts,
                                      receipt_ts=999.0), now=1000.0).accepted
    # the reviewer's attack on the real attach path (t1 C)
    now = 1000.0
    tok = Token(MINT)
    first = MarketObservation.build(source="fomo:ranked-list",
                                    received_at=now - 30, provider_at=None,
                                    fields={"fomo_price_usd": 1.0})
    assert apply_market_observation(tok, first, now=now).supporting_applied
    second = MarketObservation.build(source="fomo:trending",
                                     received_at=now - 1, provider_at=now - 200,
                                     fields={"fomo_price_usd": 2.0})
    assert not apply_market_observation(tok, second, now=now).supporting_applied
    assert tok.fomo_price_usd == 1.0
    row = snapshot_fields(tok, ["fomo_price_usd"], now=now)["fomo_price_usd"]
    assert row["provider_ts"] is None and row["receipt_ts"] == now - 30
    assert refusal_counts()["older-provider"] == before + 1   # the writer path


# ------------------------------------------------------------------ S6


def test_diagnosis_only_prepares_never_count_as_refusals():
    from memehound.discovery_contract import MarketObservation
    from memehound.field_provenance import prepare_field
    from memehound.scanner import ConflictSink, apply_market_observation
    now = 1000.0
    tok = Token(MINT)
    dex = MarketObservation.build(source="dex-pairs", received_at=now - 2,
                                  fields={"price_usd": 1.0,
                                          "liquidity_usd": 1000.0,
                                          "pair_address": "P" * 32,
                                          "dex": "pumpfun"})
    apply_market_observation(tok, dex, now=now)
    sink = ConflictSink(ConflictRing(), ConflictLedger(os.devnull))
    before = refusal_counts()
    # an OLDER evidence-only Fomo row: refused as a source, never
    # writable — the diagnosis must not count an "older-receipt" refusal
    older = MarketObservation.build(source="fomo:trending",
                                    received_at=now - 3, provider_at=now - 3,
                                    fields={"price_usd": 5.0,
                                            "liquidity_usd": 100.0})
    result = apply_market_observation(tok, older, now=now, conflicts=sink)
    assert result.rejected_reason == "evidence-only-source"
    assert tok.price_usd == 1.0
    assert refusal_counts() == before
    # a NEWER fresh disagreement still records its conflicts (unchanged)
    newer = MarketObservation.build(source="fomo:trending",
                                    received_at=now - 1, provider_at=now - 1,
                                    fields={"price_usd": 5.0,
                                            "liquidity_usd": 100.0})
    apply_market_observation(tok, newer, now=now, conflicts=sink)
    assert {c.field for c in sink.ring.conflicts(MINT)} \
        == {"price_usd", "liquidity_usd"}
    assert refusal_counts() == before
    # the writer's own decisions still count
    decision = prepare_field(tok, "price_usd", 5.0, source="fomo:trending",
                             received_at=now - 3, now=now)
    assert not decision.accepted
    assert refusal_counts()["older-receipt"] == before["older-receipt"] + 1
    decision = prepare_field(tok, "price_usd", 5.0, source="fomo:trending",
                             received_at=now - 3, now=now, count=False)
    assert not decision.accepted
    assert refusal_counts()["older-receipt"] == before["older-receipt"] + 1


# ------------------------------------------------------------------ S7


def test_fomo_block_number_belongs_to_its_own_attach(cfg, monkeypatch):
    from memehound.evidence_shadow import EvidenceShadow
    from memehound.fomo_discovery import FomoDiscoveryStore
    now = time.time()
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    tok = fomo.seed_token(scanner, MINT, seen=now - 300)
    store = FomoDiscoveryStore(fomo.store_path(cfg))
    attacher = fomo.make_attacher(cfg, scanner)
    fomo.write_snapshot(cfg, {MINT: fomo.ws_row(
        1.0, event_at=now - 20, received_at=now - 19, block=100)},
        updated_at=now - 18)
    attacher.attach_cycle(now=now - 15)
    assert tok.fomo_block_number == 100
    row = fomo.ranked_row(MINT, price=1.2, mcap="1000", liq="500")
    fomo.ingest(cfg, "trending", [row], source_at=now - 5,
                received_at=now - 4, store=store)
    attacher.attach_cycle(now=now - 3)
    store.close()
    assert tok.fomo_price_usd == 1.2 and tok.fomo_source == "fomo:trending"
    shadow = EvidenceShadow(cfg, scanner)
    entry = (MINT, tok.score, tok.verdict, 1, (),
             scanner.observation_generation(MINT))
    shadow.enqueue(shadow.capture_context((entry,)))
    shadow.assemble_pending(now=now)
    frozen = shadow.latest[MINT].market["fomo"]
    shadow.enqueue((entry,))
    shadow.assemble_pending(now=now)
    live = shadow.latest[MINT].market["fomo"]
    for block in (frozen, live):
        # the latest attach (trending) carried no block: the block-level
        # stamp must not borrow the older ws row's
        assert block["source"] == "fomo:trending"
        assert block.get("block_number") is None
        assert "block_number" not in block["price_usd"]
    # a ws row as the latest attach: the block pairs with ITS price
    fomo.write_snapshot(cfg, {MINT: fomo.ws_row(
        1.5, event_at=now - 2, received_at=now - 1, block=101)},
        updated_at=now - 1)
    attacher.attach_cycle(now=now)
    shadow.enqueue(shadow.capture_context((entry,)))
    shadow.assemble_pending(now=now)
    block = shadow.latest[MINT].market["fomo"]
    assert block["source"] == "fomo:ws"
    assert block["block_number"] == 101
    assert block["price_usd"]["value"] == 1.5
    assert block["price_usd"]["block_number"] == 101
    assert block["market_cap_usd"]["value"] == 1000.0
    assert "block_number" not in block["market_cap_usd"]


# ------------------------------------------------------------------ S8


def test_explicit_unknown_keeps_the_receipt_of_the_clear():
    tok = Token("M")
    assert write_fields(tok, {"roundtrip_pct": 90.0}, source="jupiter",
                        received_at=990.0, now=1000.0)
    assert write_fields(tok, {"roundtrip_pct": None}, source="jupiter",
                        received_at=995.0, now=1000.0, clear_unknown=True)
    assert tok.roundtrip_pct is None
    before = refusal_counts()["older-receipt"]
    # the reviewer's t1 G: an older reading after the clear
    assert not write_fields(tok, {"roundtrip_pct": 80.0}, source="jupiter",
                            received_at=992.0, now=1000.0)
    assert tok.roundtrip_pct is None
    assert refusal_counts()["older-receipt"] == before + 1
    row = snapshot_fields(tok, ["roundtrip_pct"], now=1000.0)["roundtrip_pct"]
    assert row["value"] is None and row["receipt_ts"] == 995.0
    # a reading received after the clear applies
    assert write_fields(tok, {"roundtrip_pct": 70.0}, source="jupiter",
                        received_at=996.0, now=1000.0)
    assert tok.roundtrip_pct == 70.0
    # a clear received before the reading it would wipe is refused too
    assert not write_fields(tok, {"roundtrip_pct": None}, source="jupiter",
                            received_at=993.0, now=1000.0, clear_unknown=True)
    assert tok.roundtrip_pct == 70.0
    # a first-ever read (no prior clear) still applies, whatever its age
    fresh = Token("N")
    assert write_fields(fresh, {"roundtrip_pct": 80.0}, source="jupiter",
                        received_at=900.0, now=1000.0)
    # the pure merge rule
    cleared = FieldProvenance(value=None, provider="jupiter", provider_ts=None,
                              receipt_ts=995.0, state=FieldState.UNKNOWN,
                              authority=MarketAuthority.CANONICAL_PAIR)
    result = merge_provenance("roundtrip_pct", cleared,
                              _prov(80.0, provider="jupiter", provider_ts=None,
                                    receipt_ts=992.0), now=1000.0)
    assert not result.accepted and result.reason == "older-receipt"
    assert merge_provenance("roundtrip_pct", cleared,
                            _prov(80.0, provider="jupiter", provider_ts=None,
                                  receipt_ts=995.0), now=1000.0).accepted
