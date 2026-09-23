"""Trader lifecycle: money math, breakers, state durability."""
import asyncio
import json
import os
import time
from dataclasses import replace

from memehound.models import Token, WalletEvent
from memehound.trader import Trader, TraderStateStatus


def make_tok(mint="MINT1", price=1.0, score=80.0):
    return Token(mint=mint, symbol="T", price_usd=price, liquidity_usd=50_000,
                 vol_m5=10_000, score=score, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def make_pos_dict(mint="MINT1", realized=0.0, closed=True):
    return {"mint": mint, "symbol": "T", "entry_price": 1.0,
            "qty": 1.0, "sol_in": 0.1, "usd_in": 8.0,
            "opened": time.time() - 60, "reason": "test",
            "closed": time.time() if closed else 0.0,
            "realized_usd": realized}


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_open_close_roundtrip_math(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    pos = t.positions["MINT1"]
    assert abs(pos.usd_in - 8.0) < 1e-9
    assert pos.entry_liq == 50_000 and pos.entry_score == 80.0
    # close at +100%: fill haircut applies both sides
    run(t.close("MINT1", 2.0, "test-exit", 80.0))
    assert not t.positions
    closed = t.closed[-1]
    assert closed.realized_usd > 6.0            # ~ doubled minus haircuts
    assert t.recently_closed.get("MINT1")


def test_partial_then_full_close_accounting(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    qty0 = t.positions["MINT1"].qty
    run(t.close("MINT1", 2.0, "half", 80.0, fraction=0.5))
    assert "MINT1" in t.positions
    assert abs(t.positions["MINT1"].qty - qty0 / 2) < 1e-9
    banked = t.positions["MINT1"].realized_usd
    assert banked > 0
    summary = t.pnl_summary({})
    assert summary["realized_usd"] >= round(banked, 2) - 0.01
    assert summary["day_realized_usd"] >= round(banked, 2) - 0.01
    assert summary["overall_spent_sol"] == 0.1
    assert summary["overall_spent_usd"] == 8.0
    run(t.close("MINT1", 2.0, "rest", 80.0))
    assert not t.positions
    assert abs(t.closed[-1].realized_usd - 2 * banked) < 0.5


def test_partial_open_summary_splits_banked_unrealized_open_and_total(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    run(t.close("MINT1", 2.0, "half", 80.0, fraction=0.5))
    pos = t.positions["MINT1"]

    summary = t.pnl_summary({"MINT1": 1.5})

    banked = round(pos.realized_usd, 2)
    unrealized = round(pos.unrealized_usd(1.5), 2)
    assert summary["open_banked_usd"] == banked
    assert summary["unrealized_usd"] == unrealized
    assert summary["open_total_usd"] == round(banked + unrealized, 2)
    assert summary["total_pnl_usd"] == round(summary["realized_usd"] + unrealized, 2)


def test_trade_logs_show_mint_and_partial_sell_remaining_semantics(cfg):
    lines = []
    t = Trader(cfg, cfg.data_dir, log=lines.append)

    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    run(t.close("MINT1", 2.0, "half", 80.0, fraction=0.5))

    assert any("PAPER BUY T@MINT1" in line for line in lines)
    assert any("PAPER SELL T@MINT1 50% of remaining" in line
               for line in lines)


def test_close_unknown_price_books_at_entry_not_peak(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    t.positions["MINT1"].peak_price = 99.0
    run(t.close("MINT1", None, "leader-sold", 80.0))
    assert t.closed[-1].exit_price < 1.1        # entry-ish, never 99


def test_close_unknown_price_books_last_market_print(cfg):
    # warden-rug closes with price=None: an actually -80% position must book
    # -80%, not breakeven at entry (that flatters exactly the worst exits)
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    pos = t.positions["MINT1"]
    pos.path.append((time.time(), 0.2))         # last market print: -80%
    run(t.close("MINT1", None, "warden-rug", 80.0))
    closed = t.closed[-1]
    assert abs(closed.exit_price - 0.2 * (1 - t.cfg.copy.sim_haircut_pct / 100)) < 1e-9
    assert closed.realized_usd < -0.7 * closed.entry_price  # ~ -80% booked


def test_breaker_status_is_pure_and_units_are_sol(cfg):
    class Executor:
        pass

    t = Trader(cfg, cfg.data_dir, executor=Executor())
    t.day_realized_usd = -1.0                   # -$1 at SOL=$80 is NOT -1 SOL
    assert t.breaker_status(80.0) is None
    t.consec_losses = 99
    assert t.breaker_status(80.0) == "consecutive losses"
    assert t.cooldown_until == 0.0              # pure read: nothing armed
    why = t.breaker(80.0)
    assert "cooldown" in why and t.cooldown_until > time.time()


def test_paper_loss_breakers_are_advisory_for_entries(cfg):
    async def resolve(_mint):
        return make_tok("LOSSOK")

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    t.day_realized_usd = -100.0
    t.consec_losses = cfg.breakers.max_consecutive_losses
    ev = WalletEvent(wallet="SMART", side="BUY", mint="LOSSOK",
                     token_amount=160.0, sol_amount=2.0, sig="sig",
                     ts=time.time())

    assert t.live_breaker_status(80.0) == "daily loss limit hit"
    assert t.breaker_status(80.0) is None
    assert t.breaker(80.0) is None

    run(t.on_wallet_event(ev, 80.0, copy_allowed=True))

    assert "LOSSOK" in t.positions
    assert t.cooldown_until == 0.0


def test_paper_budget_is_separate_from_live_budget(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.day_spent_sol = cfg.copy.daily_sol_budget

    assert cfg.copy.paper_daily_sol_budget > cfg.copy.daily_sol_budget
    assert t._size_sol(make_tok(), False, 80.0) > 0


def test_live_budget_still_caps_at_daily_sol_budget(cfg):
    class Executor:
        pass

    t = Trader(cfg, cfg.data_dir, executor=Executor())
    t.day_spent_sol = cfg.copy.daily_sol_budget

    assert t._size_sol(make_tok(), False, 80.0) == 0.0


def test_partial_state_quarantines_whole_snapshot_without_retaining_rows(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    t.save()
    # corrupt one row; add an old-format row missing new fields
    path = os.path.join(cfg.data_dir, "trader_state.json")
    st = json.load(open(path))
    st["positions"]["JUNK"] = {"mint": "JUNK", "what": 1}
    st["positions"]["OLD"] = {"mint": "OLD", "symbol": "O", "entry_price": 1.0,
                              "qty": 1.0, "sol_in": 0.1, "usd_in": 8.0,
                              "opened": time.time(), "reason": "r"}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(st, fh)
    corrupt_snapshot = open(path, "rb").read()

    t2 = Trader(cfg, cfg.data_dir)

    assert t2.state_load.status is TraderStateStatus.PARTIAL
    assert t2.state_load.dropped_rows == 1
    assert not t2.positions
    assert not t2.closed
    assert t2.persist is False
    assert open(t2.state_load.quarantine_path, "rb").read() == corrupt_snapshot


def test_overall_spent_migrates_from_ledger_when_state_lacks_totals(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump({"positions": {}, "closed": []}, f)
    ledger_path = os.path.join(cfg.data_dir, "ledger.jsonl")
    with open(ledger_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "open", "sol": 0.25,
                            "price": 2.0, "qty": 10.0}) + "\n")

    summary = Trader(cfg, cfg.data_dir).pnl_summary({})

    assert summary["overall_spent_sol"] == 0.25
    assert summary["overall_spent_usd"] == 20.0


def test_day_realized_rebuilds_from_ledger_when_state_day_is_stale(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    stale_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump({"positions": {}, "closed": [], "day": stale_day,
                   "day_realized_usd": -999.0}, f)
    ledger_path = os.path.join(cfg.data_dir, "ledger.jsonl")
    yesterday = time.time() - 86400
    with open(ledger_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"t": yesterday, "kind": "close",
                            "pnl_usd": -10.0}) + "\n")
        f.write(json.dumps({"t": time.time(), "kind": "close",
                            "pnl_usd": 5.05}) + "\n")

    summary = Trader(cfg, cfg.data_dir).pnl_summary({})

    assert summary["day_realized_usd"] == 5.05


def test_total_realized_uses_ledger_when_closed_state_is_truncated(cfg):
    os.makedirs(cfg.data_dir, exist_ok=True)
    state_path = os.path.join(cfg.data_dir, "trader_state.json")
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump({"positions": {},
                   "closed": [make_pos_dict("RETAINED", realized=-1.0)],
                   "overall_spent_sol": 0.0,
                   "overall_spent_usd": 0.0}, f)
    ledger_path = os.path.join(cfg.data_dir, "ledger.jsonl")
    with open(ledger_path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.time() - 60, "kind": "close",
                            "pnl_usd": -5.0}) + "\n")
        f.write(json.dumps({"t": time.time(), "kind": "close",
                            "pnl_usd": 2.0}) + "\n")

    summary = Trader(cfg, cfg.data_dir).pnl_summary({})

    assert summary["realized_usd"] == -3.0


def test_dead_token_reaper_books_real_loss(cfg, monkeypatch):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    t.last_price_at["MINT1"] = time.time() - 3600

    # Jupiter is UP and ANSWERS no-route for the token at every size — a
    # genuine dead coin (deterministic; the suite never hits the network).
    async def quote(in_mint, out_mint, amount, slippage_bps=250, *,
                    outcome=None):
        if in_mint == "MINT1":
            if outcome is not None:
                outcome["kind"] = "no_route"
            return None
        if outcome is not None:
            outcome["kind"] = "ok"
        return {"outAmount": "160000000"}       # control pair still routes

    monkeypatch.setattr("memehound.trader.S.jup_quote", quote)
    run(t.refresh({}, {}, 80.0))                # no price anywhere
    assert not t.positions
    assert t.closed[-1].exit_reason == "dead-token"
    assert t.closed[-1].realized_usd < -7.5     # full usd_in written off


def test_tick_path_runs_full_exit_ladder(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    run(t.tick("MINT1", 0.5, None, 80.0))      # -50% tick -> stop-loss, fast
    assert not t.positions
    assert t.closed[-1].exit_reason == "stop-loss"
    # break-even arming works through ticks too
    run(t.open(make_tok("MINT2"), 0.1, "test", "", 80.0))
    run(t.tick("MINT2", 1.8, None, 80.0))      # +80% arms break-even
    assert t.positions["MINT2"].be_armed
    run(t.tick("MINT2", 1.01, None, 80.0))     # collapse back to +1%
    assert "MINT2" not in t.positions
    assert t.closed[-1].exit_reason == "break-even-stop"


def test_soft_rug_signal_marks_open_position_without_force_exit(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    tok = make_tok(price=1.2)
    tok.gmgn_rug_ratio = 0.5

    run(t.refresh({"MINT1": 1.2}, {"MINT1": tok}, 80.0))

    assert "MINT1" in t.positions
    assert "gmgn-rug-ratio" in t.positions["MINT1"].risk_flags
    assert not t.closed


def test_high_rugcheck_score_marks_open_position_without_force_exit(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    tok = make_tok(price=1.2)
    tok.rug_score = 75

    run(t.refresh({"MINT1": 1.2}, {"MINT1": tok}, 80.0))

    assert "MINT1" in t.positions
    assert "rugcheck-high-risk" in t.positions["MINT1"].risk_flags
    assert not t.closed


def test_hard_honeypot_signal_exits_open_position_without_rewriting_pnl(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    tok = make_tok(price=1.2)
    tok.gmgn_is_honeypot = True

    run(t.refresh({"MINT1": 1.2}, {"MINT1": tok}, 80.0))

    assert "MINT1" not in t.positions
    closed = t.closed[-1]
    assert closed.exit_reason == "rug-risk"
    assert "gmgn-honeypot" in closed.risk_flags
    assert closed.realized_usd > 0


def test_bad_roundtrip_signal_exits_open_position(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    tok = make_tok(price=1.2)
    tok.roundtrip_pct = cfg.honeypot.min_roundtrip_pct - 1

    run(t.refresh({"MINT1": 1.2}, {"MINT1": tok}, 80.0))

    assert "MINT1" not in t.positions
    closed = t.closed[-1]
    assert closed.exit_reason == "rug-risk"
    assert "bad-roundtrip" in closed.risk_flags


def test_refresh_ignores_unvalidated_phantom_feed_exit(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(price=0.000257201), 0.1, "test", "", 80.0))
    tok = make_tok(price=1.5)
    tok.seen_at = time.time()

    run(t.refresh({}, {"MINT1": tok}, 80.0))

    assert "MINT1" in t.positions
    assert not t.positions["MINT1"].took_profit
    assert not t.closed


def test_partial_exit_stage_flag_survives_immediate_reload(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    qty0 = t.positions["MINT1"].qty
    run(t.tick("MINT1", 2.2, make_tok(), 80.0))  # +100% -> take-profit half
    assert t.positions["MINT1"].took_profit

    reloaded = Trader(cfg, cfg.data_dir)
    pos = reloaded.positions["MINT1"]
    assert pos.took_profit
    assert abs(pos.qty - qty0 / 2) < 1e-9


def test_fresh_green_regime_gate_and_reentry_cooldown(cfg):
    t = Trader(cfg, cfg.data_dir)
    tok = make_tok("FRESH", score=80.0)
    tok.pair_created_ms = int((time.time() - 300) * 1000)   # 5 min old
    # bad regime: 8 scored signals, 1 winner
    now = time.time()
    for i in range(8):
        mark = t.shadow.mark_price("fresh-green", f"m{i}", "s", 1.0)
        t.shadow.force_outcome(mark, "p60",
                               price=1.5 if i == 0 else 0.5,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=1.0,
                               observed_at=now + 14400)
    run(t.maybe_fresh_green(tok, 80.0))
    assert "FRESH" not in t.positions           # parked by regime gate
    # good regime -> trades (path-aware: the 4h leg must clear entry too)
    for i in range(8):
        mark = t.shadow.mark_price("fresh-green", f"good{i}", "s", 1.0)
        t.shadow.force_outcome(mark, "p60", price=1.5,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=1.5,
                               observed_at=now + 14400)
    run(t.maybe_fresh_green(tok, 80.0))
    assert "FRESH" in t.positions
    # re-entry cooldown after a close
    run(t.close("FRESH", 0.5, "stop-loss", 80.0))
    run(t.maybe_fresh_green(tok, 80.0))
    assert "FRESH" not in t.positions


def test_fresh_green_requires_minimum_regime_samples(cfg):
    t = Trader(cfg, cfg.data_dir)
    tok = make_tok("WARMUP", score=80.0)
    tok.pair_created_ms = int((time.time() - 300) * 1000)
    now = time.time()
    for i in range(cfg.copy.min_regime_samples - 1):
        mark = t.shadow.mark_price("fresh-green", f"warm{i}", "s", 1.0)
        t.shadow.force_outcome(mark, "p60", price=2.0,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=2.0,
                               observed_at=now + 14400)
    run(t.maybe_fresh_green(tok, 80.0))
    assert "WARMUP" not in t.positions

    mark = t.shadow.mark_price("fresh-green", "warm-last", "s", 1.0)
    t.shadow.force_outcome(mark, "p60", price=2.0,
                           observed_at=now + 3600)
    t.shadow.force_outcome(mark, "p240", price=2.0,
                           observed_at=now + 14400)
    run(t.maybe_fresh_green(tok, 80.0))
    assert "WARMUP" in t.positions


def test_sensor_wallet_buy_is_watch_only_for_entries(cfg):
    async def resolve(_mint):
        return make_tok("SENSOR")

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    ev = WalletEvent(wallet="SENSORW", side="BUY", mint="SENSOR",
                     token_amount=1000.0, sol_amount=12.5, sig="sig",
                     ts=time.time())
    run(t.on_wallet_event(ev, 80.0, copy_allowed=False))
    assert not t.positions
    assert "SENSOR" not in t.recent_buys

    # cold attack A3.2 (round 4): one chain signature is booked once, so
    # the roster-lane delivery is a NEW swap here (the app never hands
    # the same signature to the trader twice; this test reused one)
    ev2 = replace(ev, sig="sig-2")
    run(t.on_wallet_event(ev2, 80.0, copy_allowed=True))
    assert "SENSOR" in t.positions


def test_shadow_evicts_scored_before_pending(cfg):
    import memehound.trader as T
    sh = T.Shadow()
    old_max = T.SHADOW_MAX
    T.SHADOW_MAX = 3
    try:
        for i in range(3):
            sh.mark("green", make_tok(mint=f"M{i}", price=1.0))
        from memehound.shadow_outcomes import PRICED, set_outcome
        for key in ("p15", "p60", "p240"):
            set_outcome(sh.marks[1], key, PRICED, price=2.0,
                        source="test", observed_at=time.time())
        sh.mark("green", make_tok(mint="M3", price=1.0))
        mints = [m["mint"] for m in sh.marks]
        assert "M1" not in mints                  # scored one evicted…
        assert {"M0", "M2", "M3"} <= set(mints)   # …pending evidence kept
    finally:
        T.SHADOW_MAX = old_max


def test_shadow_scores_dead_tokens_as_zero(cfg):
    import time as _t
    import memehound.trader as T
    sh = T.Shadow()
    sh.mark("launch", make_tok(mint="DEAD", price=0.001))
    observed_at = _t.time()
    sh.marks[0]["t0"] = observed_at - 3600
    sh.fill({}, dead_mints={"DEAD"}, source="jupiter-route",
            observed_at=observed_at)
    m = sh.marks[0]
    assert m["p15"] is None                        # late values are unknown
    assert m["p60"] == 0.0                         # verified death = a miss
    assert m["p240"] is None                      # 4h checkpoint not due yet


def test_stale_scanner_price_cannot_freeze_the_reaper(cfg, monkeypatch):
    import time as _t
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    tok = make_tok()                       # stale: seen_at = 0 (never fresh)
    tok.seen_at = _t.time() - 3600
    t.last_price_at["MINT1"] = _t.time() - cfg.exits.dead_after_min * 60 - 5

    # Jupiter is UP and ANSWERS "no route for this token" — genuinely dead
    async def quote(in_mint, out_mint, amount, slippage_bps=250, *,
                    outcome=None):
        if in_mint == "MINT1":
            if outcome is not None:
                outcome["kind"] = "no_route"
            return None                     # no exit route
        if outcome is not None:
            outcome["kind"] = "ok"
        return {"outAmount": "160000000"}   # control pair still routes

    monkeypatch.setattr("memehound.trader.S.jup_quote", quote)
    run(t.refresh({}, {"MINT1": tok}, 80.0))
    assert not t.positions                 # reaper fired despite stale price
    assert t.closed[-1].exit_reason == "dead-token"


def test_reaper_waits_out_a_feed_outage_instead_of_booking_minus_100(cfg,
                                                                     monkeypatch):
    import time as _t
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    t.last_price_at["MINT1"] = _t.time() - cfg.exits.dead_after_min * 60 - 5

    # the whole network is down: token quote AND control quote both fail
    async def quote(*_a, **_k):
        return None

    monkeypatch.setattr("memehound.trader.S.jup_quote", quote)
    run(t.refresh({}, {}, 80.0))
    assert "MINT1" in t.positions          # deferred, not written off


def test_reaper_spares_a_token_jupiter_still_routes(cfg, monkeypatch):
    import time as _t
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    t.last_price_at["MINT1"] = _t.time() - cfg.exits.dead_after_min * 60 - 5

    # feed is dark but Jupiter quotes a healthy exit — token is alive
    async def quote(in_mint, out_mint, amount, slippage_bps=250, *,
                    outcome=None):
        if outcome is not None:
            outcome["kind"] = "ok"
        return {"outAmount": "100000000"}   # 0.1 SOL for the stack

    monkeypatch.setattr("memehound.trader.S.jup_quote", quote)
    run(t.refresh({}, {}, 80.0))
    assert "MINT1" in t.positions          # alive: kept, not reaped
    assert t.last_price_at["MINT1"] > _t.time() - 5   # timer reset


def test_concurrent_opens_cannot_double_book(cfg):
    t = Trader(cfg, cfg.data_dir)

    async def race():
        await asyncio.gather(t.open(make_tok(), 0.1, "a", "L1", 80.0),
                             t.open(make_tok(), 0.1, "b", "L2", 80.0))
    run(race())
    assert len(t.positions) == 1
    assert abs(t.day_spent_sol - 0.1) < 1e-9   # spent once, not twice


def test_passive_trader_never_touches_disk(cfg):
    import os
    t = Trader(cfg, cfg.data_dir)
    t.persist = False
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    t.save()
    t.journal("open", mint="M")
    assert not os.path.exists(os.path.join(cfg.data_dir, "trader_state.json"))
    assert not os.path.exists(os.path.join(cfg.data_dir, "ledger.jsonl"))


def test_graded_prune_keeps_traderdb_reference_alive(cfg, tmp_path):
    import time as _t
    from memehound import scout
    from memehound.models import WalletGrade
    from memehound.traderdb import TraderDB
    store = scout.Store(str(tmp_path))
    db = TraderDB(store.graded)
    for i in range(2001):
        store.graded[f"w{i}"] = {"at": _t.time() + i, "closed_trades": 0}
    store.save()                                       # triggers the prune
    g = WalletGrade(wallet="FRESH", closed_trades=6, wins=5, net_sol=3.0,
                    median_hold_min=30.0)
    store.record(g, passed=True)
    assert db.tier("FRESH") == "proven"    # live reference survived the prune


def test_refresh_survives_concurrent_close_mid_sweep(cfg):
    # warden/tick/manual can pop a position while refresh awaits inside an
    # earlier position's ladder; the sweep must skip it, not KeyError out
    t = Trader(cfg, cfg.data_dir)
    for m in ("AAA", "BBB", "CCC"):
        run(t.open(make_tok(m), 0.1, "test", "", 80.0))
    seen = []
    real_ladder = t._exit_ladder

    async def ladder(mint, pos, tok, price, sol_price, now):
        seen.append(mint)
        if mint == "AAA":                       # concurrent close of BBB
            t.positions.pop("BBB")
        return await real_ladder(mint, pos, tok, price, sol_price, now)

    t._exit_ladder = ladder
    prices = {"AAA": 1.0, "BBB": 1.0, "CCC": 1.0}
    run(t.refresh(prices, {}, 80.0))
    assert seen == ["AAA", "CCC"]               # BBB skipped, CCC still swept


def test_ledger_row_survives_cancellation_on_fee_await(cfg):
    # scan_loop's wait_for can cancel a close on the priority-fee await —
    # the position is already booked, so the ledger row must still land
    class StallFees:
        async def recommended(self):
            raise asyncio.CancelledError

    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    t.fees = StallFees()                        # cancellation lands on close

    async def cancelled_close():
        try:
            await t.close("MINT1", 2.0, "test-exit", 80.0)
        except asyncio.CancelledError:
            pass

    run(cancelled_close())
    rows = [json.loads(l) for l in
            open(os.path.join(cfg.data_dir, "ledger.jsonl"))]
    closes = [r for r in rows if r.get("kind") == "close"]
    assert closes and closes[-1]["mint"] == "MINT1"
    assert closes[-1]["prio_fee"] is None
    assert not t.positions                      # booking + journal consistent


def test_reentry_cooldown_survives_restart(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    run(t.close("MINT1", 0.5, "stop-loss", 80.0))
    assert t.recently_closed.get("MINT1")
    t.save()
    t2 = Trader(cfg, cfg.data_dir)                # deploy/crash restart
    assert t2.recently_closed.get("MINT1"), \
        "restart cleared the 1h re-buy lock"


def test_hourly_ration_spreads_paper_budget(cfg, monkeypatch):
    import time as _t

    # default ration "none": full budget available at any hour
    t = Trader(cfg, cfg.data_dir)
    assert t._day_budget_allowance() == cfg.copy.paper_daily_sol_budget

    cfg._d["copy"]["paper_budget_ration"] = "hourly"
    t = Trader(cfg, cfg.data_dir)
    early = _t.struct_time((2026, 7, 21, 0, 30, 0, 1, 202, -1))
    monkeypatch.setattr("memehound.trader.time.localtime", lambda: early)
    # 00:30 local + 1h headstart -> 1.5/24 of the budget
    want = cfg.copy.paper_daily_sol_budget * 1.5 / 24
    assert abs(t._day_budget_allowance() - want) < 1e-6

    late = _t.struct_time((2026, 7, 21, 23, 30, 0, 1, 202, -1))
    monkeypatch.setattr("memehound.trader.time.localtime", lambda: late)
    assert t._day_budget_allowance() == cfg.copy.paper_daily_sol_budget

    # live mode ignores the ration: flat live cap
    class Executor:
        pass

    tl = Trader(cfg, cfg.data_dir, executor=Executor())
    monkeypatch.setattr("memehound.trader.time.localtime", lambda: early)
    assert tl._day_budget_allowance() == cfg.copy.daily_sol_budget


def test_budget_refusal_writes_rate_limited_audit_row(cfg):
    cfg._d["copy"]["paper_daily_sol_budget"] = 0.5
    t = Trader(cfg, cfg.data_dir)
    rows = []

    class Aud:
        def write(self, stage, action, **kw):
            rows.append((stage, action, kw))

    t.audit = Aud()
    t.day_spent_sol = 0.5              # budget gone

    assert run(t.open(make_tok(mint="B1"), 0.1, "copy", "", 80.0)) is False
    refusals = [r for r in rows if r[1] == "budget-refused"]
    assert len(refusals) == 1
    assert refusals[0][2]["reason"] == "copy"

    # same mint within the hour: no second row
    run(t.open(make_tok(mint="B1"), 0.1, "copy", "", 80.0))
    assert len([r for r in rows if r[1] == "budget-refused"]) == 1

    # a dust-sized request is a size problem, not a budget refusal
    t.day_spent_sol = 0.0
    run(t.open(make_tok(mint="B2"), 0.005, "copy", "", 80.0))
    assert len([r for r in rows if r[1] == "budget-refused"]) == 1


def test_ledger_totals_cached_until_file_changes(cfg):
    import json as _json

    t = Trader(cfg, cfg.data_dir)
    os.makedirs(cfg.data_dir, exist_ok=True)
    path = os.path.join(cfg.data_dir, "ledger.jsonl")
    with open(path, "w", encoding="utf-8") as f:
        f.write(_json.dumps({"kind": "close", "t": time.time(),
                             "pnl_usd": 5.0}) + "\n")
    assert t._ledger_realized_totals() == (5.0, 5.0)

    # same file, same mtime/size -> served from cache (no reparse)
    parses = []
    orig = t._iter_rows_of

    def spy(p):
        parses.append(p)
        return orig(p)

    t._iter_rows_of = spy
    assert t._ledger_realized_totals() == (5.0, 5.0)
    assert parses == []                      # cache hit, zero file reads

    # a new close lands -> file grows -> reparse picks it up
    with open(path, "a", encoding="utf-8") as f:
        f.write(_json.dumps({"kind": "close", "t": time.time() - 3 * 86400,
                             "pnl_usd": 2.5}) + "\n")
    total, today = t._ledger_realized_totals()
    assert total == 7.5 and today == 5.0     # old row not counted as today
    assert parses                            # reparsed after the change


def test_recent_rows_come_from_live_ledger_after_rotation(cfg):
    """_ledger_paths must be chronological (rotations first, live LAST):
    the tail-slice readers (recent_trade_rows / recent_close_rows) were
    returning the ROTATED file's stale tail whenever a rotation existed."""
    t = Trader(cfg, cfg.data_dir)
    os.makedirs(cfg.data_dir, exist_ok=True)
    live = os.path.join(cfg.data_dir, "ledger.jsonl")
    old = time.time() - 3 * 86400
    with open(live + ".202607211219", "w", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "close", "t": old, "mint": "OLD",
                            "pnl_usd": 1.0}) + "\n")
    with open(live + ".20260722000000", "w", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "close", "t": old + 3600, "mint": "MID",
                            "pnl_usd": 1.0}) + "\n")
    with open(live, "w", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "close", "t": time.time(), "mint": "NEW",
                            "pnl_usd": 2.0}) + "\n")
    paths = t._ledger_paths()
    assert paths[-1] == live                      # live file last
    assert paths[0].endswith(".202607211219")     # oldest rotation first
    # tail-slices now read the LIVE file's rows
    assert t.recent_close_rows(limit=1)[0]["mint"] == "NEW"
    assert t.recent_trade_rows(limit=1)[0]["mint"] == "NEW"
    # sum-based reader still counts every generation
    total, _today = t._ledger_realized_totals()
    assert total == 4.0


def test_unknown_roundtrip_keeps_open_position(cfg):
    # audit-2026-09-21 Category 2 item 1: a probe that could not decide
    # (sell quote 429 / 5xx / transport -> None) is unknown, never a rug
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    tok = make_tok(price=1.2)
    tok.roundtrip_pct = None

    run(t.refresh({"MINT1": 1.2}, {"MINT1": tok}, 80.0))

    assert "MINT1" in t.positions
    assert "bad-roundtrip" not in t.positions["MINT1"].risk_flags
    assert not t.closed
