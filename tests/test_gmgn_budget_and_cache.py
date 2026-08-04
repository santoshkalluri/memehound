"""GMGN fleet ceiling (gmgn_budget) + rug-verdict cache (gmgn_cache).

The two halves of the GMGN-blindness insurance: the shared polite limit that
makes the miner starve before a safety lookup does, and the creator memory
that keeps refusing known-dirty creators through an outage.
"""
import json
import time

import pytest

from memehound import gmgn_budget, gmgn_cache, gmgn_meter
from memehound.config import load as load_cfg
from memehound.models import Token
from memehound.safety import _rug_cache_fallback


def _write_meter(path, day, weight):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"day": day, "calls": 1, "weight": weight,
                   "outcomes": {"ok": 1}}, fh)


def _today():
    return time.gmtime().tm_yday


# ------------------------------------------------------------------- budget

def test_budget_sums_both_processes_same_day_only():
    bot, miner = gmgn_budget.METER_PATHS
    _write_meter(bot, _today(), 1000)
    _write_meter(miner, _today() - 1, 9999)      # yesterday's miner file
    assert gmgn_budget.combined_weight() == 1000  # UTC rollover: stale = 0
    _write_meter(miner, _today(), 500)
    gmgn_budget._cache.clear()
    assert gmgn_budget.combined_weight() == 1500


def test_miner_yields_before_bot():
    """The priority order in one number: combined spend between the two
    ceilings refuses the miner and still serves the bot."""
    bot, miner = gmgn_budget.METER_PATHS
    _write_meter(bot, _today(), 40_000)
    _write_meter(miner, _today(), 25_000)         # combined 65k
    gmgn_budget.configure(80_000, 60_000, role="miner")
    assert gmgn_budget.should_refuse() is True    # miner over its 60k bar
    gmgn_budget.ROLE = "bot"
    assert gmgn_budget.should_refuse() is False   # bot under the 80k bar
    _write_meter(bot, _today(), 60_000)           # combined 85k
    gmgn_budget._cache.clear()
    assert gmgn_budget.should_refuse() is True    # now even the bot stops


def test_budget_zero_ceiling_means_off_and_failure_is_open():
    bot, _ = gmgn_budget.METER_PATHS
    _write_meter(bot, _today(), 10**9)
    gmgn_budget.configure(0, 0, role="miner")
    assert gmgn_budget.should_refuse() is False   # 0 = legacy off
    gmgn_budget.configure(100, 50, role="bot")
    with open(bot, "w", encoding="utf-8") as fh:
        fh.write("{not json")                     # corrupt meter file
    gmgn_budget._cache.clear()
    assert gmgn_budget.combined_weight() == 0     # fail-open: counts as zero
    assert gmgn_budget.should_refuse() is False   # never blocks on breakage


def test_meter_accepts_skipped_budget_outside_call_invariant(tmp_path):
    gmgn_meter.record(["token", "security"], "skipped_budget", 1)
    snap = gmgn_meter.snapshot()
    assert snap["skipped_budget"] == 1
    assert snap["calls"] == sum(snap["outcomes"].values())  # invariant holds
    gmgn_meter.flush()
    with open(gmgn_meter.STATE_PATH, encoding="utf-8") as fh:
        assert json.load(fh)["skipped_budget"] == 1


# -------------------------------------------------------------------- cache

def _enable_cache(ttl_h=168):
    gmgn_cache.configure(True, ttl_h)


def test_cache_refuses_bad_creator_verdict_with_age():
    _enable_cache()
    gmgn_cache.note("MINTA", 0.59, now=1000.0)
    hit = gmgn_cache.lookup_bad("MINTA", now=1000.0 + 7200)
    assert hit is not None
    ratio, age_h = hit
    assert ratio == pytest.approx(0.59)
    assert age_h == pytest.approx(2.0)


def test_cache_unknown_stays_unknown():
    """Good ratios, misses and stale entries all answer None — the cache can
    only refuse, never upgrade, so unknown keeps today's exact meaning."""
    _enable_cache(ttl_h=24)
    gmgn_cache.note("CLEAN", 0.05, now=1000.0)          # below the red bar
    assert gmgn_cache.lookup_bad("CLEAN", now=2000.0) is None
    assert gmgn_cache.lookup_bad("NEVERSEEN", now=2000.0) is None
    gmgn_cache.note("OLDBAD", 0.9, now=1000.0)
    stale = 1000.0 + 25 * 3600                          # past the 24h TTL
    assert gmgn_cache.lookup_bad("OLDBAD", now=stale) is None


def test_cache_creator_layer_refuses_a_new_mint_by_dirty_creator():
    _enable_cache()
    gmgn_cache.set_index_loader(
        lambda: {"KNOWNRUG": ("CREATOR1", None, 0.0, True),
                 "NEWCOIN": ("CREATOR1", None, 0.0, True)})
    gmgn_cache.note("KNOWNRUG", 0.71, now=5000.0)
    hit = gmgn_cache.lookup_bad("NEWCOIN", now=5000.0 + 3600)
    assert hit is not None and hit[0] == pytest.approx(0.71)


def test_cache_survives_restart_and_corrupt_state(tmp_path):
    _enable_cache()
    gmgn_cache.note("PERSIST", 0.8, now=100.0)
    gmgn_cache.flush()
    gmgn_cache._state = None                            # fresh process
    assert gmgn_cache.lookup_bad("PERSIST", now=200.0) is not None
    with open(gmgn_cache.STATE_PATH, "w", encoding="utf-8") as fh:
        fh.write("garbage")
    gmgn_cache._state = None
    assert gmgn_cache.lookup_bad("PERSIST", now=200.0) is None  # no raise


def test_cache_bounded_eviction_drops_oldest(monkeypatch):
    _enable_cache()
    monkeypatch.setattr(gmgn_cache, "MAX_ENTRIES", 3)
    for i, mint in enumerate(["M1", "M2", "M3", "M4"]):
        gmgn_cache.note(mint, 0.9, now=1000.0 + i)
    st = gmgn_cache._st()
    assert len(st["mints"]) == 3 and "M1" not in st["mints"]


def test_cache_disabled_is_a_noop():
    gmgn_cache.configure(False, 168)
    gmgn_cache.note("MINTX", 0.99, now=1000.0)
    assert gmgn_cache.lookup_bad("MINTX", now=1001.0) is None


# ---------------------------------------------------- safety gate fallback

def _tok(mint="FALLBACK"):
    return Token(mint=mint, symbol="T", name="t")


def _gmgn_on_cfg(tmp_path):
    cfg = load_cfg(str(tmp_path / "nonexistent.yaml"))
    cfg._d["gmgn"]["enabled"] = True
    return cfg


def test_fallback_refuses_from_cache_and_stamps_evidence(tmp_path):
    _enable_cache()
    gmgn_cache.note("FALLBACK", 0.66, now=time.time() - 3600)
    tok = _tok()
    _rug_cache_fallback(tok, _gmgn_on_cfg(tmp_path),
                        may_fetch_gmgn=True, gmgn={})   # fetch came back empty
    assert tok.gmgn_rug_ratio == pytest.approx(0.66)
    assert tok.gmgn_rug_src == "cache"
    assert tok.gmgn_rug_age_h == pytest.approx(1.0, abs=0.2)
    from memehound.audit import token_snapshot
    ev = token_snapshot(tok)
    assert ev["rug_src"] == "cache" and ev["rug_age_h"] is not None


def test_fallback_never_overrides_live_and_respects_gmgn_off(tmp_path):
    _enable_cache()
    gmgn_cache.note("FALLBACK", 0.99, now=time.time())
    tok = _tok()
    tok.gmgn_rug_ratio = 0.1                            # live value present
    _rug_cache_fallback(tok, _gmgn_on_cfg(tmp_path), True, {})
    assert tok.gmgn_rug_ratio == 0.1 and tok.gmgn_rug_src == ""
    tok2 = _tok()
    cfg_off = load_cfg(str(tmp_path / "nonexistent.yaml"))  # gmgn disabled
    _rug_cache_fallback(tok2, cfg_off, True, {})
    assert tok2.gmgn_rug_ratio is None                  # legacy behavior kept
    tok3 = _tok()
    _rug_cache_fallback(tok3, _gmgn_on_cfg(tmp_path),
                        may_fetch_gmgn=False, gmgn={})  # deep not attempted
    assert tok3.gmgn_rug_ratio is None
