"""Slow lane: moonbag grading evidence, candidacy, roster, day-scale exits."""
import time

from memehound import scout
from memehound.models import WalletEvent


def ev(side, mint, qty, sol, ts, wallet="W"):
    return WalletEvent(wallet=wallet, side=side, mint=mint, token_amount=qty,
                       sol_amount=sol, sig="s", ts=ts)


# ---------------------------------------------------------------- bag metric

def test_bag_counted_for_kept_position():
    """Buy 3 days ago, sell only half: the kept half is a bag."""
    t0 = time.time() - 3 * 86400
    events = [ev("BUY", "A", 1000, 1.0, t0),
              ev("SELL", "A", 500, 0.8, t0 + 600)]
    g = scout.grade(events, "W")
    assert g.bags_held == 1
    assert 71 < g.oldest_bag_h < 73          # ~72h old


def test_full_exit_is_not_a_bag():
    t0 = time.time() - 3 * 86400
    events = [ev("BUY", "A", 1000, 1.0, t0),
              ev("SELL", "A", 1000, 2.0, t0 + 600)]
    g = scout.grade(events, "W")
    assert g.bags_held == 0 and g.oldest_bag_h == 0.0


def test_fresh_keep_is_not_a_bag_yet():
    """Kept quantity younger than BAG_MIN_AGE_H doesn't count."""
    t0 = time.time() - 1800                   # 30 minutes ago
    g = scout.grade([ev("BUY", "A", 1000, 1.0, t0)], "W")
    assert g.bags_held == 0


def test_dust_keep_is_not_a_bag():
    t0 = time.time() - 3 * 86400
    g = scout.grade([ev("BUY", "A", 1000, 0.01, t0)], "W")   # cost < 0.05 SOL
    assert g.bags_held == 0


def test_lowercase_side_rows_still_grade():
    """Cached rows have shown up with lowercase sides; a case mismatch
    silently zeroes every metric (the 2026-07-14 measurement bug)."""
    t0 = time.time() - 3 * 86400
    events = [ev("buy", "A", 1000, 1.0, t0),
              ev("sell", "A", 500, 0.8, t0 + 600)]
    g = scout.grade(events, "W")
    assert g.bags_held == 1
    assert g.net_sol != 0.0


# ------------------------------------------------------------- slow candidacy

def _row(net=5.0, closed=6, wins=4, hold_min=300.0, bags=0, via="position"):
    return {"net_sol": net, "closed_trades": closed, "wins": wins,
            "median_hold_min": hold_min, "bags_held": bags, "via": via}


def test_slow_candidate_by_patient_holds(cfg):
    assert scout.slow_candidate(_row(hold_min=300), cfg.scout)


def test_slow_candidate_by_bags(cfg):
    assert scout.slow_candidate(_row(hold_min=1.0, bags=3), cfg.scout)


def test_fast_scalper_is_not_slow(cfg):
    assert not scout.slow_candidate(_row(hold_min=1.0, bags=0), cfg.scout)


def test_slow_candidate_needs_profit_bar(cfg):
    assert not scout.slow_candidate(_row(net=0.1, hold_min=300), cfg.scout)


def test_adopt_slow_respects_fast_roster_and_cap(cfg, tmp_path):
    store = scout.Store(str(tmp_path))
    scfg = cfg.scout
    # wallet already on the fast roster never joins the slow roster
    store.wallets["Wfast"] = {"net_sol": 20.0}
    store.graded["Wfast"] = _row(net=20.0)
    # fill past the cap: only the best slow_max_wallets survive
    for i in range(scfg.slow_max_wallets + 3):
        store.graded[f"W{i}"] = _row(net=float(i + 1))
    adopted = scout.adopt_slow_passers(store, scfg)
    assert "Wfast" not in store.slow
    assert len(store.slow) == scfg.slow_max_wallets
    kept_nets = sorted(float(r["net_sol"]) for r in store.slow.values())
    assert kept_nets[0] >= 4.0                    # weakest were cap-dropped
    # second run: below-floor candidates skip (no adopt/evict churn)
    store.graded["Wlow"] = _row(net=0.6)
    assert scout.adopt_slow_passers(store, scfg) == 0


def test_promotion_to_fast_roster_leaves_slow(cfg, tmp_path):
    store = scout.Store(str(tmp_path))
    store.graded["W1"] = _row(net=5.0)
    scout.adopt_slow_passers(store, cfg.scout)
    assert "W1" in store.slow
    store.wallets["W1"] = {"net_sol": 5.0}
    store.save()
    assert "W1" not in store.slow


# ------------------------------------------------------------ slow-copy lane

import asyncio

from memehound.models import Token, WalletEvent
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def slow_tok(mint="SMINT", symbol="SLOW", **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=80.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - 3600) * 1000))
    fields.update(over)
    return Token(**fields)


def buy_ev(wallet="WSLOW", mint="SMINT", sol=2.0):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=1000.0, sol_amount=sol, sig="s",
                       ts=time.time())


def seed_slow_regime(t, n=8, good=True):
    now = time.time()
    for i in range(n):
        p = 2.0 if good else 0.5
        mark = t.shadow.mark_price(
            "slow-copy", f"SEED-{'good' if good else 'bad'}-{i}", "S", 1.0)
        t.shadow.force_outcome(mark, "p60", price=p,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=p,
                               observed_at=now + 14400)


def make_trader(cfg, enabled=True):
    async def rt(mint):
        return slow_tok(mint=mint)
    cfg.copy.as_dict()["slow_copy_paper"] = enabled
    t = Trader(cfg, cfg.data_dir, resolve_token=rt)
    t.slow_leaders = {"WSLOW"}
    return t


def test_slow_copy_disabled_still_marks(cfg):
    t = make_trader(cfg, enabled=False)
    run(t.on_slow_event(buy_ev(), 80.0))
    assert "SMINT" not in t.positions
    assert any(m["kind"] == "slow-copy" and m["mint"] == "SMINT"
               for m in t.shadow.marks)


def test_slow_copy_parked_without_evidence_marks(cfg):
    t = make_trader(cfg)
    run(t.on_slow_event(buy_ev(), 80.0))
    assert "SMINT" not in t.positions                # no regime evidence yet
    assert any(m["kind"] == "slow-copy" for m in t.shadow.marks)


def test_slow_copy_enters_with_regime_evidence(cfg):
    t = make_trader(cfg)
    seed_slow_regime(t)
    run(t.on_slow_event(buy_ev(), 80.0))
    pos = t.positions.get("SMINT")
    assert pos is not None
    assert pos.reason.startswith("slow-copy:")
    assert pos.leader == "WSLOW"
    assert abs(pos.sol_in - cfg.copy.slow_size_sol) < 1e-9


def test_slow_max_open_caps_the_lane(cfg):
    t = make_trader(cfg)
    seed_slow_regime(t)
    for i in range(int(cfg.copy.slow_max_open) + 1):
        run(t.on_slow_event(buy_ev(mint=f"M{i}"), 80.0))
    slow_open = [p for p in t.positions.values()
                 if p.reason.startswith("slow-copy")]
    assert len(slow_open) == int(cfg.copy.slow_max_open)


def test_slow_leader_sell_closes_the_copy(cfg):
    t = make_trader(cfg)
    seed_slow_regime(t)
    run(t.on_slow_event(buy_ev(), 80.0))
    assert "SMINT" in t.positions
    sell = WalletEvent(wallet="WSLOW", side="SELL", mint="SMINT",
                       token_amount=1000.0, sol_amount=2.0, sig="s2",
                       ts=time.time())
    run(t.on_slow_event(sell, 80.0))
    assert "SMINT" not in t.positions
    assert t.closed and t.closed[-1].exit_reason == "slow-leader-sold"


def test_slow_exits_ride_the_day_clock(cfg):
    """7h old: the fast 6h max-hold must NOT fire; 73h old: it must."""
    t = make_trader(cfg)
    seed_slow_regime(t)
    run(t.on_slow_event(buy_ev(), 80.0))
    pos = t.positions["SMINT"]
    pos.opened = time.time() - 7 * 3600
    run(t._exit_ladder("SMINT", pos, None, 1.0, 80.0, time.time()))
    assert "SMINT" in t.positions                     # still riding at 7h
    pos.opened = time.time() - 73 * 3600
    run(t._exit_ladder("SMINT", pos, None, 1.0, 80.0, time.time()))
    assert "SMINT" not in t.positions
    assert t.closed[-1].exit_reason == "max-hold"


def test_slow_copy_clock_disabled_never_exits_on_time(cfg):
    """Owner decision 2026-08-08: slow_max_hold_h=0 disables the day-scale
    clock too (same principle — a timer is not evidence). A slow-copy position
    aged past the old 72h stays open; it still leaves on leader-sell / rug /
    stop / the wide trail, none of which fire here."""
    cfg._d["exits"]["slow_max_hold_h"] = 0
    t = make_trader(cfg)
    seed_slow_regime(t)
    run(t.on_slow_event(buy_ev(), 80.0))
    pos = t.positions["SMINT"]
    pos.opened = time.time() - 100 * 3600            # well past the old 72h clock
    run(t._exit_ladder("SMINT", pos, slow_tok(), 1.05, 80.0, time.time()))
    assert "SMINT" in t.positions                    # no clock -> still riding


def test_slow_trail_is_wider(cfg):
    t = make_trader(cfg)
    seed_slow_regime(t)
    run(t.on_slow_event(buy_ev(), 80.0))
    pos = t.positions["SMINT"]
    pos.took_profit = True
    pos.peak_price = 2.0
    # -35% off peak: fast trail (30%) closes, slow trail (45%) must hold
    run(t._exit_ladder("SMINT", pos, None, 1.30, 80.0, time.time()))
    assert "SMINT" in t.positions
    # -50% off peak: even the slow trail lets go
    run(t._exit_ladder("SMINT", pos, None, 1.0, 80.0, time.time()))
    assert "SMINT" not in t.positions
    assert t.closed[-1].exit_reason == "trailing-stop"


def test_slow_position_survives_restart(cfg):
    t = make_trader(cfg)
    seed_slow_regime(t)
    run(t.on_slow_event(buy_ev(), 80.0))
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    pos = t2.positions.get("SMINT")
    assert pos is not None
    assert pos.reason.startswith("slow-copy:")
    assert pos.leader == "WSLOW"


# ------------------------------------------------------------- ear candidates

def test_ear_candidates_filters_known_and_junk(cfg, tmp_path):
    store = scout.Store(str(tmp_path))
    w_new = "E" + "1" * 40
    w_tracked = "E" + "2" * 40
    w_graded = "E" + "3" * 40
    store.wallets[w_tracked] = {"net_sol": 5.0}
    store.graded[w_graded] = {"at": time.time(), "passed": False}
    path = tmp_path / "ear-ungraded.txt"
    path.write_text("\n".join(["# comment", "junk", w_new, w_tracked,
                               w_graded]) + "\n")
    out = scout.ear_candidates(str(path), store, 24, cap=10)
    assert out == [w_new]
    # cap respected
    many = ["F" + str(i) * 40 for i in range(5)]
    path.write_text("\n".join(many) + "\n")
    assert len(scout.ear_candidates(str(path), store, 24, cap=3)) == 3
    # missing file degrades to empty
    assert scout.ear_candidates(str(tmp_path / "nope.txt"), store, 24, 5) == []


def test_tg_ear_passers_ride_the_import_adoption_path(cfg, tmp_path):
    store = scout.Store(str(tmp_path))
    store.graded["E" + "9" * 40] = {"passed": True, "via": "tg-ear",
                                    "closed_trades": 8, "wins": 6,
                                    "net_sol": 12.0, "median_hold_min": 3.0}
    adopted = scout.adopt_import_passers(store, cfg.scout)
    assert adopted == 1 and ("E" + "9" * 40) in store.wallets


# ------------------------------------- event-age gate parity (1C, 2026-09-09)
# The 2026-09-01 gate lived in on_wallet_event only; App routes slow-roster
# events to on_slow_event, so a day-old (or time-less) BUY marked stale by
# the tracker still booked a paper slow-copy. Same contract, same helper.

class _Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append((stage, action, fields))

    def find(self, stage, action, reason=None):
        return [r for r in self.rows if r[0] == stage and r[1] == action
                and (reason is None or r[2].get("reason") == reason)]


def _aged_buy(ts, stale=True):
    return WalletEvent(wallet="WSLOW", side="BUY", mint="SMINT",
                       token_amount=1000.0, sol_amount=2.0, sig="s",
                       ts=ts, stale=stale)


def test_slow_lane_stale_buy_never_opens(cfg):
    cfg.tracker._d["max_event_age_s"] = 180
    t = make_trader(cfg)
    t.audit = _Aud()
    seed_slow_regime(t)
    run(t.on_slow_event(_aged_buy(time.time() - 86400), 80.0))
    assert "SMINT" not in t.positions
    assert ("SMINT", "WSLOW") not in t._leader_buy_tokens
    rows = t.audit.find("copy", "skip", "stale-event")
    assert len(rows) == 1
    assert rows[0][2]["evidence"]["lane"] == "slow-copy"
    assert rows[0][2]["evidence"]["age_s"] > 86_000
    assert not [r for r in t.audit.find("strategy", "slow-copy")
                if r[2].get("decision") in ("enter", "blocked")]


def test_slow_lane_unknown_age_refused_even_if_unmarked(cfg):
    """ts=0 with the stale flag NOT set (a path that bypassed the tracker's
    mark) is still refused while the gate is armed: unknown never opens."""
    cfg.tracker._d["max_event_age_s"] = 180
    t = make_trader(cfg)
    t.audit = _Aud()
    seed_slow_regime(t)
    run(t.on_slow_event(_aged_buy(0.0, stale=False), 80.0))
    assert "SMINT" not in t.positions
    rows = t.audit.find("copy", "skip", "age-unknown")
    assert len(rows) == 1
    assert rows[0][2]["evidence"]["age"] == "unknown"
    assert rows[0][2]["evidence"]["age_s"] is None
    assert rows[0][2]["evidence"]["lane"] == "slow-copy"


def test_slow_lane_knob_zero_old_buy_still_opens(cfg):
    """Knob 0 = off = legacy byte for byte (no stale mark, no refusal)."""
    assert float(cfg.tracker.max_event_age_s) == 0
    t = make_trader(cfg)
    seed_slow_regime(t)
    run(t.on_slow_event(_aged_buy(time.time() - 86400, stale=False), 80.0))
    assert "SMINT" in t.positions


def test_slow_lane_stale_leader_sell_still_follows_out(cfg):
    """Deliberate asymmetry: the fast lane parks a stale leader SELL on the
    leader-keep clock (_leader_exited); the slow ladder has no such fallback,
    so refusing a late leader SELL would orphan a day-scale copy. The leader
    IS the thesis — their exit closes ours whenever the news arrives."""
    cfg.tracker._d["max_event_age_s"] = 180
    t = make_trader(cfg)
    seed_slow_regime(t)
    run(t.on_slow_event(buy_ev(), 80.0))
    assert "SMINT" in t.positions
    sell = WalletEvent(wallet="WSLOW", side="SELL", mint="SMINT",
                       token_amount=1000.0, sol_amount=2.0, sig="s2",
                       ts=time.time() - 600, stale=True)
    run(t.on_slow_event(sell, 80.0))
    assert "SMINT" not in t.positions
