"""Category 2 Phase B2 seam attacks (2C offload in scan()).

DARK PARITY (the load-bearing attack): with the category2 flags
absent/false, scan() must be behaviorally identical to HEAD dbc2789 —
the commit this phase builds on. The probe loads dbc2789's scanner.py
from git as a sibling module, runs the SAME scripted multi-scan sequence
through both scanners under a deterministic scan clock (each scan
advances one second, independently of provenance timestamp reads),
and compares token snapshots, verdicts, rank output,
audit decisions, and the exact Enricher.enrich call sequence including
the deep/tape quota sets in force at each call. Any diff fails.

STALL INJECTION (the 2J promise): with the flags ON and RugCheck hung
forever, scan() keeps returning at discovery speed while the runtime
queue absorbs the work — and the same hang provably wedges the inline
path (the RED shape at HEAD semantics).

POST-MERGE VALIDITY (merge f89d960, main 43e1a56 brought in): main's
two maintenance fixes — b142b1c (position-exit sweep budget + rotation)
and 43e1a56 (epoch soft-deadline governor) — live in trader.py, app.py
and config.py, entirely outside the scan surface this differential
compares, and the merge was verified byte-identical (same git blob
hashes) on scanner.py and the whole category-2 surface between the
pre-merge branch tip and the merged tree. dbc2789 therefore remains the
correct scanner-surface baseline after the merge; the standing guard
below pins that premise in git history itself.
"""
import asyncio
import importlib.util
import os
import subprocess
import sys
import time

import pytest

from memehound import config, safety
from memehound import sources as S_mod
from memehound.audit import token_snapshot
from memehound.models import Token

HEAD_PIN = "dbc2789"
MERGE_BASE_PIN = "77dc033"   # merge-base of the branch and merged-in main
MAIN_TIP_PIN = "43e1a56"     # main tip the f89d960 merge brought in
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MINTS = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
BASE_EPOCH = 1_756_600_000.0


class TickClock:
    """Same observed time per scan; extra lineage reads do not age data.

    Actual delayed-provider/cache receipt behavior is checked separately in
    test_category2_market_provenance and test_category2_enrichment_provenance.
    """

    def __init__(self):
        self.t = BASE_EPOCH

    def __call__(self):
        return self.t

    def advance(self):
        self.t += 1.0


class AuditSpy:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append((stage, action, fields.get("mint"),
                          fields.get("decision"), fields.get("reason"),
                          fields.get("rank")))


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
        # per-scan permutation so ranks (and the deep/tape quota sets)
        # genuinely move between scans
        "vol_m5": 2_000.0 + 400.0 * ((idx * 7 + scan_i * 3) % 6),
        "vol_h1": 30_000.0,
        "buys_m5": 20 + idx, "sells_m5": 5,
        "chg_m5": 3.0, "chg_h1": 10.0 + idx, "chg_h24": 5.0 + idx,
        "pair_created_ms": int((BASE_EPOCH - 300.0) * 1000),
        "pair_address": f"PAIR-{mint}", "dex": "test",
    }


def load_head_scanner(tmp_path):
    """dbc2789's scanner.py as a sibling module resolving against the
    LIVE package (safety/sources/models are shared, so the differential
    isolates exactly the scan-flow changes this phase makes)."""
    proc = subprocess.run(
        ["git", "show", f"{HEAD_PIN}:memehound/scanner.py"],
        capture_output=True, cwd=REPO_ROOT)
    if proc.returncode != 0:
        pytest.skip(f"{HEAD_PIN} unreachable — dark-parity differential "
                    "needs the pinned commit in history")
    path = tmp_path / "head_scanner_dbc2789.py"
    path.write_bytes(proc.stdout)
    name = "memehound._head_scanner_dbc2789"
    spec = importlib.util.spec_from_file_location(name, str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def offline_config(tmp_path, tag, *, top_n=3):
    cfg = config.load(str(tmp_path / "nonexistent.yaml"))
    cfg._d["data_dir"] = str(tmp_path / f"data-{tag}")
    cfg._d["enrich_top_n"] = top_n
    return cfg


def scripted_sources(monkeypatch, state, *, fields_fn=market_fields):
    async def profiles():
        state["i"] += 1
        return list(MINTS)

    async def empty_dict(*_args):
        return {}

    async def pairs(mints):
        return {m: fields_fn(m, state["i"]) for m in mints
                if m in MINTS}

    monkeypatch.setattr(S_mod, "dex_profile_mints", profiles)
    monkeypatch.setattr(S_mod, "dex_boosted_mints", empty_dict)
    monkeypatch.setattr(S_mod, "gecko_pools", empty_dict)
    monkeypatch.setattr(S_mod, "gmgn_market_tokens", empty_dict)
    monkeypatch.setattr(S_mod, "dex_token_pairs", pairs)


def fresh_market_fields(mint, scan_i):
    """market_fields for tests running on the REAL clock: pair birth sits
    5 minutes ago so the radar age/staleness gates pass."""
    fields = market_fields(mint, scan_i)
    fields["pair_created_ms"] = int((time.time() - 300.0) * 1000)
    return fields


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


class ThinTapeWindow:
    """A present-but-thin stream: snapshot None forces the gecko fallback,
    and its mere presence arms the gecko_tape_max_per_scan quota line —
    without it that branch would sit outside the parity net."""

    def snapshot(self, _mint, _solp, _now):
        return None


def run_sequence(scanner_cls, cfg, state, enrich_sink, scans=4):
    """One full scripted run under the tick clock; returns the record."""
    state["i"] = -1
    del enrich_sink[:]
    clock = TickClock()
    real_time = time.time
    time.time = clock
    try:
        async def go():
            scanner = scanner_cls(cfg, rpc=FakeRpc(), audit=AuditSpy())
            scanner.enricher.tape_window = ThinTapeWindow()
            record = []
            for _ in range(scans):
                clock.advance()
                ranked = await scanner.scan()
                record.append({
                    "ranked": [t.mint for t in ranked],
                    "verdicts": {t.mint: t.verdict for t in ranked},
                })
            record.append({
                "snapshots": {m: token_snapshot(t) for m, t
                              in sorted(scanner.tokens.items())},
                "audit": list(scanner.audit.rows),
                "enrich": list(enrich_sink),
            })
            return record

        return asyncio.run(go())
    finally:
        time.time = real_time


def test_dark_parity_scan_matches_dbc2789(cfg, monkeypatch, tmp_path):
    head_mod = load_head_scanner(tmp_path)
    try:
        state = {"i": -1}
        scripted_sources(monkeypatch, state)
        scripted_enrich(monkeypatch)

        sink = []
        real_enrich = safety.Enricher.enrich

        async def spying(self, tok, receipt=None):
            sink.append((
                tok.mint, receipt is not None,
                None if self.gmgn_deep_allowed is None
                else tuple(sorted(self.gmgn_deep_allowed)),
                None if self.gecko_tape_allowed is None
                else tuple(sorted(self.gecko_tape_allowed)),
            ))
            if receipt is None:
                return await real_enrich(self, tok)
            return await real_enrich(self, tok, receipt=receipt)

        monkeypatch.setattr(safety.Enricher, "enrich", spying)

        # five seats over six mints: the deep (2) and tape (4) quota
        # boundaries both fall strictly INSIDE top, so an off-by-one on
        # either cap changes a recorded set instead of hiding at the edge
        head_record = run_sequence(
            head_mod.Scanner,
            offline_config(tmp_path, "head", top_n=5), state, sink)

        from memehound.scanner import Scanner
        built_record = run_sequence(
            Scanner,
            offline_config(tmp_path, "built", top_n=5), state, sink)

        assert built_record == head_record
        # the probe exercised real work: enrichment ran with a live deep
        # quota set and the deep evidence flipped a verdict
        final = head_record[-1]
        assert final["enrich"] and any(call[2] for call in final["enrich"])
        assert any("🔴" in scan["verdicts"].values()
                   for scan in head_record[:-1])
    finally:
        sys.modules.pop("memehound._head_scanner_dbc2789", None)


def test_main_side_never_touched_scanner_surface():
    """Standing guard for the post-merge baseline ruling: the dbc2789
    dark-parity baseline stays valid only while NO commit on main's
    merged-in side (merge-base..main tip) touches scanner.py. Any name
    in this log means the premise broke and the baseline must be
    re-ruled, not assumed."""
    proc = subprocess.run(
        ["git", "log", f"{MERGE_BASE_PIN}..{MAIN_TIP_PIN}", "--name-only",
         "--", "memehound/scanner.py"],
        capture_output=True, text=True, cwd=REPO_ROOT)
    if proc.returncode != 0:
        pytest.skip("git history unavailable — standing guard needs "
                    f"{MERGE_BASE_PIN}..{MAIN_TIP_PIN} reachable")
    assert proc.stdout.strip() == ""


def test_offload_holds_scan_cadence_where_inline_stalls(
        cfg, monkeypatch, tmp_path):
    state = {"i": -1}
    scripted_sources(monkeypatch, state, fields_fn=fresh_market_fields)
    scripted_enrich(monkeypatch)

    async def hang_forever(_mint):
        await asyncio.Event().wait()

    monkeypatch.setattr(S_mod, "rug_summary", hang_forever)

    # RED shape at HEAD semantics: flags off, the hung provider wedges
    # scan() past any discovery interval
    from memehound.scanner import Scanner
    cfg_inline = offline_config(tmp_path, "inline")

    async def inline_stalls():
        scanner = Scanner(cfg_inline, rpc=FakeRpc(), audit=AuditSpy())
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(scanner.scan(), timeout=1.5)

    asyncio.run(inline_stalls())

    # the 2J promise: flags on, same hang — cadence holds, queue absorbs
    from memehound import category2
    monkeypatch.setattr(category2, "SERVE_TIMEOUT_S", 0.2)
    cfg_off = offline_config(tmp_path, "offloaded")
    cfg_off._d["scan_interval_s"] = 0.05
    cfg_off._d["category2"] = {"enabled": True,
                               "enrichment_offloaded": True,
                               "queue_bound": 64}
    state["i"] = -1

    async def offloaded_flows():
        scanner = Scanner(cfg_off, rpc=FakeRpc(), audit=AuditSpy())
        runtime = category2.Category2Runtime(cfg_off, scanner)
        scanner.category2 = runtime
        stop = asyncio.Event()
        worker = asyncio.create_task(runtime.run(stop))
        durations = []
        for _ in range(3):
            t0 = time.perf_counter()
            await asyncio.wait_for(scanner.scan(), timeout=5.0)
            durations.append(time.perf_counter() - t0)
        stop.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        return durations, runtime

    durations, runtime = asyncio.run(offloaded_flows())
    assert all(d < 1.5 for d in durations)      # the inline bound that failed
    # every scan handed its seats to the queue instead of awaiting them
    assert runtime.queue.admitted + runtime.queue.deduped == 9
    assert runtime.queue.upgraded == 0
    assert sum(runtime.queue.shed_by_class.values()) == 0


def test_offload_flag_without_wired_runtime_keeps_inline_path(
        cfg, monkeypatch, tmp_path):
    """The seam flips only when the runtime is wired: a flag-on scanner
    with no runtime must keep enriching inline, never silently drop."""
    state = {"i": -1}
    scripted_sources(monkeypatch, state, fields_fn=fresh_market_fields)
    scripted_enrich(monkeypatch)
    cfg._d["enrich_top_n"] = 3
    cfg._d["category2"] = {"enabled": True, "enrichment_offloaded": True,
                           "queue_bound": 64}
    calls = []
    real_enrich = safety.Enricher.enrich

    async def counting(self, tok, receipt=None):
        calls.append(tok.mint)
        if receipt is None:
            return await real_enrich(self, tok)
        return await real_enrich(self, tok, receipt=receipt)

    monkeypatch.setattr(safety.Enricher, "enrich", counting)
    from memehound.scanner import Scanner
    scanner = Scanner(cfg, rpc=FakeRpc(), audit=AuditSpy())
    assert scanner.category2 is None
    asyncio.run(scanner.scan())
    assert len(calls) == 3
