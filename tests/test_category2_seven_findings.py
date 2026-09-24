"""Category 2 outside-reviewer findings 3-7 and 9 (record Y, verified
2026-09-23; built as record AC). Each test is the verifier's reproduction
turned into an assertion against the REAL module with only I/O stubbed.
Finding 8 lives in the Fomo sidecar outside this repo (its patch is a diff
in the record)."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
import types

import pytest

from memehound import config
from memehound import safety
from memehound import scanner as SC
from memehound import sources as S
from memehound.discovery_contract import ConflictLedger, MarketObservation
from memehound.evidence_shadow import EvidenceShadow, MAX_SHADOW_ROTATIONS
from memehound.fomo_discovery import FomoDiscoveryReader, FomoDiscoveryStore
from memehound.fomo_evidence import FomoEvidenceAttacher
from memehound.models import Token
from memehound.scanner import apply_market_observation

MINT = "MintCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"
POOL = "PoolCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"
SOL = "So11111111111111111111111111111111111111112"


# ------------------------------------------------------------------ #3
# GMGN market cap was copied into fdv (price x circulating, stamped gmgn).


def test_gmgn_info_row_emits_fdv_only_from_total_supply():
    row = {"symbol": "CCC", "price": {"price": 0.001},
           "circulating_supply": 200_000_000, "liquidity": 30_000,
           "pool": {"exchange": "raydium"}}
    fields = S._apply_info_fields(row)
    assert fields["market_cap_usd"] == pytest.approx(200_000.0)
    assert not fields.get("fdv")            # no total supply: no fdv claim
    with_total = S._apply_info_fields({**row, "total_supply": 1_000_000_000})
    assert with_total["fdv"] == pytest.approx(1_000_000.0)
    assert with_total["market_cap_usd"] == pytest.approx(200_000.0)
    # a virtual-curve row keeps its mcap-unknown marker and claims no fdv
    curve = S._apply_info_fields({**row, "launchpad_platform": "virtual_curve"})
    assert curve["market_cap_usd"] == 0.0
    assert not curve.get("fdv")


def test_gmgn_list_rows_do_not_rename_market_cap_to_fdv():
    fields = S._rank_fields({"symbol": "CCC", "price": 0.001,
                             "market_cap": 200_000.0, "liquidity": 30_000},
                            "gmgn-trending")
    assert fields["market_cap_usd"] == pytest.approx(200_000.0)
    assert not fields.get("fdv")


def test_gmgn_deep_apply_leaves_fdv_unclaimed_and_the_fallback_works():
    fields = S._apply_info_fields({
        "symbol": "CCC", "price": {"price": 0.001},
        "circulating_supply": 200_000_000, "liquidity": 30_000,
        "pool": {"exchange": "raydium"}})
    tok = Token(mint=MINT)
    now = time.time()
    safety._apply_gmgn_deep(tok, {**fields, "pair_address": POOL},
                            now - 1, now)
    assert tok.market_cap_usd == pytest.approx(200_000.0)
    assert not tok.fdv
    assert "fdv" not in tok._field_provenance
    assert (tok.market_cap_usd or tok.fdv) == pytest.approx(200_000.0)


# ------------------------------------------------------------------ #4
# a cache-served GMGN flow poll was stamped with the POLL time


def _flow_cfg():
    return types.SimpleNamespace(enabled=True, track_enabled=True,
                                 track_ttl_s=60, track_limit=100)


def test_cached_gmgn_flow_poll_keeps_the_cache_fill_time(monkeypatch):
    now = time.time()
    filled_at = now - 45
    calls = []

    async def no_cli(*args, **kwargs):
        calls.append(args)
        return None

    monkeypatch.setattr(S, "_gmgn_on", lambda g: True)
    monkeypatch.setattr(S, "_gmgn_call", no_cli)
    monkeypatch.setattr(S, "_gmgn_track_cache", (filled_at, [{
        "base_address": MINT, "price_usd": 1.00, "amount_usd": 500.0,
        "maker": "w1", "timestamp": filled_at - 5,
        "base_token": {"symbol": "DDD"}, "_source": "gmgn-smartmoney"}]))
    gcfg = _flow_cfg()
    res = asyncio.run(S.gmgn_flow_result(gcfg))
    assert calls == []                      # a cache hit makes no call
    assert res.ok
    assert res.received_at == pytest.approx(filled_at, abs=0.01)
    assert res.attempted_at >= now

    fake = types.SimpleNamespace(
        cfg=types.SimpleNamespace(gmgn=gcfg), tokens={}, price_hist=None,
        conflict_sink=None,
        audit=types.SimpleNamespace(write=lambda *a, **k: None))
    obs = asyncio.run(SC.Scanner._poll_gmgn_lists(fake, flow=True,
                                                  market=False))
    assert obs[0].received_at == pytest.approx(filled_at, abs=0.01)
    assert obs[0].field_received_at["price_usd"] == pytest.approx(
        filled_at, abs=0.01)

    # a GMGN-only token with a NEWER price keeps it: the older cached row
    # can no longer wear a fresh receipt
    tok = Token(mint=MINT)
    fake.tokens[MINT] = tok
    apply_market_observation(tok, MarketObservation.build(
        source="gmgn-trending", received_at=now - 20,
        fields={"price_usd": 2.00, "liquidity_usd": 40_000.0}))
    merged = SC.Scanner._merge_gmgn_observations(obs)
    SC.Scanner._evaluate_discovery(fake, merged, {})
    assert tok.price_usd == 2.0
    assert tok._field_provenance["price_usd"].receipt_ts == pytest.approx(
        now - 20, abs=0.01)


def test_fresh_gmgn_flow_poll_is_stamped_by_its_own_calls(monkeypatch):
    from memehound.discovery_contract import SourceOutcome, SourceResult

    async def fake_call(_args, timeout=25.0):
        at = time.time()
        return SourceResult(SourceOutcome.SUCCESS, {"data": []}, at, at, "")

    monkeypatch.setattr(S, "_gmgn_on", lambda g: True)
    monkeypatch.setattr(S, "_gmgn_call", fake_call)
    monkeypatch.setattr(S, "_gmgn_track_cache", (0.0, []))
    before = time.time()
    res = asyncio.run(S.gmgn_flow_result(_flow_cfg()))
    assert res.ok
    assert before <= res.received_at <= time.time()
    assert S._gmgn_track_cache[0] >= before


# ------------------------------------------------------------------ #5
# a later Fomo list delivery hid an earlier trending membership


def _fomo_payload(px):
    return {"items": [{"token": {"address": SOL, "networkId": 1399811149,
                                 "symbol": "SOL", "name": "sol"},
                       "priceUSD": px, "marketCap": "50000",
                       "liquidity": "20000"}]}


def test_every_advancing_fomo_list_row_reaches_the_attacher(tmp_path):
    db = tmp_path / "fomo-discovery.sqlite"
    store = FomoDiscoveryStore(db)
    base = time.time() - 30
    cfg = types.SimpleNamespace(
        data_dir=str(tmp_path),
        category2=types.SimpleNamespace(fomo_freshness_s=300))
    tok = Token(mint=SOL, price_usd=0.01)
    scanner = types.SimpleNamespace(tokens={SOL: tok}, price_hist=None,
                                    conflict_sink=None)
    attacher = FomoEvidenceAttacher(cfg, scanner)
    store.ingest("trending", _fomo_payload("0.010"), received_at=base,
                 notify=False)
    store.ingest("most-held", _fomo_payload("0.011"),
                 received_at=base + 1.5, notify=False)
    store.close()

    rows = FomoDiscoveryReader(db).snapshots_after(0)
    assert [row["source"] for row in rows] == ["trending", "most-held"]
    attacher.attach_cycle(now=base + 10)
    assert SOL in attacher.trending_latest
    assert attacher.counters()["submitted"] == 2
    assert tok.fomo_source == "fomo:most-held"     # the newest still wins


def test_out_of_order_fomo_row_is_still_skipped_by_the_reader(tmp_path):
    db = tmp_path / "fomo.sqlite"
    with FomoDiscoveryStore(db) as store:
        store.ingest("trending", _fomo_payload("2.0"), source_at=200,
                     received_at=201)
        store.ingest("trending", _fomo_payload("9.0"), source_at=100,
                     received_at=202)
        store.ingest("most-held", _fomo_payload("3.0"), source_at=300,
                     received_at=301)
    rows = FomoDiscoveryReader(db).snapshots_after(0, limit=10)
    assert [row["event_id"] for row in rows] == [1, 3]


# ------------------------------------------------------------------ #6
# one failed rename mid-rotation silently erased a retained generation


def _ledger_setup(tmp_path):
    path = str(tmp_path / "evidence-shadow.jsonl")
    for n, suffix in enumerate(["", ".1", ".2", ".3", ".4"]):
        with open(path + suffix, "w") as fh:
            fh.write('{"gen":%d}\n' % n + "x" * 60 + "\n")
    return path


def _gens(path):
    out = {}
    for suffix in ["", ".1", ".2", ".3", ".4", ".5"]:
        try:
            with open(path + suffix) as fh:
                out[suffix or ".0"] = fh.readline().strip()
        except OSError:
            out[suffix or ".0"] = "<absent>"
    return out


def _failing_replace(monkeypatch, suffix):
    real = os.replace

    def flaky(src, dst):
        if dst.endswith(suffix):
            raise PermissionError(13, "simulated EACCES", dst)
        return real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    return real


def test_rotation_stops_at_the_first_failed_rename(tmp_path, monkeypatch):
    path = _ledger_setup(tmp_path)
    ledger = ConflictLedger(path, max_bytes=100, rotations=4)
    before = _gens(path)
    _failing_replace(monkeypatch, ".4")
    assert ledger.append({"gen": "new", "pad": "y" * 40}) is False
    assert ledger.rotate_errors == 1
    assert "PermissionError" in ledger.last_rotate_error
    assert _gens(path) == before             # nothing shifted, nothing erased
    assert os.path.getsize(path) <= 100


def test_failed_last_rename_never_writes_past_the_cap_and_resumes(
        tmp_path, monkeypatch):
    path = _ledger_setup(tmp_path)
    ledger = ConflictLedger(path, max_bytes=100, rotations=4)
    real = _failing_replace(monkeypatch, ".1")
    assert ledger.append({"gen": "new", "pad": "y" * 40}) is False
    assert ledger.append({"gen": "new2", "pad": "y" * 40}) is False
    assert ledger.rotate_errors == 2
    assert os.path.getsize(path) <= 100      # the full file was not appended
    gens = _gens(path)
    assert gens[".0"] == '{"gen":0}' and gens[".1"] == "<absent>"
    assert gens[".4"] == '{"gen":3}'         # shifted once, never twice
    monkeypatch.setattr(os, "replace", real)
    assert ledger.append({"gen": "new3", "pad": "y" * 40}) is True
    gens = _gens(path)
    assert gens[".0"].startswith('{"gen":"new3"')
    assert [gens[k] for k in (".1", ".2", ".3", ".4")] == [
        '{"gen":0}', '{"gen":1}', '{"gen":2}', '{"gen":3}']


def test_shadow_health_carries_the_rotate_error_counter(tmp_path, monkeypatch):
    cfg = types.SimpleNamespace(data_dir=str(tmp_path), category2=types.SimpleNamespace(
        evidence_shadow_max_bytes=100, evidence_shadow_rotations=4,
        evidence_shadow_min_minutes=20))
    shadow = EvidenceShadow(cfg, types.SimpleNamespace(tokens={}))
    assert shadow.ledger.append({"pad": "a" * 60})
    _failing_replace(monkeypatch, ".1")
    assert shadow.ledger.append({"pad": "b" * 60}) is False
    health = shadow.health_fragment(now=time.time())
    assert health["artifact_rotate_errors"] == 1


# ------------------------------------------------------------------ #7
# restart forgot the effective rotations; files beyond were uncounted


def _shadow_cfg(tmp_path, **section):
    base = {"evidence_shadow_max_bytes": 400, "evidence_shadow_rotations": 12,
            "evidence_shadow_min_minutes": 20}
    return types.SimpleNamespace(
        data_dir=str(tmp_path),
        category2=types.SimpleNamespace(**{**base, **section}))


def _write_generations(path, count, now):
    for n in range(count):
        with open(path + ("" if n == 0 else f".{n}"), "w") as fh:
            fh.write(json.dumps({"assembled_at": now - n * 60, "gen": n})
                     + "\n" + "z" * 250 + "\n")


def _gen_at(path, n):
    try:
        with open(path + f".{n}") as fh:
            return json.loads(fh.readline())["gen"]
    except OSError:
        return "<absent>"


def test_restart_derives_effective_rotations_from_disk(tmp_path):
    cfg = _shadow_cfg(tmp_path)
    scanner = types.SimpleNamespace(tokens={})
    now = time.time()
    path = EvidenceShadow(cfg, scanner)._artifact_path
    _write_generations(path, 21, now)        # a previous process kept 20
    disk = {f: os.path.getsize(os.path.join(str(tmp_path), f))
            for f in os.listdir(str(tmp_path))}

    shadow = EvidenceShadow(cfg, scanner)
    health = shadow.health_fragment(now=now)
    assert shadow.ledger.rotations == 20
    assert health["configured_rotations"] == 12
    assert health["effective_rotations"] == 20
    assert health["artifact_files"] == len(disk) == 21
    assert health["artifact_bytes"] == sum(disk.values())
    assert health["oldest_record_age_s"] == pytest.approx(20 * 60, abs=2)

    shadow.ledger.append({"assembled_at": now, "gen": "post", "pad": "q" * 300})
    assert _gen_at(path, 13) == 12           # the 12-minute generation lives
    assert _gen_at(path, 20) == 19           # the oldest fell off the end
    assert not os.path.exists(path + ".21")


def test_files_beyond_the_cap_are_cleaned_and_health_matches_du(tmp_path):
    cfg = _shadow_cfg(tmp_path)
    scanner = types.SimpleNamespace(tokens={})
    now = time.time()
    path = EvidenceShadow(cfg, scanner)._artifact_path
    _write_generations(path, 5, now)
    for n in (MAX_SHADOW_ROTATIONS + 1, MAX_SHADOW_ROTATIONS + 7):
        with open(f"{path}.{n}", "w") as fh:
            fh.write("orphan\n")
    with open(path + ".unrelated", "w") as fh:
        fh.write("not a generation\n")

    shadow = EvidenceShadow(cfg, scanner)
    assert shadow.ledger.rotations == 12     # the floor of the configured
    assert not os.path.exists(f"{path}.{MAX_SHADOW_ROTATIONS + 1}")
    assert not os.path.exists(f"{path}.{MAX_SHADOW_ROTATIONS + 7}")
    assert os.path.exists(path + ".unrelated")
    health = shadow.health_fragment(now=now)
    du = sum(os.path.getsize(path + s) for s in ("", ".1", ".2", ".3", ".4"))
    assert health["artifact_files"] == 5
    assert health["artifact_bytes"] == du
    assert health["artifact_files_beyond"] == 0


def test_configured_rotations_still_win_over_a_smaller_disk_set(tmp_path):
    cfg = _shadow_cfg(tmp_path, evidence_shadow_rotations=1)
    scanner = types.SimpleNamespace(tokens={})
    path = EvidenceShadow(cfg, scanner)._artifact_path
    _write_generations(path, 3, time.time())
    assert EvidenceShadow(cfg, scanner).ledger.rotations == 4   # the floor


# ------------------------------------------------------------------ #9
# a small accepted evidence_shadow_max_bytes could not reach the floor


def _load(tmp_path, body):
    path = tmp_path / "c.yaml"
    path.write_text(body, encoding="utf-8")
    return config.load(str(path))


def test_small_segment_size_is_clamped_to_reach_the_floor(tmp_path, caplog):
    body = ("category2:\n  enabled: true\n  evidence_shadow: true\n"
            "  evidence_shadow_max_bytes: 50000\ndata_dir: %s\n" % tmp_path)
    with caplog.at_level(logging.WARNING, logger="memehound.config"):
        cfg = _load(tmp_path, body)
    floor = math.ceil(config.EVIDENCE_SHADOW_REFERENCE_RATE_BPS * 20 * 60
                      / config.EVIDENCE_SHADOW_MAX_ROTATIONS)
    assert cfg.category2.evidence_shadow_max_bytes == floor
    assert floor > 50_000
    assert "evidence_shadow_max_bytes" in cfg.category2.evidence_shadow_max_bytes_note
    assert any("evidence_shadow_max_bytes" in rec.getMessage()
               for rec in caplog.records)
    # the clamped segment reaches the floor at the reference rate
    shadow = EvidenceShadow(cfg, types.SimpleNamespace(tokens={}))
    now = time.time()
    rate = float(config.EVIDENCE_SHADOW_REFERENCE_RATE_BPS)
    shadow.rate_started_at = now - 1200
    shadow.artifact_bytes_written = int(rate * 1200)
    shadow._rate_samples.append((now - 600, int(rate * 600)))
    shadow._adjust_retention(now)
    kept = shadow.ledger.rotations * shadow.ledger._max_bytes
    assert kept / rate >= shadow.retention_min_s


def test_segment_below_a_record_is_clamped_and_records_are_kept(tmp_path):
    body = ("category2:\n  enabled: true\n  evidence_shadow: true\n"
            "  evidence_shadow_max_bytes: 1500\ndata_dir: %s\n" % tmp_path)
    cfg = _load(tmp_path, body)
    assert cfg.category2.evidence_shadow_max_bytes \
        >= config.EVIDENCE_SHADOW_RECORD_BYTES
    shadow = EvidenceShadow(cfg, types.SimpleNamespace(tokens={}))
    assert shadow.ledger.append({"pad": "x" * 2600}) is True


def test_default_segment_size_is_untouched_and_garbage_refused(tmp_path):
    cfg = _load(tmp_path, "category2:\n  enabled: true\ndata_dir: %s\n" % tmp_path)
    assert cfg.category2.evidence_shadow_max_bytes == 4_000_000
    assert not hasattr(cfg.category2, "evidence_shadow_max_bytes_note")
    with pytest.raises(ValueError, match="evidence_shadow_max_bytes"):
        _load(tmp_path, "category2:\n  evidence_shadow_max_bytes: no\n")
    with pytest.raises(ValueError, match="evidence_shadow_max_bytes"):
        _load(tmp_path, "category2:\n  evidence_shadow_max_bytes: 0\n")


def test_config_rotation_cap_mirrors_the_runtime():
    assert config.EVIDENCE_SHADOW_MAX_ROTATIONS == MAX_SHADOW_ROTATIONS
