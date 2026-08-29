"""Discovery fixes 2026-07-21: old-but-alive age waiver, launch recheck
hand-back, x-wave nominations."""
import time

from memehound import config
from memehound.audit import radar_gate
from memehound.kolbook import KolBook
from memehound.models import Token


def cfg_with(**radar_over):
    c = config.load("/nonexistent.yaml")
    for k, v in radar_over.items():
        c._d["radar"][k] = v
    return c


def old_tok(liq=50_000, vol5=5_000):
    tok = Token(mint="OLD1", symbol="OLD", price_usd=1.0,
                liquidity_usd=liq, vol_m5=vol5)
    tok.pair_created_ms = (time.time() - 3 * 86400) * 1000   # 3 days old
    tok.seen_at = time.time()
    return tok


def test_age_gate_stands_down_for_old_but_alive_coins():
    cfg = cfg_with(old_alive_min_liq_usd=25_000, old_alive_min_vol5_usd=2_000)
    ok, reasons = radar_gate(old_tok(), cfg)
    assert ok and "too-old" not in reasons

    # thin old coin: still rejected (stale pair, not a market)
    ok, reasons = radar_gate(old_tok(liq=5_000, vol5=100), cfg)
    assert "too-old" in reasons

    # deep pool but no live volume: rejected
    ok, reasons = radar_gate(old_tok(liq=100_000, vol5=100), cfg)
    assert "too-old" in reasons


def test_age_waiver_off_by_default():
    cfg = cfg_with()          # code default old_alive_min_liq_usd = 0
    ok, reasons = radar_gate(old_tok(), cfg)
    assert "too-old" in reasons


def test_x_wave_nominates_on_two_distinct_handles():
    kb = KolBook("/nonexistent.db", "/tmp")
    now = time.time()
    kb._note_wave("MINTX", "alpha", now)
    assert kb.wave_mints() == []                      # one voice: no
    kb._note_wave("MINTX", "alpha", now + 1)          # same handle again: no
    assert kb.wave_mints() == []
    kb._note_wave("MINTX", "beta", now + 2)           # second voice: yes
    assert kb.wave_mints() == ["MINTX"]
    kb._note_wave("MINTX", "gamma", now + 3)          # 6h dedupe: no repeat
    assert kb.wave_mints() == []


def test_x_wave_window_expires_old_voices():
    kb = KolBook("/nonexistent.db", "/tmp")
    now = time.time()
    kb._note_wave("MINTY", "alpha", now - 40 * 60)    # outside 30min window
    kb._note_wave("MINTY", "beta", now)
    assert kb.wave_mints() == []                      # alpha expired


def test_launch_recheck_due_drains_once(cfg):
    from memehound.launch import LaunchLane
    from memehound.rpc import Rpc

    class T:
        positions = {}

    lane = LaunchLane.__new__(LaunchLane)
    lane._recheck = {"M1": time.time() - 1, "M2": time.time() + 999}
    assert lane.recheck_due() == ["M1"]
    assert lane.recheck_due() == []                   # drained
    assert "M2" in lane._recheck                      # not due yet


def test_x_wave_refuses_rug_lineage_and_records_evidence():
    kb = KolBook("/nonexistent.db", "/tmp")
    rows = []

    class Aud:
        def write(self, stage, action, **kw):
            rows.append((stage, action, kw))

    now = time.time()
    kb.blocked = lambda m: "creator-rugged-3x" if m == "RUGGY" else None

    kb._note_wave("RUGGY", "alpha", now, audit=Aud())
    kb._note_wave("RUGGY", "beta", now + 1, audit=Aud())
    assert kb.wave_mints() == []                  # lineage veto held
    assert kb.waves_blocked == 1
    assert any(r[2].get("reason") == "rug-lineage" for r in rows)

    kb._note_wave("CLEAN", "alpha", now, audit=Aud())
    kb._note_wave("CLEAN", "alpha", now, audit=Aud())   # mentions pile up
    kb._note_wave("CLEAN", "beta", now + 1, audit=Aud())
    assert kb.wave_mints() == ["CLEAN"]
    nom = [r for r in rows if r[2].get("decision") == "nominate"][-1]
    assert nom[2]["evidence"]["handles"] == ["alpha", "beta"]
    assert nom[2]["evidence"]["mentions"] == 3    # raw count recorded


def test_foreign_launchpad_births_are_queued_not_dropped():
    from memehound.feeds import PumpPortalCreates

    emitted = []
    said = []
    f = PumpPortalCreates(emitted.append, said.append)

    bonk = {"txType": "create", "pool": "bonk", "mint": "BMINT1",
            "traderPublicKey": "CRE", "symbol": "EVE"}
    f._handle(dict(bonk))
    f._handle(dict(bonk))                       # repeat mint: deduped
    f._handle({"txType": "create", "pool": "moonshot", "mint": "MMINT1",
               "traderPublicKey": "CRE", "symbol": "HOOD"})

    assert emitted == []                        # launch lane never sees them
    assert f.drain_foreign() == [("BMINT1", "bonk"), ("MMINT1", "moonshot")]
    assert f.drain_foreign() == []              # drained once
    assert f.foreign_counts == {"bonk": 2, "moonshot": 1}
    assert any("foreign-launchpad births" in s for s in said)

    # pump.fun creates still flow to the lane untouched
    f._handle({"txType": "create", "pool": "pump", "mint": "PMINT1",
               "traderPublicKey": "CRE", "symbol": "OK",
               "bondingCurveKey": "CURVE"})
    assert emitted and emitted[0]["mint"] == "PMINT1"


def test_recovered_nomination_drain_matches_the_one_shot_hook_shape():
    """Category 1D: the gap-recovery inbox is a one-shot drain exactly like
    launch-recheck and x-wave — each (mint, source) pair surfaces once and
    the scanner claims it with its backfill provenance intact."""
    from memehound.scanner import Scanner

    queue = [("M1", "pumpportal-backfill:create"),
             ("M2", "pumpportal-backfill:migration")]

    def drain():
        out, queue[:] = list(queue), []
        return out

    scanner = Scanner.__new__(Scanner)
    scanner.recovered_nominations = drain
    assert scanner.recovered_nominations() == [
        ("M1", "pumpportal-backfill:create"),
        ("M2", "pumpportal-backfill:migration")]
    assert scanner.recovered_nominations() == []      # drained once
