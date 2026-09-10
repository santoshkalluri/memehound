"""Category 2 Phase D attack pins — 2G SHADOW assembly (spec validation #1
and #8 shapes, build-order counterweight #5: staged cutover, never big-bang).

Pinned RED before memehound/evidence_shadow.py exists. Each test injects
the fault the phase promises to survive:

- ladder: category2.evidence_shadow without category2.enabled is refused
  loudly at config load;
- dark: flag off builds nothing — no hook, no artifact, no health block
  (B2's dbc2789 dark-parity differential is re-run by the regression list);
- parity: every record's score/verdict/rank/reasons/generation EQUAL the
  scan's own outputs for that cycle, field-by-field;
- parity METER: a deliberately desynced token (mutated between capture and
  assembly) increments a mismatch counter — the meter can detect, and the
  record still carries the scan's captured truth, never the drifted copy;
- generation consistency: one record per mint per cycle, each carrying its
  OWN cycle's generation from the scanner's counter, never mixed;
- bounded artifact: a 500-record flood against a tiny byte cap stays under
  cap+one rotation forever (two disk crises this summer — the cap is law),
  and a corrupted artifact path is counted, never raised;
- crash isolation: a poisoned token (every attribute read raises) is
  counted while the rest of the batch still builds;
- late-cycle skip: an unassembled pending cycle is replaced-and-counted,
  never queued unboundedly, and assembly always serves the NEWEST cycle;
- overhead: the scan-side hook only ENQUEUES — assembly, parity metering
  and artifact I/O all run on the category 2 runtime's own task;
- 2H linkage: fomo per-field stamps ride where Phase C put them; absent
  stamps stay absent and are counted as stamps_missing honest debt;
- 2H closure (phase E): the five structural debts the D report counted on
  every fully-enriched record (src:market, src:top10_pct, ts:mint_config,
  ts:rug_score, ts:roundtrip_pct) have real write sites now — a fully
  enriched record carries all five stamps and ZERO debt, while a token
  whose values arrived without stamps still counts every missing line
  (tests/test_linkage_stamps.py pins each write site itself).

The evidence_shadow import stays lazy so the config-ladder pins run (and
fail red) even while the module does not exist yet.
"""
import asyncio
import json
import os
import time

import pytest
import yaml

from memehound import config
from memehound import sources as S_mod
from memehound.models import Token

MINTS = ["AAA", "BBB", "CCC", "DDD"]


def run(coro):
    return asyncio.run(coro)


def shadow_mod():
    from memehound import evidence_shadow
    return evidence_shadow


# --------------------------------------------------- config arming ladder


def _load_with(tmp_path, category2_section):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"category2": category2_section}),
                    encoding="utf-8")
    return config.load(str(path))


def test_shadow_without_enabled_refused_at_load(tmp_path):
    with pytest.raises(ValueError, match="category2.evidence_shadow"):
        _load_with(tmp_path, {"evidence_shadow": True})


def test_non_boolean_shadow_flag_refused(tmp_path):
    with pytest.raises(ValueError, match="must be boolean"):
        _load_with(tmp_path, {"enabled": True, "evidence_shadow": "yes"})


def test_shadow_default_is_dark(cfg):
    assert cfg.category2.evidence_shadow is False


def test_armed_shadow_ladder_loads(tmp_path):
    loaded = _load_with(tmp_path, {"enabled": True,
                                   "evidence_shadow": True})
    assert loaded.category2.evidence_shadow is True


# ------------------------------------------------------ scripted scan rig


class AuditSpy:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


class FakeRpc:
    async def mint_info(self, _mint):
        return {"mint_renounced": True, "freeze_renounced": True,
                "decimals": 9, "supply": 1_000_000_000.0,
                "token2022": False, "t22_traps": [], "xfer_fee_bps": 0}

    async def top10_pct(self, _mint, _supply):
        return 12.0

    def unavailable(self, _method):
        return False


def market_fields(mint, scan_i):
    idx = MINTS.index(mint)
    return {
        "symbol": mint,
        "price_usd": round(1.0 + idx * 0.1 + scan_i * 0.01, 4),
        "liquidity_usd": 40_000.0 + idx * 5_000.0 + scan_i * 1_000.0,
        "fdv": 900_000.0 + idx * 10_000.0,
        "market_cap_usd": 900_000.0 + idx * 10_000.0,
        "vol_m5": 2_000.0 + 400.0 * ((idx * 7 + scan_i * 3) % 6),
        "vol_h1": 30_000.0,
        "buys_m5": 20 + idx, "sells_m5": 5,
        "chg_m5": 3.0, "chg_h1": 10.0 + idx, "chg_h24": 5.0 + idx,
        "pair_created_ms": int((time.time() - 300.0) * 1000),
        "pair_address": f"PAIR-{mint}", "dex": "test",
    }


def scripted_sources(monkeypatch, state):
    async def profiles():
        state["i"] += 1
        return list(MINTS)

    async def empty_dict(*_args):
        return {}

    async def pairs(mints):
        return {m: market_fields(m, state["i"]) for m in mints
                if m in MINTS}

    monkeypatch.setattr(S_mod, "dex_profile_mints", profiles)
    monkeypatch.setattr(S_mod, "dex_boosted_mints", empty_dict)
    monkeypatch.setattr(S_mod, "gecko_pools", empty_dict)
    monkeypatch.setattr(S_mod, "gmgn_market_tokens", empty_dict)
    monkeypatch.setattr(S_mod, "dex_token_pairs", pairs)


def scripted_enrich(monkeypatch):
    async def rug_summary(mint):
        return {"score": 5 + MINTS.index(mint) if mint in MINTS else 5,
                "risks": []}

    async def gmgn_deep(mint, _gcfg):
        if mint == "CCC":       # deep evidence flips one verdict red
            return {"gmgn_rug_ratio": 0.55, "gmgn_hot_level": 2}
        return {}

    async def roundtrip(_mint, _sol, **_kw):
        return 96.0

    async def gecko_trades(_pair):
        return []

    async def sol_price():
        return 150.0

    monkeypatch.setattr(S_mod, "rug_summary", rug_summary)
    monkeypatch.setattr(S_mod, "gmgn_token_deep", gmgn_deep)
    monkeypatch.setattr(S_mod, "roundtrip_pct", roundtrip)
    monkeypatch.setattr(S_mod, "gecko_trades", gecko_trades)
    monkeypatch.setattr(S_mod, "sol_price", sol_price)


def shadow_cfg(cfg, *, on=True, max_bytes=None, rotations=None):
    section = {"enabled": True, "evidence_shadow": bool(on),
               "queue_bound": 64}
    if max_bytes is not None:
        section["evidence_shadow_max_bytes"] = max_bytes
    if rotations is not None:
        section["evidence_shadow_rotations"] = rotations
    cfg._d["category2"] = section
    cfg._d["enrich_top_n"] = 4
    return cfg


def rigged(cfg, monkeypatch, *, on=True, max_bytes=None, rotations=None):
    """Scanner + wired Category2Runtime, scripted offline providers."""
    state = {"i": -1}
    scripted_sources(monkeypatch, state)
    scripted_enrich(monkeypatch)
    shadow_cfg(cfg, on=on, max_bytes=max_bytes, rotations=rotations)
    from memehound.category2 import Category2Runtime
    from memehound.scanner import Scanner
    scanner = Scanner(cfg, rpc=FakeRpc(), audit=AuditSpy())
    runtime = Category2Runtime(cfg, scanner)
    scanner.category2 = runtime
    return scanner, runtime


def artifact_path(cfg):
    return os.path.join(cfg.data_dir, "evidence-shadow.jsonl")


def artifact_rows(cfg):
    rows = []
    for suffix in (".1", ""):
        path = artifact_path(cfg) + suffix
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as fh:
            rows.extend(json.loads(line) for line in fh
                        if line.strip())
    return rows


def expected_reasons(tok, cfg):
    from memehound.audit import score_reasons
    if tok.verdict == "🟢":
        return ["score-green"]
    if tok.verdict == "🟡":
        return ["score-yellow"]
    return list(score_reasons(tok, cfg))


# ------------------------------------------------------------ dark by flag


def test_flag_off_builds_no_hook_no_artifact_no_health_block(
        cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch, on=False)
    ranked = run(scanner.scan())
    assert ranked                              # the rig actually ranked
    assert runtime.shadow is None
    assert not os.path.exists(artifact_path(cfg))
    assert not os.path.exists(artifact_path(cfg) + ".1")
    payload = runtime.health_payload()
    assert "evidence" not in payload
    assert payload["flags"]["evidence_shadow"] is False


# ------------------------------------------- parity (validation #1 shape)


def test_records_equal_the_scans_own_outputs_field_by_field(
        cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    ranked = run(scanner.scan())
    assert ranked
    # the scan's own outputs for this cycle, captured independently here
    expected = {
        tok.mint: {
            "score": tok.score,
            "verdict": tok.verdict,
            "rank": index + 1,
            "reasons": expected_reasons(tok, cfg),
            "generation": scanner.observation_generation(tok.mint),
        } for index, tok in enumerate(ranked)}

    built = runtime.shadow.assemble_pending()
    assert built == len(ranked)
    assert runtime.shadow.records_built == len(ranked)
    assert len(runtime.shadow.latest) == len(ranked)
    for mint, want in expected.items():
        record = runtime.shadow.latest[mint]
        assert record.mint == mint
        assert record.score == want["score"], mint
        assert record.verdict == want["verdict"], mint
        assert record.rank == want["rank"], mint
        assert list(record.reasons) == want["reasons"], mint
        assert record.generation == want["generation"], mint
    # nothing drifted between capture and assembly: the meter reads zero
    assert all(count == 0
               for count in runtime.shadow.mismatch.values())
    # the artifact carries the same records, one per mint, JSON-parseable
    rows = artifact_rows(cfg)
    assert sorted(row["mint"] for row in rows) == sorted(expected)
    for row in rows:
        want = expected[row["mint"]]
        assert row["score"] == want["score"]
        assert row["verdict"] == want["verdict"]
        assert row["rank"] == want["rank"]
        assert row["generation"] == want["generation"]
        assert row["reasons"] == want["reasons"]


def test_parity_meter_detects_a_desynced_record(cfg, monkeypatch):
    """Fault-inject the drift the meter exists to catch: mutate one token
    AFTER the scan captured its outputs, BEFORE assembly ran."""
    scanner, runtime = rigged(cfg, monkeypatch)
    ranked = run(scanner.scan())
    victim = ranked[0]
    captured_score = victim.score
    victim.score = captured_score + 50.0
    victim.verdict = "🟢" if victim.verdict != "🟢" else "🔴"

    runtime.shadow.assemble_pending()

    assert runtime.shadow.mismatch["score"] == 1
    assert runtime.shadow.mismatch["verdict"] == 1
    # the record still carries the SCAN's truth, never the drifted copy
    assert runtime.shadow.latest[victim.mint].score == captured_score


# ----------------------------------- generations (validation #8 shape)


def test_one_record_per_mint_per_cycle_with_its_own_generation(
        cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)

    run(scanner.scan())
    first_gen = {m: scanner.observation_generation(m) for m in MINTS}
    runtime.shadow.assemble_pending()

    run(scanner.scan())     # scripted fields move -> fingerprints change
    second_gen = {m: scanner.observation_generation(m) for m in MINTS}
    runtime.shadow.assemble_pending()

    assert all(second_gen[m] == first_gen[m] + 1 for m in MINTS)
    rows = artifact_rows(cfg)
    by_cycle: dict = {}
    for row in rows:
        by_cycle.setdefault(row["cycle"], {})[row["mint"]] = row
    assert len(by_cycle) == 2
    first_cycle, second_cycle = sorted(by_cycle)
    for mint in MINTS:
        assert by_cycle[first_cycle][mint]["generation"] == first_gen[mint]
        assert by_cycle[second_cycle][mint]["generation"] == second_gen[mint]
    # one record per mint per cycle — never duplicated, never mixed
    assert all(len(cycle_rows) == len(MINTS)
               for cycle_rows in by_cycle.values())
    # the in-memory latest holds exactly the newest cycle's generations
    assert {m: runtime.shadow.latest[m].generation for m in MINTS} \
        == second_gen


def test_late_cycle_is_replaced_and_counted_never_queued(cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    run(scanner.scan())
    stale_gen = {m: scanner.observation_generation(m) for m in MINTS}
    run(scanner.scan())     # assembly never ran: the runtime is "late"
    fresh_gen = {m: scanner.observation_generation(m) for m in MINTS}
    assert fresh_gen != stale_gen

    runtime.shadow.assemble_pending()

    assert runtime.shadow.cycles_skipped == 1
    assert runtime.shadow.cycles_assembled == 1
    # only the NEWEST cycle was ever assembled
    rows = artifact_rows(cfg)
    assert len(rows) == len(MINTS)
    assert {row["mint"]: row["generation"] for row in rows} == fresh_gen


# -------------------------------------------------------- bounded artifact


def test_flooded_artifact_stays_under_cap_plus_one_rotation(
        cfg, monkeypatch):
    # Full per-field lineage makes each record larger than the old 8KB fixture.
    cap = 64_000
    # rotations=1 is floored to 4 (cold review 2026-09-10 F5); the round-2
    # N-rotation retention has its own test in test_category2_round2_repairs
    scanner, runtime = rigged(cfg, monkeypatch, max_bytes=cap, rotations=1)
    run(scanner.scan())
    runtime.shadow.assemble_pending()
    first_rows = artifact_rows(cfg)
    assert first_rows                       # a real record landed first

    shadow = runtime.shadow
    for index in range(500):
        mint = MINTS[index % len(MINTS)]
        shadow.enqueue(((mint, 50.0, "🟡", 1, ("score-yellow",),
                         index),))
        shadow.assemble_pending()

    path = artifact_path(cfg)
    assert os.path.getsize(path) <= cap
    assert os.path.getsize(path + ".1") <= cap
    assert os.path.exists(path + ".4")          # the floor keeps four
    # a flood is a high write rate: the retention floor raises the
    # EFFECTIVE rotations from its first cycle (cold re-attack 2026-09-10,
    # S3; the 60 s warm-up used to hide this), bounded at 48 — disk stays
    # under (48+1) x cap by law, and no file beyond the effective count
    from memehound.evidence_shadow import MAX_SHADOW_ROTATIONS
    effective = shadow.ledger.rotations
    assert 4 <= effective <= MAX_SHADOW_ROTATIONS
    assert not os.path.exists(f"{path}.{effective + 1}")
    assert shadow.health_fragment()["effective_rotations"] == effective
    assert shadow._artifact_bytes() <= (MAX_SHADOW_ROTATIONS + 1) * cap
    rows = artifact_rows(cfg)
    generations = [row["generation"] for row in rows
                   if row["mint"] == MINTS[0]]
    # the oldest flooded records rotated away; the newest survived
    assert max(generations) == 496
    assert 0 not in generations
    for row in rows:
        json.dumps(row)                      # every surviving line parses


def test_corrupt_artifact_path_is_counted_never_raised(cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    os.makedirs(artifact_path(cfg))     # a DIRECTORY squats the file path
    run(scanner.scan())
    built = runtime.shadow.assemble_pending()
    # the batch still assembled in memory; the artifact failure is counted
    assert built == len(runtime.shadow.latest) > 0
    assert runtime.shadow.artifact_errors >= 1


# --------------------------------------------------------- crash isolation


class PoisonToken:
    mint = "BOOM"

    def __getattr__(self, name):
        raise RuntimeError(f"poisoned attribute {name}")


def test_poisoned_token_is_counted_while_the_rest_still_build(
        cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    ranked = run(scanner.scan())
    scanner.tokens["BOOM"] = PoisonToken()
    entries = list(runtime.shadow._pending.entries)
    entries.append(("BOOM", 10.0, "🔴", 99, ("score-ok",), 1))
    runtime.shadow._pending = runtime.shadow._pending.__class__(
        seq=runtime.shadow._pending.seq,
        captured_at=runtime.shadow._pending.captured_at,
        entries=tuple(entries))

    built = runtime.shadow.assemble_pending()

    assert runtime.shadow.build_failures == 1
    assert built == len(ranked)             # every healthy record built
    assert "BOOM" not in runtime.shadow.latest
    assert "poisoned attribute" in runtime.shadow.last_error


def test_pruned_mint_is_counted_expired_not_failed(cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    run(scanner.scan())
    del scanner.tokens[MINTS[0]]            # pruned while the batch waited
    built = runtime.shadow.assemble_pending()
    assert built == len(MINTS) - 1
    assert runtime.shadow.expired == 1
    assert runtime.shadow.build_failures == 0


# --------------------------------------- overhead: the hook only enqueues


def test_hook_enqueues_only_and_assembly_runs_on_the_runtime_task(
        cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    cfg._d["scan_interval_s"] = 0.05
    mod = shadow_mod()
    seen_tasks = []
    real_assemble = mod.EvidenceShadow.assemble_pending

    def spying(self, **kw):
        task = asyncio.current_task()
        seen_tasks.append(task.get_name() if task else "<no-task>")
        return real_assemble(self, **kw)

    monkeypatch.setattr(mod.EvidenceShadow, "assemble_pending", spying)

    async def scenario():
        await asyncio.create_task(scanner.scan(), name="scan-task")
        # the scan returned with the cycle enqueued but NOT assembled:
        # no records, no artifact, no ledger write on the scan coroutine
        assert runtime.shadow.cycles_enqueued == 1
        assert runtime.shadow.records_built == 0
        assert not os.path.exists(artifact_path(cfg))
        stop = asyncio.Event()
        worker = asyncio.create_task(runtime.run(stop), name="c2-runtime")
        for _ in range(200):
            if runtime.shadow.records_built:
                break
            await asyncio.sleep(0.01)
        stop.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    run(scenario())
    assert runtime.shadow.records_built > 0
    assert os.path.exists(artifact_path(cfg))
    assert seen_tasks and all(name != "scan-task" for name in seen_tasks)


def test_shadow_crash_cannot_reach_the_scan(cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)

    def bomb(_entries):
        raise RuntimeError("shadow enqueue bomb")

    monkeypatch.setattr(runtime.shadow, "enqueue", bomb)
    ranked = run(scanner.scan())            # must not raise
    assert ranked


# ------------------------------------------------- health + 2H linkage


def test_health_evidence_block_and_flag_testimony(cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    run(scanner.scan())
    runtime.shadow.assemble_pending()
    runtime.write_health()
    path = os.path.join(cfg.data_dir, "category2-health.json")
    with open(path, encoding="utf-8") as fh:
        snapshot = json.load(fh)
    assert snapshot["flags"]["evidence_shadow"] is True
    block = snapshot["evidence"]
    assert block["records_built"] == len(MINTS)
    assert block["build_failures"] == 0
    assert block["cycles_skipped"] == 0
    assert block["last_cycle_ms"] is not None
    assert block["artifact_bytes"] > 0
    # 2H closed (phase E): the rig fully enriches every token, so all
    # five structural stamps ride and the debt counter testifies ZERO —
    # unstamped state still counts (the stripped-token test below)
    assert block["stamps_missing"] == 0
    assert set(block["mismatch"]) == {"score", "verdict", "generation"}


def test_fully_enriched_record_carries_all_five_stamps_zero_debt(
        cfg, monkeypatch):
    """2H closure (phase E). RED at 83ef162: every fully-enriched record
    counted exactly five structural stamps_missing lines — src:market,
    src:top10_pct, ts:mint_config, ts:rug_score, ts:roundtrip_pct. The
    write sites stamp now, the shadow reads the stamps, the debt is 0."""
    scanner, runtime = rigged(cfg, monkeypatch)
    run(scanner.scan())
    runtime.shadow.assemble_pending()

    assert runtime.shadow.stamps_missing == 0
    for mint in MINTS:
        record = runtime.shadow.latest[mint]
        assert record.freshness["stamps_missing"] == [], mint
        # the stamps themselves ride on the record, values sane
        assert record.market["src"] == "dex-pairs", mint
        assert record.security["top10_src"] == "rpc", mint
        assert record.security["rug_score_at"] > 0, mint
        assert record.security["mint_config_at"] > 0, mint
        assert record.sellability["roundtrip_at"] > 0, mint


def test_fomo_stamps_ride_and_absent_stamps_are_counted_debt(
        cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    run(scanner.scan())
    stamped = scanner.tokens[MINTS[0]]
    now = time.time()
    # phase C's 2H stamps, as the attacher writes them (no provider stamp:
    # ws rows may lack event_at — absent stays absent, counted as debt)
    stamped.fomo_source = "fomo:ws"
    stamped.fomo_generation = 3
    stamped.fomo_received_at = now - 5.0
    stamped.fomo_price_usd = 9.99
    bare = scanner.tokens[MINTS[1]]

    runtime.shadow.assemble_pending()

    record = runtime.shadow.latest[stamped.mint]
    fomo = record.market["fomo"]
    assert fomo["source"] == "fomo:ws"
    assert fomo["generation"] == 3
    assert fomo["received_at"] == now - 5.0
    # cold review 2026-09-10 (F2): a value rides with its OWN lineage; set
    # straight on the token it has none, and none is invented
    assert fomo["price_usd"]["value"] == 9.99
    assert fomo["price_usd"]["received_at"] is None
    assert fomo["price_usd"]["state"] == "unknown"
    assert "source_at" not in fomo          # never fabricated
    assert "provider_ts:fomo" in record.freshness["stamps_missing"]

    bare_record = runtime.shadow.latest[bare.mint]
    assert "fomo" not in bare_record.market
    # never-fabricate stays law after the 2H closure: a token whose
    # values arrived WITHOUT their stamps (an older process, a code path
    # that skipped the write sites) counts every missing line — the
    # shadow must read the stamps, never derive them from the values
    stripped = scanner.tokens[MINTS[2]]
    stripped.market_src = ""
    stripped.top10_src = ""
    stripped.mint_config_at = None
    stripped.rug_score_at = None
    stripped.roundtrip_at = None
    runtime.shadow.enqueue(
        ((stripped.mint, stripped.score, stripped.verdict, 1,
          ("score-yellow",), 1),))
    runtime.shadow.assemble_pending()
    debt = runtime.shadow.latest[stripped.mint].freshness["stamps_missing"]
    assert "src:market" in debt
    assert "src:top10_pct" in debt
    assert "ts:mint_config" in debt
    assert "ts:rug_score" in debt
    assert "ts:roundtrip_pct" in debt
    assert runtime.shadow.stamps_missing >= len(debt)


def test_latest_records_prune_with_the_token_registry(cfg, monkeypatch):
    scanner, runtime = rigged(cfg, monkeypatch)
    run(scanner.scan())
    runtime.shadow.assemble_pending()
    assert MINTS[0] in runtime.shadow.latest
    # the registry prunes the mint (scan-side PRUNE_AFTER_S in production;
    # deleted directly here so the scripted sources cannot re-discover it)
    del scanner.tokens[MINTS[0]]
    runtime.shadow.enqueue(())
    runtime.shadow.assemble_pending()
    assert MINTS[0] not in runtime.shadow.latest
    assert MINTS[1] in runtime.shadow.latest
