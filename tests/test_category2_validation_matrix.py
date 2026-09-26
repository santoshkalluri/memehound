"""Category 2 Focused Validation — the spec's 8 checks, runnable as one.

The matrix for docs/superpowers/plans/2026-08-31-category-2-data-truth.md
"Focused Validation". Each numbered test EXERCISES its check's core
assertion directly — the minimal scenario imported/replayed from the
attack suite that proves it in depth, never a proxy assert, never a
shell-out. Depth map (check -> full suite):

- v1  existing non-Fomo mint, same result
      -> tests/test_category2_seam.py (dbc2789 dark-parity differential)
         + tests/test_evidence_shadow.py (2G shadow parity harness)
- v2  fresh Fomo attaches to the correct mint
      -> tests/test_fomo_evidence.py (attach + 2H linkage suite)
- v3  stale/malformed/non-Solana Fomo changes nothing
      -> tests/test_fomo_evidence.py (poison-row byte-compare suite)
- v4  positions highest priority over 100 requested mints
      -> tests/test_category2_runtime.py (queue shed/dedupe law)
         + systemd/memehound-fomo-feed.service (the bounded profile)
- v5  Fomo disconnect reconnects and resubscribes without login
      -> the reconnect ITSELF lives in the external collector:
         ~/private_feeds/tests (session persistence, reauth challenge,
         delta resubscribe), run read-only at deploy review. In-repo we
         own the daemon-side truth: the attach layer tolerates a
         collector gap (tests/test_fomo_evidence.py collector-dead
         suite) and NO auth symbol exists in the attach layer or the
         unit command lines — pinned here.
- v6  Fomo outage does not delay Category 1
      -> tests/test_fomo_evidence.py (collector-dead)
         + tests/test_category2_seam.py (stall injection, RED shape)
- v7  Jupiter remains execution truth
      -> tests/test_exit_truth_guards.py (fomo-10x, reaper, close ladder)
- v8  Category 3 receives exactly one consistent generation
      -> tests/test_evidence_shadow.py (generation + late-cycle suite)
"""
import ast
import asyncio
import inspect
import os
import sys
import time

import pytest

import test_category2_seam as seam
import test_evidence_shadow as shadow
import test_exit_truth_guards as exitg
import test_fomo_evidence as fomo

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_v1_existing_non_fomo_mint_same_result(cfg, monkeypatch, tmp_path):
    """Spec check 1. Half 1 — the B2 differential core: dbc2789's scanner
    and today's run the same scripted non-fomo sequence under the tick
    clock; ranked output, verdicts, snapshots and audit rows must be
    identical. Half 2 — the D parity core: the 2G shadow record for those
    same mints carries the scan's own score/verdict, zero drift."""
    head_mod = seam.load_head_scanner(tmp_path)
    try:
        state = {"i": -1}
        seam.scripted_sources(monkeypatch, state)
        seam.scripted_enrich(monkeypatch)
        sink: list = []
        head_record = seam.run_sequence(
            head_mod.Scanner, seam.offline_config(tmp_path, "v1-head"),
            state, sink, scans=2)
        from memehound.scanner import Scanner
        built_record = seam.run_sequence(
            Scanner, seam.offline_config(tmp_path, "v1-built"),
            state, sink, scans=2)
        assert built_record == head_record
    finally:
        sys.modules.pop("memehound._head_scanner_dbc2789", None)

    scanner, runtime = shadow.rigged(cfg, monkeypatch)
    ranked = run(scanner.scan())
    assert ranked
    expected = {tok.mint: (tok.score, tok.verdict) for tok in ranked}
    runtime.shadow.assemble_pending()
    for mint, want in expected.items():
        record = runtime.shadow.latest[mint]
        assert (record.score, record.verdict) == want, mint
    assert all(count == 0 for count in runtime.shadow.mismatch.values())


def test_v2_fresh_fomo_data_attaches_to_the_correct_mint(cfg, monkeypatch):
    """Spec check 2 (C attach core): a fresh store row lands on exactly
    the mint it names, as namespaced evidence with the 2H linkage stamps
    — and on nothing else, and never on the canonical market truth."""
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    now = time.time()
    old_seen = now - 200
    target = fomo.seed_token(scanner, fomo.MINT_TRACKED, seen=old_seen)
    bystander = fomo.seed_token(scanner, fomo.MINT_TRACKED2, seen=old_seen)
    fomo.ingest(cfg, "trending", [fomo.ranked_row(fomo.MINT_TRACKED)],
                source_at=now - 30, received_at=now - 20)
    attacher = fomo.make_attacher(cfg, scanner)

    attacher.attach_cycle(now=now)

    assert target.fomo_source == "fomo:trending"
    assert target.fomo_price_usd == 1.25
    assert target.fomo_source_at == now - 30        # provider timestamp
    assert target.fomo_received_at == now - 20      # receipt timestamp
    assert target.fomo_generation == 1
    assert not hasattr(bystander, "fomo_source")    # the named mint only
    # evidence-only: canonical market truth and freshness untouched
    assert target.price_usd == 1.0
    assert target.seen_at == old_seen
    assert attacher.counters()["submitted"] == 1


def test_v3_stale_malformed_non_solana_fomo_changes_nothing(
        cfg, monkeypatch):
    """Spec check 3 (C refusal core): a stale row, a forged non-Solana
    row and forged text garbage leave every token byte-identical, each
    refusal counted under its own reason."""
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    now = time.time()
    mints = (fomo.MINT_TRACKED, fomo.MINT_TRACKED2, fomo.MINT_TRACKED3)
    for mint in mints:
        fomo.seed_token(scanner, mint)
    attacher = fomo.make_attacher(cfg, scanner)
    attacher.attach_cycle(now=now)      # record AG: boot before the rows
    fomo.ingest(cfg, "trending", [fomo.ranked_row(fomo.MINT_TRACKED)],
                source_at=now - 4_000, received_at=now - 3_990)
    fomo.forge_row(cfg, mint=fomo.MINT_TRACKED2, normalized={
        "mint": fomo.MINT_TRACKED2, "network_id": 1, "source": "trending",
        "price_usd": 9.0}, source_at=now - 30, received_at=now - 20)
    fomo.forge_row(cfg, mint=fomo.MINT_TRACKED3, normalized={
        "mint": fomo.MINT_TRACKED3, "network_id": fomo.SOLANA,
        "source": "trending", "price_usd": "not-a-number"},
        source_at=now - 30, received_at=now - 20)
    before = {mint: fomo.token_state(scanner.tokens[mint])
              for mint in mints}

    attacher.attach_cycle(now=now)

    for mint in mints:
        assert vars(scanner.tokens[mint]) == before[mint], mint
    counters = attacher.counters()
    assert counters["refused"]["stale"] == 1
    assert counters["refused"]["non_solana"] == 1
    assert counters["refused"]["unparseable"] == 1
    assert counters["submitted"] == 0


def test_v4_positions_remain_highest_priority_over_100_requested(
        cfg, monkeypatch):
    """Spec check 4 (B2 class-1 guarantee) at the spec's own scale: a
    120-mint trending flood against a 100-bound queue. Positions always
    admit, serve first and are NEVER the shed victim. Plus the units
    pin: the deployed feed profile is one process with two 100-topic sockets.
    PRODUCERS round: the same guarantee re-proven with the REAL
    producers running (positions/pending/mentions/watch/trending + the
    scan-seam candidate flood) — no synthetic queue entries."""
    from memehound import category2 as c2
    q = c2.Category2Queue(bound=100)
    for i in range(120):
        q.submit(f"TREND{i:03d}", c2.CLASS_FOMO_TREND, now=float(i))
    assert len(q) == 100                     # the flood itself is bounded
    positions = ["POSA", "POSB", "POSC"]
    for i, mint in enumerate(positions):
        assert q.submit(mint, c2.CLASS_POSITION,
                        now=200.0 + i) == "admitted"
    assert len(q) == 100                     # admitted by shedding trending
    assert [item.mint for item in q.take(3)] == positions   # served FIRST
    # a second flood against a sitting position: the position stays
    assert q.submit("POS-HELD", c2.CLASS_POSITION, now=300.0) == "admitted"
    for i in range(120, 240):
        q.submit(f"TREND{i:03d}", c2.CLASS_FOMO_TREND, now=float(i))
    assert "POS-HELD" in q
    assert set(q.shed_by_class) == {c2.CLASS_FOMO_TREND}
    assert c2.CLASS_POSITION not in q.shed_by_class

    import test_category2_producers as producers
    runtime, _scanner, calls, _now = producers.displacement_scenario(
        cfg, monkeypatch)
    producers.assert_displacement_core(runtime)
    producers.run(runtime._cycle())
    assert {"POS1", "POS2", "PEND1"} <= set(calls["rug"])
    producers.assert_displacement_core_after_serve(runtime)

    unit_path = os.path.join(REPO_ROOT, "systemd",
                             "memehound-fomo-feed.service")
    with open(unit_path, encoding="utf-8") as fh:
        unit = fh.read()
    exec_lines = [line for line in unit.splitlines()
                  if line.startswith("ExecStart=")]
    assert len(exec_lines) == 1              # one process, two sockets
    assert "--sockets 2" in exec_lines[0]
    assert "--limit 100" in exec_lines[0]
    assert "--pace-ms 20" in exec_lines[0]
    assert "fomo_memehound_feed.py" in exec_lines[0]
    assert "exactly TWO websocket" in unit   # the bounded profile is law


# identifier fragments that would mean the daemon-side attach layer grew
# an auth path; matched against NAMES (identifiers, attributes, function
# defs, imports) only — docstrings may honestly say "never touches auth"
_AUTH_SYMBOLS = ("oauth", "login", "logout", "signin", "sign_in",
                 "authenticate", "authorization", "credential",
                 "password", "refresh_token", "token_refresh", "jwt",
                 "privy", "session_token")


def test_v5_collector_gap_tolerated_and_no_auth_path_in_the_daemon(
        cfg, monkeypatch):
    """Spec check 5, the daemon-side half we own in-repo. The
    disconnect->resubscribe-without-login behavior itself lives in the
    EXTERNAL collector (~/private_feeds tests: persistent-session default,
    reauth-challenge answer, delta resubscribe — run read-only). Here:
    the attach layer tolerates a collector gap as counted staleness, and
    NO auth symbol exists in the attach layer or the unit command lines
    — a collector gap can never make the daemon open auth."""
    scanner = fomo.offline_scanner(cfg, monkeypatch)
    fomo.seed_token(scanner, fomo.MINT_TRACKED)
    attacher = fomo.make_attacher(cfg, scanner)
    attacher.attach_cycle()                  # no store, no snapshot
    fragment = attacher.health_fragment()
    assert fragment["store"]["exists"] is False
    assert fragment["snapshot"]["exists"] is False
    assert fragment["counters"]["cycles"] == 1

    import memehound.fomo_evidence as attach_mod
    tree = ast.parse(inspect.getsource(attach_mod))
    offenders = []
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names = [node.name]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
        for name in names:
            lowered = name.lower()
            if any(symbol in lowered for symbol in _AUTH_SYMBOLS):
                offenders.append(f"{name}@{node.lineno}")
    assert offenders == []

    for unit_name in ("memehound-fomo-feed.service",
                      "memehound-fomo-discovery.service"):
        path = os.path.join(REPO_ROOT, "systemd", unit_name)
        with open(path, encoding="utf-8") as fh:
            unit = fh.read()
        comments = " ".join(line.lstrip("# ").strip()
                            for line in unit.splitlines() if line.startswith("#"))
        assert "interactive login disabled" in comments, unit_name
        exec_line = next(line for line in unit.splitlines()
                         if line.startswith("ExecStart="))
        assert "login" not in exec_line and "auth" not in exec_line


def test_v6_fomo_outage_does_not_delay_category_1(cfg, monkeypatch,
                                                  tmp_path):
    """Spec check 6 (C collector-dead + B2 stall cores combined): with
    the collector files ABSENT and the slowest provider hung forever,
    discovery keeps returning inside the bound the inline path provably
    wedges past (seam stall suite), the work lands on the runtime's
    queue, and the dead collector is testimony — never an exception."""
    state = {"i": -1}
    seam.scripted_sources(monkeypatch, state,
                          fields_fn=seam.fresh_market_fields)
    seam.scripted_enrich(monkeypatch)

    async def hang_forever(_mint):
        await asyncio.Event().wait()

    monkeypatch.setattr(seam.S_mod, "rug_summary", hang_forever)
    from memehound import category2 as c2
    monkeypatch.setattr(c2, "SERVE_TIMEOUT_S", 0.2)
    cfg_off = seam.offline_config(tmp_path, "v6")
    cfg_off._d["scan_interval_s"] = 0.05
    cfg_off._d["category2"] = {
        "enabled": True, "enrichment_offloaded": True,
        "fomo_evidence": True, "fomo_attach_interval_s": 60,
        "fomo_freshness_s": 300, "queue_bound": 64}
    from memehound.scanner import Scanner

    async def scenario():
        scanner = Scanner(cfg_off, rpc=seam.FakeRpc(),
                          audit=seam.AuditSpy())
        runtime = c2.Category2Runtime(cfg_off, scanner)
        scanner.category2 = runtime
        stop = asyncio.Event()
        worker = asyncio.create_task(runtime.run(stop))
        durations = []
        for _ in range(3):
            started = time.perf_counter()
            await asyncio.wait_for(scanner.scan(), timeout=5.0)
            durations.append(time.perf_counter() - started)
        runtime.fomo.attach_cycle()          # dead collector, direct hit
        counters = runtime.fomo.counters()
        stop.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        return durations, counters, runtime

    durations, counters, runtime = run(scenario())
    assert all(duration < 1.5 for duration in durations)
    assert counters["cycles"] >= 1           # counted, never raised
    assert counters["submitted"] == 0        # nothing invented from a gap
    assert runtime.queue.admitted > 0        # the seats went to the queue


def test_v7_jupiter_remains_execution_truth(cfg, tmp_path):
    """Spec check 7 (D exit-truth cores): the planted 10x fomo price
    cannot move the exit-price read, and the close booking ladder still
    has exactly its pinned rungs — no new price source can appear."""
    trader = exitg.opened(cfg, str(tmp_path / "v7"))
    pos = trader.positions[exitg.MINT]
    bare_price, rich_price = exitg.exit_price_fomo_inert(trader, pos)
    assert bare_price == pytest.approx(1.0)
    assert rich_price == bare_price          # fomo never became a price

    assigned, returned = exitg._close_ladder_sources(exitg.trader_tree())
    assert assigned == {"path-print", "entry-fallback"}
    assert returned == {"route-quote", "jup", ""}


def test_v8_category_3_receives_one_consistent_generation(cfg,
                                                          monkeypatch):
    """Spec check 8 (D generation core): each cycle's records carry that
    cycle's OWN generation per mint — one record per mint per cycle,
    never mixed — and the record set category 3 would read (latest) is
    exactly the newest cycle's."""
    scanner, runtime = shadow.rigged(cfg, monkeypatch)
    run(scanner.scan())
    first_gen = {m: scanner.observation_generation(m)
                 for m in shadow.MINTS}
    runtime.shadow.assemble_pending()
    run(scanner.scan())
    second_gen = {m: scanner.observation_generation(m)
                  for m in shadow.MINTS}
    runtime.shadow.assemble_pending()
    assert second_gen != first_gen           # the cycles genuinely moved

    by_cycle: dict = {}
    for row in shadow.artifact_rows(cfg):
        by_cycle.setdefault(row["cycle"], {})[row["mint"]] = \
            row["generation"]
    assert len(by_cycle) == 2
    first_cycle, second_cycle = sorted(by_cycle)
    assert by_cycle[first_cycle] == first_gen
    assert by_cycle[second_cycle] == second_gen
    assert all(len(cycle_rows) == len(shadow.MINTS)
               for cycle_rows in by_cycle.values())
    assert {m: runtime.shadow.latest[m].generation
            for m in shadow.MINTS} == second_gen
