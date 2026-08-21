"""The lane tuner's honesty rules, pinned.

The tuner is a report-only factory; the only way it can do damage is by
lying — tuning on era-1 fiction, promoting thin samples, or double-dipping
on the whale contract's experimental exits. Each of those is a test here,
plus the sim conventions (harsh fills, mortality, always-fire rugs) the
stop audit documented so nobody repeats its first-pass mistakes.
"""
import json
import os

from memehound import lanetuner as lt


def _row(**kw):
    return json.dumps(kw)


def _write_ledger(path, rows):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(rows) + "\n")


T0 = 1_785_900_000.0


def _open(mint="M1", t=T0, price=1.0, sol=0.06, reason="re-look:stack",
          era=2, **kw):
    return _row(t=t, kind="open", mint=mint, price=price, sol=sol,
                reason=reason, pricing_era=era, **kw)


def _close(mint="M1", t=T0 + 600, price=0.8, frac=1.0, reason="stop-loss",
           pnl=-1.0, era=2, **kw):
    return _row(t=t, kind="close", mint=mint, price=price, fraction=frac,
                reason=reason, pnl_usd=pnl, pricing_era=era, **kw)


# ---------------------------------------------------------------- era gate

def test_era1_rows_never_enter(tmp_path):
    led = tmp_path / "ledger.jsonl"
    _write_ledger(str(led), [
        _open(mint="OLD", era=0),           # unstamped = era-1: never enters
        _close(mint="OLD", era=0),
        _open(mint="OLD1", era=1),          # explicit era-1: never enters
        _close(mint="OLD1", era=1),
        _open(mint="NEW", era=2),
        _close(mint="NEW", era=2),
    ])
    rows = list(lt.iter_era2_rows([str(led)]))
    assert {r["mint"] for r in rows} == {"NEW"}
    eps, _stats = lt.build_episodes(rows)
    assert [ep["mint"] for ep in eps] == ["NEW"]


def test_era_gate_survives_junk_era_values(tmp_path):
    led = tmp_path / "ledger.jsonl"
    _write_ledger(str(led), [
        _row(t=T0, kind="open", mint="J", price=1.0, sol=0.06,
             reason="copy:abc", pricing_era="garbage"),
        _open(mint="EXACT", era=3),         # exact-route is a separate ruler
        _open(mint="OK", era=2),
    ])
    rows = list(lt.iter_era2_rows([str(led)]))
    assert [r["mint"] for r in rows] == ["OK"]


# ------------------------------------------------------- thin-n discipline

def test_thin_n_never_candidate_no_matter_the_delta():
    assert lt.tag_for(n=lt.THIN_N - 1, actual_usd=-100.0,
                      delta_usd=10_000.0) == "thin"
    assert lt.tag_for(n=0, actual_usd=0.0, delta_usd=10_000.0) == "thin"


def test_noise_and_candidate_tags():
    # delta under 20% of |actual| (with $10 floor) is noise
    assert lt.tag_for(n=50, actual_usd=-100.0, delta_usd=19.0) == "noise"
    assert lt.tag_for(n=50, actual_usd=0.0, delta_usd=9.0) == "noise"
    # negative delta (current already best) can never be a candidate
    assert lt.tag_for(n=500, actual_usd=-100.0, delta_usd=-50.0) == "noise"
    assert lt.tag_for(n=50, actual_usd=-100.0, delta_usd=45.0) == "CANDIDATE"


# ------------------------------------------------- whale contract excluded

def test_whale_ab_episodes_are_tagged_and_skipped(tmp_path):
    led = tmp_path / "ledger.jsonl"
    _write_ledger(str(led), [
        _open(mint="W1", reason="copy:abc", whale_arm="w"),
        _close(mint="W1", reason="trailing-stop"),
        _open(mint="W2", reason="copy:abc"),
        _row(t=T0 + 60, kind="whale_contract", mint="W2", pricing_era=2,
             frm="normal", to="whale", whale_arm="w"),
        _close(mint="W2", reason="trailing-stop"),
        _open(mint="C1", reason="copy:abc"),          # control-arm close
        _close(mint="C1", reason="trailing-stop", whale_arm="c"),
        _open(mint="OK", reason="copy:abc"),
        _close(mint="OK", reason="trailing-stop"),
    ])
    eps, stats = lt.build_episodes(lt.iter_era2_rows([str(led)]))
    assert [ep["mint"] for ep in eps] == ["OK"]
    assert stats["whale_excluded"] == 3


# ------------------------------------------------------------ episode join

def test_lane_split_and_s_tier_copy():
    assert lt.lane_of({"reason": "copy:abc", "sol": 0.06}) == "copy"
    assert lt.lane_of({"reason": "copy:abc", "sol": 0.3}) == "s-tier-copy"
    assert lt.lane_of({"reason": "re-look:cleaned"}) == "re-look"
    assert lt.lane_of({"reason": None}) == "unknown"


def test_orphan_microbag_closes_attach_to_their_episode(tmp_path):
    led = tmp_path / "ledger.jsonl"
    _write_ledger(str(led), [
        _open(mint="M1", reason="copy:abc"),
        _close(mint="M1", frac=1.0, reason="trailing-stop", pnl=2.0),
        _close(mint="M1", t=T0 + 9000, frac=1.0, reason="micro-bag-trail",
               pnl=0.5),
    ])
    eps, stats = lt.build_episodes(lt.iter_era2_rows([str(led)]))
    assert len(eps) == 1
    assert eps[0]["pnl_actual"] == 2.5
    assert stats["orphan_closes"] == 1


# ------------------------------------------------------------ sim honesty

def _ep(mint="M1", entry=1.0, sol=1.0, closes=(), fully=False, fct=None):
    return {"mint": mint, "lane": "copy", "t0": T0, "entry": entry,
            "sol": sol, "closes": list(closes), "pnl_actual": 0.0,
            "whale": False, "relook_arm": "", "final_close_t": fct,
            "fully_closed": fully}


def test_stop_fill_is_harsh_gap_through():
    # price gaps straight to 0.5 (past a -20 level of 0.8): fill is the
    # crossing print x 0.9, never the friendly level
    ep = _ep(sol=1.0)
    path = [(T0, 1.0), (T0 + 60, 0.5)]
    pnl = lt.replay(ep, path, -20, None, 40, 45)
    basis = 1.0 * lt.SOL_USD
    assert pnl == round(basis * (0.5 * 0.9 - 1.0), 10)


def test_rug_class_always_fires_even_with_no_stop():
    # combo says "no stop, no cap" — the real route-stop still fires at
    # its actual time and fill
    ep = _ep(closes=[(T0 + 120, 0.4, 1.0, "route-stop")], fully=True,
             fct=T0 + 120)
    path = [(T0, 1.0), (T0 + 60, 0.9), (T0 + 600, 2.0)]
    pnl = lt.replay(ep, path, None, None, 60, 55)
    basis = lt.SOL_USD
    assert pnl == basis * (0.4 - 1.0)


def test_mortality_rule_dead_coin_rides_to_zero():
    # the real book stopped out at T0+600; the coin never printed again
    # and was falling — a wider stop does NOT get to mark at the last
    # optimistic print, it rides to zero
    ep = _ep(closes=[(T0 + 600, 0.78, 1.0, "stop-loss")], fully=True,
             fct=T0 + 600)
    path = [(T0, 1.0), (T0 + 300, 0.9), (T0 + 500, 0.7)]
    pnl = lt.replay(ep, path, -50, None, 60, 55)     # -50 never touched
    assert pnl == -1.0 * lt.SOL_USD                  # full basis lost


def test_surviving_coin_marks_at_last_print_with_haircut():
    # same shape but the coin kept printing well after the real exit —
    # not dead; remainder marks at last print x 0.97
    ep = _ep(closes=[(T0 + 600, 0.78, 1.0, "stop-loss")], fully=True,
             fct=T0 + 600)
    path = [(T0, 1.0), (T0 + 500, 0.9), (T0 + 4000, 1.1)]
    pnl = lt.replay(ep, path, -50, None, 60, 55)
    basis = lt.SOL_USD
    assert abs(pnl - basis * (1.1 * 0.97 - 1.0)) < 1e-9


def test_bank_then_trail_ladder():
    ep = _ep(sol=1.0)
    # +60 bank hits at 1.7, peak 2.0, trail 35 fires at 1.3 (x0.9)
    path = [(T0, 1.0), (T0 + 60, 1.7), (T0 + 120, 2.0), (T0 + 180, 1.3),
            (T0 + 240, 1.25)]
    pnl = lt.replay(ep, path, None, None, 60, 35)
    basis = lt.SOL_USD
    want = (0.25 * basis * (1.7 * 0.97 - 1.0)
            + 0.75 * basis * (1.3 * 0.9 - 1.0))
    assert abs(pnl - want) < 1e-9


def test_hold_cap_sells_at_first_print_past_cap():
    ep = _ep()
    path = [(T0, 1.0), (T0 + 1800, 1.2), (T0 + 4000, 1.4),
            (T0 + 9000, 3.0)]
    pnl = lt.replay(ep, path, None, 1, 60, 55)       # 1h cap
    basis = lt.SOL_USD
    assert abs(pnl - basis * (1.4 * 0.97 - 1.0)) < 1e-9


def test_corrupt_prints_winsorized_at_50x():
    ep = _ep(fully=False)
    path = [(T0, 1.0), (T0 + 60, 400.0)]             # lone 400x print
    pnl = lt.replay(ep, path, None, None, 30, 55)
    basis = lt.SOL_USD
    # bank quarter at 50x (capped), remainder marks at 50x (capped) x0.97
    want = (0.25 * basis * (50.0 * 0.97 - 1.0)
            + 0.75 * basis * (50.0 * 0.97 - 1.0))
    assert abs(pnl - want) < 1e-9


def test_grid_is_bounded():
    assert len(lt.COMBOS) == 180                     # 5 x 4 x 3 x 3


# ------------------------------------------------------------- the report

def _tiny_data(tmp_path, n_eps=2):
    data = tmp_path / "data"
    data.mkdir()
    rows = []
    for i in range(n_eps):
        m = "MINT%d" % i
        rows.append(_open(mint=m, t=T0 + i * 100, reason="copy:abc"))
        rows.append(_close(mint=m, t=T0 + i * 100 + 600, price=0.75,
                           reason="stop-loss", pnl=-1.2))
    _write_ledger(str(data / "ledger.jsonl"), rows)
    with open(str(data / "shadow-scored.jsonl"), "w") as fh:
        fh.write(_row(mint="MINT0", t0=T0, p0=1.0, p15=0.9, p60=0.8,
                      p240=0.7) + "\n")
    return str(data)


def test_report_states_its_own_sample_window(tmp_path):
    data = _tiny_data(tmp_path)
    out = os.path.join(data, "lane-tuner")
    line = lt.run(data, out, today="20260805")
    text = open(os.path.join(out, "report-20260805.md")).read()
    assert "Sample window:" in text
    assert "2026-08-05" in text                      # actual dates, stated
    assert "era-1 and exact-route era-3 rows never enter" in text
    assert "lane tuner:" in line


def test_thin_inaugural_lanes_are_labeled_thin_in_report(tmp_path):
    data = _tiny_data(tmp_path, n_eps=2)
    out = os.path.join(data, "lane-tuner")
    line = lt.run(data, out, today="20260805")
    latest = json.load(open(os.path.join(out, "latest.json")))
    assert latest["lanes"]["copy"]["tag"] == "thin"
    assert latest["candidates"] == []
    assert "thin-n" in line


def test_latest_json_carries_exclusions_and_grid_size(tmp_path):
    data = _tiny_data(tmp_path)
    out = os.path.join(data, "lane-tuner")
    lt.run(data, out, today="20260805")
    latest = json.load(open(os.path.join(out, "latest.json")))
    assert latest["era"] == 2
    assert latest["grid_combos"] == 180
    assert "whale_ab_episodes" in latest["excluded"]
    assert latest["window"]["days"] >= 0


def test_one_liner_formats_candidates():
    lanes = {
        "re-look": {"tag": "CANDIDATE", "delta_usd": 31.0,
                    "best_combo": "stop -40 / hold 4h / bank +40 / "
                                  "trail 45"},
        "copy": {"tag": "noise", "delta_usd": 1.0, "best_combo": "x"},
        "launch": {"tag": "thin", "delta_usd": 0.0, "best_combo": "x"},
        "accum": {"tag": "thin", "delta_usd": 0.0, "best_combo": "x"},
    }
    line = lt.one_liner(lanes)
    assert line.startswith("lane tuner: 1 candidate (re-look ")
    assert "+$31" in line
    assert line.endswith("2 lanes thin-n")
