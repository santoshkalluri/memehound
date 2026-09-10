"""Category 2 round-2 repairs (research/category-1-2-reverify-2026-09-09.md,
"Round 2" section). Each test injects the live fault first:

B1  receipts went backwards: an older cached provider response
    overwrote fields a newer response had already refreshed.
B2  a Fomo fallback row refreshed fomo_price_usd but left an older
    fomo_source_at beside it (mixed block).
B3  category2-health.json carried per-class produced counts but no
    per-class idle age, so a starved class was invisible.
B4  the evidence artifact kept ~90 s (4 MB + one rotation).
"""
import json
import os
import time

import test_category2_runtime as rt
import test_fomo_evidence as fomo
from memehound import category2 as c2
from memehound.models import Token

MINT = fomo.MINT_TRACKED


def _refusals():
    from memehound.field_provenance import refusal_counts
    return refusal_counts()


# ------------------------------------------------------------------ B1


def test_older_receipt_same_provider_cannot_replace_newer():
    from memehound.field_provenance import write_fields, snapshot_fields
    tok = Token("M")
    base = 10_000.0
    before = _refusals().get("older-receipt", 0)
    assert write_fields(tok, {"gmgn_holder_count": 900}, source="gmgn-deep",
                        received_at=base + 929, now=base + 930)
    # the older cached response lands later on the clock
    assert not write_fields(tok, {"gmgn_holder_count": 700},
                            source="gmgn-deep", received_at=base + 797,
                            now=base + 940)
    assert tok.gmgn_holder_count == 900
    row = snapshot_fields(tok, ["gmgn_holder_count"], now=base + 940)
    assert row["gmgn_holder_count"]["receipt_ts"] == base + 929
    assert _refusals()["older-receipt"] == before + 1


def test_older_gmgn_cannot_replace_newer_dex_and_no_conflict_is_recorded():
    from memehound.discovery_contract import ConflictLedger, ConflictRing
    from memehound.field_provenance import write_fields
    from memehound.scanner import ConflictSink
    tok = Token("M")
    base = 10_000.0
    sink = ConflictSink(ConflictRing(), ConflictLedger(os.devnull))
    assert write_fields(tok, {"vol_h24": 50_000.0}, source="dex-pairs",
                        received_at=base + 929, now=base + 930,
                        conflicts=sink)
    assert not write_fields(tok, {"vol_h24": 10_000.0}, source="gmgn-deep",
                            received_at=base + 797, now=base + 940,
                            conflicts=sink)
    assert tok.vol_h24 == 50_000.0
    assert sink.recorded == 0            # a refusal, not a disagreement


def test_older_arriving_first_then_newer_applies():
    from memehound.field_provenance import write_fields, snapshot_fields
    tok = Token("M")
    base = 10_000.0
    assert write_fields(tok, {"gmgn_bundler_rate": 0.2}, source="gmgn-deep",
                        received_at=base + 797, now=base + 800)
    assert write_fields(tok, {"gmgn_bundler_rate": 0.4}, source="gmgn-deep",
                        received_at=base + 929, now=base + 930)
    assert tok.gmgn_bundler_rate == 0.4
    assert snapshot_fields(tok, ["gmgn_bundler_rate"],
                           now=base + 930)["gmgn_bundler_rate"]["receipt_ts"] \
        == base + 929


def test_unknown_incumbent_accepts_any_receipt_and_equal_receipt_reapplies():
    from memehound.field_provenance import write_fields
    tok = Token("M")
    base = 10_000.0
    # absent incumbent: any receipt may fill the slot
    assert write_fields(tok, {"gmgn_holder_count": 5}, source="gmgn-deep",
                        received_at=base + 100, now=base + 900)
    # the same cached response re-applied (equal receipt) is not "older"
    assert write_fields(tok, {"gmgn_holder_count": 5}, source="gmgn-deep",
                        received_at=base + 100, now=base + 950)
    # explicit unknown: the clear keeps its receipt (cold re-attack
    # 2026-09-10, S8), so an OLDER receipt cannot fill the slot again —
    # "asked at +960, got nothing" outranks a response from +50; a
    # receipt at/after the clear fills it
    write_fields(tok, {"gmgn_holder_count": None}, source="gmgn-deep",
                 received_at=base + 960, now=base + 960, clear_unknown=True)
    assert tok.gmgn_holder_count is None
    assert not write_fields(tok, {"gmgn_holder_count": 7}, source="gmgn-deep",
                            received_at=base + 50, now=base + 970)
    assert tok.gmgn_holder_count is None
    assert write_fields(tok, {"gmgn_holder_count": 7}, source="gmgn-deep",
                        received_at=base + 960, now=base + 970)
    assert tok.gmgn_holder_count == 7


def test_cached_deep_reapply_is_a_noop_for_newer_fields_but_keeps_its_receipt():
    """The live path: safety.Enricher re-applies the cached gmgn deep row
    on every enrich inside deep_ttl_s with its ORIGINAL fetch time. A
    GMGN batch refreshed holder count / bundler rate / top10 in between;
    the re-apply must not rewind them, while a field the batch never
    touched still lands with the cache's fetch receipt."""
    from memehound.field_provenance import snapshot_fields, write_fields
    from memehound.safety import _apply_gmgn_deep
    tok = Token("M")
    base = 10_000.0
    cached = {"gmgn_holder_count": 700, "gmgn_bundler_rate": 0.10,
              "gmgn_top10_holder_rate": 0.30, "gmgn_sniper_count": 4}
    fetched_at = base + 797
    _apply_gmgn_deep(tok, cached, fetched_at, base + 798)
    assert tok.gmgn_holder_count == 700
    # the batch refresh arrives later with a newer receipt
    write_fields(tok, {"gmgn_holder_count": 900, "gmgn_bundler_rate": 0.25,
                       "gmgn_top10_holder_rate": 0.45},
                 source="gmgn-market", received_at=base + 929, now=base + 930)
    # cache reuse: same payload, same original fetch time, later clock
    _apply_gmgn_deep(tok, cached, fetched_at, base + 1000)
    rows = snapshot_fields(tok, ["gmgn_holder_count", "gmgn_bundler_rate",
                                 "gmgn_top10_holder_rate",
                                 "gmgn_sniper_count"], now=base + 1000)
    assert (tok.gmgn_holder_count, tok.gmgn_bundler_rate,
            tok.gmgn_top10_holder_rate) == (900, 0.25, 0.45)
    for field in ("gmgn_holder_count", "gmgn_bundler_rate",
                  "gmgn_top10_holder_rate"):
        assert rows[field]["receipt_ts"] == base + 929
    # untouched field: still the cache's own receipt, never "now"
    assert tok.gmgn_sniper_count == 4
    assert rows["gmgn_sniper_count"]["receipt_ts"] == fetched_at


def test_empty_src_marker_is_unknown_for_the_receipt_rule():
    """The src-stamp "" marker ("no source") is unknown for the receipt
    rule: a later stamp with an EARLIER receipt may replace it. The value
    slot beside it is not (cold re-attack 2026-09-10, S8): an explicit
    unknown keeps the receipt of its clear, so the gmgn-deep top10
    fallback is written INSTEAD of the rpc clear, never after it (see
    safety.Enricher and test_category2_cold_review F7) — provenance must
    not fork from value."""
    from memehound.field_provenance import write_fields
    tok = Token("M")
    base = 10_000.0
    write_fields(tok, {"top10_src": ""}, source="rpc",
                 received_at=base + 10, now=base + 10,
                 allow_zero=("top10_src",))
    assert write_fields(tok, {"top10_src": "gmgn-deep"},
                        source="gmgn-deep", received_at=base + 3,
                        now=base + 10) == {"top10_src"}
    assert tok.top10_src == "gmgn-deep"
    # but a real text value with a newer receipt still holds
    assert not write_fields(tok, {"top10_src": "rpc"}, source="rpc",
                            received_at=base + 1, now=base + 10,
                            allow_zero=("top10_src",))
    assert tok.top10_src == "gmgn-deep"
    # the value slot: a clear at +10 refuses a reading received at +3
    write_fields(tok, {"top10_pct": None}, source="rpc",
                 received_at=base + 10, now=base + 10, clear_unknown=True)
    assert not write_fields(tok, {"top10_pct": 42.37}, source="gmgn-deep",
                            received_at=base + 3, now=base + 10)
    assert tok.top10_pct is None


def test_health_carries_the_older_receipt_counter(cfg, monkeypatch):
    from memehound.field_provenance import write_fields
    scanner = rt.offline_scanner(cfg, monkeypatch)
    cfg._d["category2"] = {"enabled": True, "queue_bound": 64}
    runtime = c2.Category2Runtime(cfg, scanner)
    before = runtime.health_payload()["counters"]["provenance_refusals"] \
        .get("older-receipt", 0)
    tok = Token("M")
    write_fields(tok, {"gmgn_holder_count": 1}, source="gmgn-deep",
                 received_at=2000, now=2001)
    # fresh by the 600 s gmgn bound, yet older than the incumbent's receipt
    write_fields(tok, {"gmgn_holder_count": 2}, source="gmgn-deep",
                 received_at=1900, now=2002)
    counters = runtime.health_payload()["counters"]
    assert counters["provenance_refusals"]["older-receipt"] == before + 1
    json.dumps(counters)


# ------------------------------------------------------------------ B2


def _store_row(mint, *, price, source_at, received_at, fallback):
    return {"mint": mint, "source": "trending", "source_at": source_at,
            "source_at_fallback": int(fallback), "received_at": received_at,
            "normalized": {"price_usd": price, "network_id": fomo.SOLANA},
            "raw": {}}


def test_fallback_row_never_leaves_an_older_source_time_beside_its_price(
        cfg, monkeypatch):
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    tok = fomo.seed_token(scanner, MINT)
    attacher = fomo.make_attacher(cfg, scanner)
    now = time.time()
    # a real-source row first: source time + price agree
    assert attacher._observe_store_row(_store_row(
        MINT, price=1.0, source_at=now - 500, received_at=now - 499,
        fallback=False), now - 400) == "submitted"
    assert tok.fomo_source_at == now - 500
    # then a fallback row (no real source time) refreshes the price
    assert attacher._observe_store_row(_store_row(
        MINT, price=2.0, source_at=now - 2, received_at=now - 1,
        fallback=True), now) == "submitted"
    assert tok.fomo_price_usd == 2.0
    assert tok.fomo_received_at == now - 1
    # the mixed block: an older source time must not sit beside a newer
    # price — the source time is explicitly unknown now
    assert getattr(tok, "fomo_source_at", None) is None
    assert attacher.health_fragment(now=now)["counters"] \
        ["source_at_cleared"] == 1
    # a later real-source row restores a source time that matches
    assert attacher._observe_store_row(_store_row(
        MINT, price=3.0, source_at=now + 5, received_at=now + 6,
        fallback=False), now + 7) == "submitted"
    assert tok.fomo_source_at == now + 5
    assert tok.fomo_price_usd == 3.0


def test_refused_fallback_row_does_not_clear_a_newer_source_time(
        cfg, monkeypatch):
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    tok = fomo.seed_token(scanner, MINT)
    attacher = fomo.make_attacher(cfg, scanner)
    now = time.time()
    assert attacher._observe_store_row(_store_row(
        MINT, price=1.0, source_at=now - 10, received_at=now - 9,
        fallback=False), now) == "submitted"
    # an OLDER fallback row arriving later is refused by the receipt rule
    # and must not touch the newer source time either
    attacher._observe_store_row(_store_row(
        MINT, price=2.0, source_at=now - 100, received_at=now - 99,
        fallback=True), now)
    assert tok.fomo_price_usd == 1.0
    assert tok.fomo_source_at == now - 10
    assert attacher.health_fragment(now=now)["counters"] \
        ["source_at_cleared"] == 0


# ------------------------------------------------------------------ B3


def _runtime(cfg, scanner, **over):
    section = {"enabled": True, "enrichment_offloaded": True,
               "queue_bound": 64, "positions_refresh_per_cycle": 2,
               "position_refresh_min_s": 300, "fomo_evidence": True,
               "fomo_attach_interval_s": 60, "fomo_freshness_s": 300}
    section.update(over)
    cfg._d["category2"] = section
    runtime = c2.Category2Runtime(cfg, scanner, positions_fn=lambda: ["P1"],
                                  pending_fn=lambda: [])
    scanner.category2 = runtime
    return runtime


def test_class_that_never_produces_shows_up_starved(cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    rt.seed_token(scanner, "P1")
    runtime = _runtime(cfg, scanner)
    start = time.time()
    fresh = runtime.health_payload(now=start + 1)["classes"]
    assert set(fresh) == set(c2.CLASS_NAMES[k] for k in c2.PRODUCER_CLASSES) \
        | {"candidate"}                 # the scan seam's row (cold review F4)
    assert fresh["fomo-trending"]["last_run_age_s"] is None
    assert fresh["fomo-trending"]["last_produced_age_s"] is None
    assert runtime.health_payload(now=start + 1)["starved_classes"] == []
    # nothing ran for longer than the default alert: every armed class
    late = runtime.health_payload(now=start + 700)
    assert late["starved_classes"] == [
        "position", "pending", "mention", "watchlist", "fomo-trending"]
    # one produce pass: positions produce, trending (empty rows) does not
    runtime.produce(now=start + 700)
    after = runtime.health_payload(now=start + 701)
    assert "position" not in after["starved_classes"]
    assert "fomo-trending" in after["starved_classes"]
    assert after["classes"]["fomo-trending"]["last_run_age_s"] == 1.0
    assert after["classes"]["fomo-trending"]["last_produced_age_s"] is None
    assert after["classes"]["position"]["last_produced_age_s"] == 1.0
    assert after["classes"]["position"]["produced"] == 1
    json.dumps(after)


def test_starved_alert_knob_and_unarmed_classes_are_not_starved(
        cfg, monkeypatch):
    scanner = rt.offline_scanner(cfg, monkeypatch)
    cfg._d["category2"] = {"enabled": True, "queue_bound": 64,
                           "class_idle_alert_s": 10}
    runtime = c2.Category2Runtime(cfg, scanner)     # no fomo, no fns
    start = time.time()
    payload = runtime.health_payload(now=start + 11)
    # positions/pending/trending have no source wired: not starved, just
    # unarmed — mention/watchlist read RAM stores and are always armed
    assert payload["starved_classes"] == ["mention", "watchlist"]
    assert payload["classes"]["position"]["armed"] is False
    assert payload["class_idle_alert_s"] == 10.0


# ------------------------------------------------------------------ B4


def test_ledger_keeps_n_rotations_oldest_last(tmp_path):
    from memehound.discovery_contract import ConflictLedger
    path = tmp_path / "shadow.jsonl"
    ledger = ConflictLedger(path, max_bytes=120, rotations=3)
    for i in range(40):
        assert ledger.append({"i": i, "pad": "x" * 40})
    assert os.path.exists(path)
    for n in (1, 2, 3):
        assert os.path.exists(f"{path}.{n}"), n
    assert not os.path.exists(f"{path}.4")            # never a fourth
    rows = []
    for suffix in (".3", ".2", ".1", ""):
        with open(f"{path}{suffix}", encoding="utf-8") as fh:
            rows.extend(json.loads(line)["i"] for line in fh if line.strip())
    assert rows == sorted(rows)                       # oldest sits in .3
    assert rows[-1] == 39
    assert len(rows) >= 8                            # 4 files x >=2 records
    # the default stays the single-generation ledger
    single = ConflictLedger(tmp_path / "one.jsonl", max_bytes=120)
    for i in range(40):
        single.append({"i": i, "pad": "x" * 40})
    assert os.path.exists(str(tmp_path / "one.jsonl.1"))
    assert not os.path.exists(str(tmp_path / "one.jsonl.2"))


def test_shadow_artifact_rotation_knob_and_health(cfg, monkeypatch):
    from memehound.evidence_shadow import EvidenceShadow
    cfg._d["category2"] = {"enabled": True, "evidence_shadow": True,
                           "queue_bound": 64,
                           "evidence_shadow_max_bytes": 4_000,
                           "evidence_shadow_rotations": 4}
    scanner = rt.offline_scanner(cfg, monkeypatch)
    shadow = EvidenceShadow(cfg, scanner)
    for i in range(60):
        shadow.ledger.append({"i": i, "pad": "y" * 400})
    path = os.path.join(cfg.data_dir, "evidence-shadow.jsonl")
    assert os.path.exists(path + ".4")
    assert not os.path.exists(path + ".5")
    health = shadow.health_fragment(now=time.time())
    assert health["artifact_rotations"] == 4     # the floor (cold review F5)
    assert health["artifact_files"] == 5
    total = sum(os.path.getsize(path + s)
                for s in ("", ".1", ".2", ".3", ".4"))
    assert health["artifact_bytes"] == total
    # default: 12 rotations
    cfg._d["category2"] = {"enabled": True, "evidence_shadow": True,
                           "queue_bound": 64}
    assert EvidenceShadow(cfg, scanner).ledger.rotations == 12
    from memehound import config
    assert config.DEFAULTS["category2"]["evidence_shadow_rotations"] == 12
    assert config.DEFAULTS["category2"]["class_idle_alert_s"] == 600
