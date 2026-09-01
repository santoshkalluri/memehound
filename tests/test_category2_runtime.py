"""Category 2 Phase B2 attack pins: worker spine (2J), priority set (2E
frame), offload quotas (2C), health testimony (2I start).

Pinned RED before memehound/category2.py exists. Each test injects the
fault the spec promises to survive:

- shed order: a full queue sheds the LOWEST class first, classes 1-2
  (positions/pending) are never shed and always admit;
- dedupe/upgrade: one queue row per mint, class only ever rises;
- crash isolation: a poisoned enrich is counted, backed off, and never
  reaches the caller; the next clean cycle resets the backoff;
- re-score-after-enrich: the runtime's served verdict equals the inline
  path's for the same inputs;
- quota conservation: per-cycle gmgn-deep and gecko-tape spends stay at
  the same ceilings the inline block enforced per scan;
- health file: atomic tmp+rename (a failed rename leaves the previous
  snapshot whole), counters move, credential strings never appear;
- arming order: category2.enrichment_offloaded without category2.enabled
  is refused loudly at config load, like the discovery ladder.

The category2 import stays lazy so the config-ladder pins run (and fail
red) even while the module does not exist yet.
"""
import asyncio
import json
import os
import time

import pytest
import yaml

from memehound import config, safety
from memehound.models import Token


def run(coro):
    return asyncio.run(coro)


def c2():
    from memehound import category2
    return category2


# --------------------------------------------------- config arming ladder


def _load_with(tmp_path, category2_section):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"category2": category2_section}),
                    encoding="utf-8")
    return config.load(str(path))


def test_offloaded_without_enabled_refused_at_load(tmp_path):
    with pytest.raises(ValueError, match="category2.enrichment_offloaded"):
        _load_with(tmp_path, {"enrichment_offloaded": True})


def test_non_boolean_category2_flags_refused(tmp_path):
    with pytest.raises(ValueError, match="must be boolean"):
        _load_with(tmp_path, {"enabled": "yes"})


def test_category2_defaults_are_dark(cfg):
    assert cfg.category2.enabled is False
    assert cfg.category2.enrichment_offloaded is False
    assert cfg.category2.queue_bound == 64


def test_armed_ladder_loads_in_order(tmp_path):
    loaded = _load_with(tmp_path, {"enabled": True,
                                   "enrichment_offloaded": True})
    assert loaded.category2.enabled is True
    assert loaded.category2.enrichment_offloaded is True


# ------------------------------------------------- queue frame (2E order)


def test_shed_hits_lowest_class_first_and_positions_always_admit():
    mod = c2()
    q = mod.Category2Queue(bound=6)
    for i in range(4):
        assert q.submit(f"F{i}", mod.CLASS_FOMO_TREND, now=1.0) == "admitted"
    for i in range(2):
        assert q.submit(f"W{i}", mod.CLASS_WATCHLIST, now=2.0) == "admitted"
    assert len(q) == 6

    # full queue, better class arriving: the worst fomo row goes first
    assert q.submit("M0", mod.CLASS_MENTION, now=3.0) == "admitted"
    assert q.shed_by_class == {mod.CLASS_FOMO_TREND: 1}
    assert "F3" not in q and "F0" in q          # newest of the worst class

    # position class admits into a still-full queue by shedding downward
    assert q.submit("P0", mod.CLASS_POSITION, now=4.0) == "admitted"
    assert q.shed_by_class == {mod.CLASS_FOMO_TREND: 2}
    assert len(q) == 6
    assert mod.CLASS_POSITION not in [
        k for k in q.shed_by_class if k <= mod.CLASS_PENDING]

    # nothing sheddable below the bound: protected classes grow PAST it
    q2 = mod.Category2Queue(bound=2)
    assert q2.submit("A", mod.CLASS_POSITION, now=1.0) == "admitted"
    assert q2.submit("B", mod.CLASS_PENDING, now=1.0) == "admitted"
    assert q2.submit("C", mod.CLASS_POSITION, now=1.0) == "admitted"
    assert len(q2) == 3 and q2.shed_by_class == {}

    # an incoming row no better than the worst present sheds ITSELF
    q3 = mod.Category2Queue(bound=1)
    assert q3.submit("KEEP", mod.CLASS_WATCHLIST, now=1.0) == "admitted"
    assert q3.submit("LATE", mod.CLASS_WATCHLIST, now=2.0) == "shed"
    assert q3.shed_by_class == {mod.CLASS_WATCHLIST: 1}
    assert "KEEP" in q3 and "LATE" not in q3

    # a candidate can never displace a position
    q4 = mod.Category2Queue(bound=1)
    assert q4.submit("POS", mod.CLASS_POSITION, now=1.0) == "admitted"
    assert q4.submit("CAND", mod.CLASS_CANDIDATE, now=2.0) == "shed"
    assert "POS" in q4 and q4.shed_by_class == {mod.CLASS_CANDIDATE: 1}


def test_dedupe_one_row_per_mint_and_class_only_rises():
    mod = c2()
    q = mod.Category2Queue(bound=8)
    assert q.submit("M", mod.CLASS_CANDIDATE, now=1.0) == "admitted"
    assert q.submit("M", mod.CLASS_CANDIDATE, now=2.0) == "deduped"
    assert q.submit("M", mod.CLASS_WATCHLIST, now=3.0) == "deduped"
    assert len(q) == 1 and q.deduped == 2
    assert q.entries() == [("M", mod.CLASS_CANDIDATE)]

    assert q.submit("M", mod.CLASS_POSITION, now=4.0) == "upgraded"
    assert len(q) == 1 and q.upgraded == 1
    assert q.entries() == [("M", mod.CLASS_POSITION)]


def test_take_serves_class_order_then_arrival_order():
    mod = c2()
    q = mod.Category2Queue(bound=8)
    q.submit("C1", mod.CLASS_CANDIDATE, now=1.0)
    q.submit("W1", mod.CLASS_WATCHLIST, now=2.0)
    q.submit("P1", mod.CLASS_POSITION, now=3.0)
    q.submit("C2", mod.CLASS_CANDIDATE, now=4.0)
    served = [item.mint for item in q.take(3)]
    assert served == ["P1", "C1", "C2"]
    assert q.entries() == [("W1", mod.CLASS_WATCHLIST)]


def test_lane_frame_exists_for_phase_c():
    mod = c2()
    assert mod.LANES == ("immediate", "fast", "normal", "slow")
    assert [mod.CLASS_POSITION, mod.CLASS_PENDING, mod.CLASS_CANDIDATE,
            mod.CLASS_MENTION, mod.CLASS_WATCHLIST, mod.CLASS_FOMO_TREND] \
        == [1, 2, 3, 4, 5, 6]


# ------------------------------------------------- runtime serving (2J/2C)


class FakeRpc:
    async def mint_info(self, _mint):
        return {"mint_renounced": True, "freeze_renounced": True,
                "decimals": 9, "supply": 1_000_000_000.0,
                "token2022": False, "t22_traps": [], "xfer_fee_bps": 0}

    async def top10_pct(self, _mint, _supply):
        return 12.0

    def unavailable(self, _method):
        return False


def wire_enrich_sources(monkeypatch, *, deep_payload=None, rug_poison=None):
    """Offline, deterministic providers for Enricher.enrich."""
    calls = {"rug": [], "deep": [], "gecko": [], "trip": []}
    poison = dict(rug_poison or {})

    async def rug_summary(mint):
        calls["rug"].append(mint)
        if mint in poison:
            raise poison[mint]
        return {"score": 5, "risks": []}

    async def gmgn_deep(mint, _gcfg):
        calls["deep"].append(mint)
        return dict(deep_payload or {})

    async def roundtrip(mint, _sol, **_kw):
        calls["trip"].append(mint)
        return 96.0

    async def gecko_trades(pair):
        calls["gecko"].append(pair)
        return []

    async def sol_price():
        return 150.0

    monkeypatch.setattr("memehound.safety.S.rug_summary", rug_summary)
    monkeypatch.setattr("memehound.safety.S.gmgn_token_deep", gmgn_deep)
    monkeypatch.setattr("memehound.safety.S.roundtrip_pct", roundtrip)
    monkeypatch.setattr("memehound.safety.S.gecko_trades", gecko_trades)
    monkeypatch.setattr("memehound.safety.S.sol_price", sol_price)
    return calls


def offline_scanner(cfg, monkeypatch, *, top_n=5):
    async def empty_list():
        return []

    async def empty_dict(*_args):
        return {}

    cfg._d["enrich_top_n"] = top_n
    monkeypatch.setattr("memehound.scanner.S.dex_profile_mints", empty_list)
    monkeypatch.setattr("memehound.scanner.S.dex_boosted_mints", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gecko_pools", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.gmgn_market_tokens", empty_dict)
    monkeypatch.setattr("memehound.scanner.S.dex_token_pairs", empty_dict)
    from memehound.scanner import Scanner
    return Scanner(cfg, rpc=FakeRpc(), audit=None)


def seed_token(scanner, mint):
    tok = Token(mint=mint, symbol=mint, price_usd=1.0,
                liquidity_usd=50_000.0, vol_m5=5_000.0, vol_h1=20_000.0,
                buys_m5=20, sells_m5=5, chg_m5=3.0,
                pair_address=f"PAIR-{mint}", dex="test")
    tok.seen_at = time.time()
    tok._pair_market_seen_at = tok.seen_at
    scanner.tokens[mint] = tok
    return tok


def make_runtime(cfg, scanner, *, bound=64, **kw):
    mod = c2()
    cfg._d["category2"] = {"enabled": True, "enrichment_offloaded": True,
                           "queue_bound": bound}
    runtime = mod.Category2Runtime(cfg, scanner, **kw)
    scanner.category2 = runtime
    return runtime


def test_submit_upgrades_to_true_class_via_providers(cfg, monkeypatch):
    scanner = offline_scanner(cfg, monkeypatch)
    mod = c2()
    runtime = make_runtime(cfg, scanner,
                           positions_fn=lambda: {"POS"},
                           pending_fn=lambda: {"PEND"})
    runtime.submit("POS")
    runtime.submit("PEND")
    runtime.submit("CAND")
    assert runtime.queue.entries() == [
        ("POS", mod.CLASS_POSITION), ("PEND", mod.CLASS_PENDING),
        ("CAND", mod.CLASS_CANDIDATE)]

    # a broken provider must not break admission from the discovery clock
    def explode():
        raise RuntimeError("provider down")

    runtime2 = make_runtime(cfg, offline_scanner(cfg, monkeypatch),
                            positions_fn=explode)
    assert runtime2.submit("X") == "admitted"
    assert runtime2.queue.entries() == [("X", mod.CLASS_CANDIDATE)]


def test_poisoned_enrich_counted_backed_off_and_kept_serving(
        cfg, monkeypatch):
    secret = "SECRET-GMGN-KEY-123456"
    cfg._d["gmgn_key"] = secret
    scanner = offline_scanner(cfg, monkeypatch)
    wire_enrich_sources(
        monkeypatch,
        rug_poison={"BAD": RuntimeError(f"poisoned enrich {secret}")})
    seed_token(scanner, "BAD")
    seed_token(scanner, "OK1")
    runtime = make_runtime(cfg, scanner)
    runtime.submit("BAD")
    runtime.submit("OK1")

    run(runtime._cycle())

    assert runtime.enrich_fail == 1 and runtime.enrich_ok == 1
    assert runtime.crashes == 1
    assert "poisoned enrich" in runtime.last_error
    assert secret not in runtime.last_error
    # served alongside the poison: the healthy token was scored
    assert scanner.tokens["OK1"].roundtrip_pct == 96.0
    # the failing cycle arms backoff; a clean one resets it
    interval = float(cfg.scan_interval_s)
    assert runtime._cycle_delay(0.0) > interval
    del scanner.tokens["BAD"]
    runtime.submit("OK1")
    run(runtime._cycle())
    assert runtime._cycle_delay(0.0) <= interval


def test_worker_loop_survives_cycle_crashes_and_stops_cleanly(
        cfg, monkeypatch):
    mod = c2()
    scanner = offline_scanner(cfg, monkeypatch)
    runtime = make_runtime(cfg, scanner)
    cfg._d["scan_interval_s"] = 0.01
    monkeypatch.setattr(mod, "CRASH_BACKOFF_CAP_S", 0.02)
    monkeypatch.setattr(mod, "HEALTH_INTERVAL_S", 0.05)

    async def boom():
        raise RuntimeError("cycle bomb")

    monkeypatch.setattr(runtime, "_cycle", boom)

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(runtime.run(stop))
        await asyncio.sleep(0.25)
        assert runtime.crashes >= 2         # crashed, kept looping
        stop.set()
        await asyncio.wait_for(task, 2.0)

    run(scenario())
    assert "cycle bomb" in runtime.last_error
    # the loop's own health task wrote the daemon's testimony
    path = os.path.join(cfg.data_dir, "category2-health.json")
    with open(path, encoding="utf-8") as fh:
        snapshot = json.load(fh)
    assert snapshot["runtime"]["crashes"] >= 2
    assert "cycle bomb" in snapshot["runtime"]["last_error"]


def test_runtime_rescore_matches_the_inline_shape(cfg, monkeypatch):
    scanner = offline_scanner(cfg, monkeypatch)
    wire_enrich_sources(monkeypatch)
    tok = seed_token(scanner, "FLIP")
    safety.score(tok, cfg)
    pre_verdict = tok.verdict
    assert pre_verdict == "🔴"      # unknowns score low before evidence

    runtime = make_runtime(cfg, scanner)
    runtime.submit("FLIP")
    run(runtime._cycle())

    # twin through the inline call shape: enrich() then score(), same inputs
    twin_scanner = offline_scanner(cfg, monkeypatch)
    twin = seed_token(twin_scanner, "FLIP")

    async def inline():
        await twin_scanner.enricher.enrich(twin)
        safety.score(twin, cfg)

    run(inline())
    assert tok.verdict == twin.verdict
    assert (tok.safety, tok.momentum, tok.score) \
        == (twin.safety, twin.momentum, twin.score)
    assert tok.verdict != pre_verdict           # the enrichment flipped it


def test_offload_respects_per_cycle_deep_and_tape_quotas(cfg, monkeypatch):
    scanner = offline_scanner(cfg, monkeypatch, top_n=5)
    calls = wire_enrich_sources(monkeypatch)

    class StubWindow:
        def snapshot(self, _mint, _solp, _now):
            return None                 # thin stream: gecko fallback path

    scanner.enricher.tape_window = StubWindow()
    for i in range(12):
        seed_token(scanner, f"T{i:02d}")
    runtime = make_runtime(cfg, scanner)
    for i in range(12):
        runtime.submit(f"T{i:02d}")

    run(runtime._cycle())
    assert len(calls["deep"]) == 2      # gmgn.deep_max_per_scan ceiling
    assert len(calls["gecko"]) == 4     # radar gecko_tape_max_per_scan
    assert runtime.served == 5          # enrich_top_n breadth per cycle

    run(runtime._cycle())
    assert len(calls["deep"]) == 4 and len(calls["gecko"]) == 8

    # the shared enricher is never left restricted between cycles
    assert scanner.enricher.gmgn_deep_allowed is None
    assert scanner.enricher.gecko_tape_allowed is None


def test_expired_queue_rows_are_counted_not_crashed(cfg, monkeypatch):
    scanner = offline_scanner(cfg, monkeypatch)
    wire_enrich_sources(monkeypatch)
    runtime = make_runtime(cfg, scanner)
    runtime.submit("GONE")              # never seeded: pruned before serve
    run(runtime._cycle())
    assert runtime.expired == 1 and runtime.crashes == 0


# ---------------------------------------------------- health surface (2I)


def test_health_file_atomic_counters_move_and_no_secrets(cfg, monkeypatch):
    secret = "HEALTH-SECRET-KEY-987654"
    cfg._d["gmgn_key"] = secret
    scanner = offline_scanner(cfg, monkeypatch)
    wire_enrich_sources(
        monkeypatch,
        rug_poison={"BAD": RuntimeError(f"boom {secret}")})
    seed_token(scanner, "BAD")
    seed_token(scanner, "OK1")
    runtime = make_runtime(cfg, scanner, bound=7)
    runtime.submit("BAD")
    runtime.submit("OK1")
    run(runtime._cycle())

    runtime.write_health()
    path = os.path.join(cfg.data_dir, "category2-health.json")
    with open(path, encoding="utf-8") as fh:
        raw = fh.read()
    assert secret not in raw
    first = json.loads(raw)
    assert first["version"] == 1 and first["generated_at"] > 0
    # phase C added the fomo_evidence flag, phase D the evidence_shadow
    # flag, to the testimony (both dark here) — this equality is the
    # ladder's exhaustive-flags pin: a new stage flag must extend it
    # CONSCIOUSLY, in the commit that adds the stage
    assert first["flags"] == {"enabled": True, "enrichment_offloaded": True,
                              "fomo_evidence": False,
                              "evidence_shadow": False}
    assert first["queue"]["bound"] == 7 and first["queue"]["depth"] == 0
    counters = first["counters"]
    assert counters["admitted"] == 2 and counters["served"] == 1
    assert counters["enrich_ok"] == 1 and counters["enrich_fail"] == 1
    assert first["runtime"]["crashes"] == 1
    assert "boom" in first["runtime"]["last_error"]
    assert set(first["lanes"]) == {"immediate", "fast", "normal", "slow"}
    assert first["lanes"]["slow"]["last_cycle_s"] is not None
    assert first["lanes"]["immediate"]["served"] == 0

    # torn-write attack: a failed rename leaves the previous snapshot whole
    def refuse(_src, _dst):
        raise OSError("disk full")

    real_replace = os.replace
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError):
        runtime.write_health()
    monkeypatch.setattr(os, "replace", real_replace)
    with open(path, encoding="utf-8") as fh:
        assert json.load(fh) == first
    leftovers = [name for name in os.listdir(cfg.data_dir)
                 if "category2-health" in name
                 and name != "category2-health.json"]
    assert leftovers == []

    # counters move on the next write
    runtime.submit("OK1")
    runtime.write_health()
    with open(path, encoding="utf-8") as fh:
        second = json.load(fh)
    assert second["counters"]["admitted"] == 3
    assert second["queue"]["depth"] == 1
