"""Transfer test: copying is judged on OUR money — a leader whose copies
bleed us gets cut, whatever his own record says. Plus: watch-tier wallets
never lead a copy (the AGpLGB hole)."""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader

MINT = "XFERMINT111111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def good_tok(mint=MINT):
    return Token(mint=mint, symbol="XFER", price_usd=1.0,
                 liquidity_usd=50_000, vol_m5=10_000, score=80.0, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def buy(wallet, mint=MINT):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=160.0, sol_amount=2.0,
                       sig=f"s-{wallet}", ts=time.time())


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append((stage, action, kw))


def trader_for(cfg, tok):
    async def resolve(_mint):
        return tok

    cfg._d["copy"]["transfer_test_max_loss_usd"] = 10.0
    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    t.audit = Aud()
    return t


def seed_losses(t, wallet, n, each=-1.5, age_s=3600):
    now = time.time()
    t.leader_stats[wallet] = [[now - age_s - i, each] for i in range(n)]


def test_transfer_test_blocks_bleeding_leader(cfg):
    tok = good_tok()
    t = trader_for(cfg, tok)
    seed_losses(t, "BLEEDER", 12)          # -$18 over 12 closes in window

    run(t.on_wallet_event(buy("BLEEDER"), 80.0, copy_allowed=True))
    assert MINT not in t.positions
    assert any(r[2].get("reason") == "transfer-test" for r in t.audit.rows)


def test_transfer_test_needs_enough_closes_and_real_loss(cfg):
    tok = good_tok()
    t = trader_for(cfg, tok)
    seed_losses(t, "FEWCLOSES", 5)         # only 5 closes: not judged yet
    run(t.on_wallet_event(buy("FEWCLOSES"), 80.0, copy_allowed=True))
    assert MINT in t.positions

    t2 = trader_for(cfg, good_tok(mint="M2" + MINT[2:]))
    seed_losses(t2, "SMALLLOSS", 12, each=-0.5)   # -$6 < $10 bar
    run(t2.on_wallet_event(buy("SMALLLOSS", mint="M2" + MINT[2:]), 80.0,
                           copy_allowed=True))
    assert "M2" + MINT[2:] in t2.positions


def test_transfer_test_ignores_stale_losses(cfg):
    tok = good_tok()
    t = trader_for(cfg, tok)
    seed_losses(t, "OLDNEWS", 12, age_s=8 * 86400)   # outside the 7d window
    run(t.on_wallet_event(buy("OLDNEWS"), 80.0, copy_allowed=True))
    assert MINT in t.positions


def test_leader_history_keeps_a_week_not_eight_rows(cfg):
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.leader_stats["L"] = [[time.time() - i, -1.0] for i in range(59)]
    run(t.open(tok, 0.1, "copy:L", "L", 80.0))
    run(t.close(MINT, 1.0, "test-exit", 80.0))
    assert len(t.leader_stats["L"]) == 60      # old cap of 8 hid the bleed


def test_watch_tier_wallets_never_lead_a_copy(cfg):
    """App routes sensor/watch roles while slow wallets keep their own lane."""
    from memehound.app import App

    sent = []
    slow = []

    class T:
        async def on_wallet_event(self, ev, solp, copy_allowed=True,
                                  observed_role=None):
            sent.append((copy_allowed, observed_role))

        async def on_slow_event(self, ev, solp):
            slow.append(ev.wallet)

    class Tracker:
        wallets = {}

    class Scanner:
        tokens = {}

    app = App.__new__(App)
    app.cfg = cfg
    app.loglines = __import__("collections").deque(maxlen=5)
    app.headless = True
    app.trader = T()
    app.tracker = Tracker()
    app.scanner = Scanner()
    app.sensor_wallets = {"SENSORY"}
    app.slow_wallets = {"SLOWLY"}
    app.watch_wallets = {"WATCHY", "SENSORY"}
    app._sync_pool_subs = lambda: None

    class MF:
        def note_buy(self, *_a, **_k):
            pass

    app.moonerflag = MF()

    run(app.on_event(buy("WATCHY")))
    run(app.on_event(buy("SENSORY")))
    run(app.on_event(buy("ROSTERGUY")))
    run(app.on_event(buy("SLOWLY")))
    assert sent == [(False, "watcher"), (False, "sensor"), (True, "roster")]
    assert slow == ["SLOWLY"]


def test_solo_copies_ride_at_reduced_stake(cfg):
    cfg._d["copy"]["solo_copy_size_mult"] = 0.5
    full = trader_for(cfg, good_tok())
    cfg2 = cfg
    run(full.on_wallet_event(buy("SOLOGUY"), 80.0, copy_allowed=True))
    assert MINT in full.positions
    half_sol = full.positions[MINT].sol_in

    cfg._d["copy"]["solo_copy_size_mult"] = 1.0
    m2 = "M2" + MINT[2:]
    t2 = trader_for(cfg, good_tok(mint=m2))
    run(t2.on_wallet_event(buy("SOLOGUY", mint=m2), 80.0, copy_allowed=True))
    full_sol = t2.positions[m2].sol_in
    assert abs(half_sol - full_sol * 0.5) < 1e-6


# ---- 4c (owner 2026-09-25): one safety check for every lane. The transfer
# test and the mute used to run only `if not convergence:` — convergence is
# 3,814 of 5,360 copied positions and 93% of the losses, at 3x stake, and
# only the hand-written banned_leaders list covered it. Now every lane that
# puts a leader's name on an entry asks the same question first. ----

CLEAN1 = "CLEANONE1111111111111111111111111111111111111"
CLEAN2 = "CLEANTWO2222222222222222222222222222222222222"
SENSOR = "SENSORY33333333333333333333333333333333333333"


def buy_at(wallet, ts, sol=2.0, mint=MINT):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=160.0, sol_amount=sol,
                       sig=f"s-{wallet}-{ts}", ts=ts)


def _rows(t, reason, stage="copy"):
    return [kw for (s, _a, kw) in t.audit.rows
            if s == stage and kw.get("reason") == reason]


def _pair_with(t, second_wallet, first=CLEAN1):
    """CLEAN1 buys (its solo copy books — dropped, so only the leader gate
    can refuse what follows), then `second_wallet` completes the pair."""
    now = time.time()
    run(t.on_wallet_event(buy_at(first, now - 60), 80.0, copy_allowed=True))
    t.positions.pop(MINT, None)
    run(t.on_wallet_event(buy_at(second_wallet, now), 80.0,
                          copy_allowed=True))


def test_transfer_test_refuses_a_convergence_entry_led_by_a_failed_leader(cfg):
    t = trader_for(cfg, good_tok())
    seed_losses(t, "BLEEDER", 12)          # -$18 over 12 closes in window
    _pair_with(t, "BLEEDER")
    assert MINT not in t.positions
    rows = _rows(t, "transfer-test")
    assert rows and rows[-1]["decision"] == "shadow-only"
    assert rows[-1]["wallet"] == "BLEEDER"
    assert rows[-1]["evidence"]["convergence"] is True
    # same shadow evidence as the solo refusal: the comeback case keeps scoring
    assert any(m["kind"] == "copy-muted" for m in t.shadow.marks)


def test_convergence_with_two_clean_leaders_still_opens(cfg):
    t = trader_for(cfg, good_tok())
    _pair_with(t, CLEAN2)
    pos = t.positions.get(MINT)
    assert pos is not None and pos.reason == "convergence"
    assert pos.leader == CLEAN2
    assert not _rows(t, "transfer-test") and not _rows(t, "leader-muted")


def test_muted_leader_convergence_is_refused_when_the_mute_means_skip(cfg):
    cfg._d["copy"]["muted_size_mult"] = 0.0
    t = trader_for(cfg, good_tok())
    now = time.time()
    t.leader_stats["LOSER"] = [[now - 60, -1.0]] * 3     # 3 straight reds
    _pair_with(t, "LOSER")
    assert MINT not in t.positions
    rows = _rows(t, "leader-muted")
    assert rows and rows[-1]["decision"] == "shadow-only"
    assert rows[-1]["evidence"]["convergence"] is True
    assert any(m["kind"] == "copy-muted" for m in t.shadow.marks)


def test_muted_leader_convergence_rides_at_the_muted_size(cfg):
    clean = trader_for(cfg, good_tok())
    _pair_with(clean, "LOSER")
    full = clean.positions[MINT].sol_in                # clean pair, 3x stake

    t = trader_for(cfg, good_tok())
    now = time.time()
    t.leader_stats["LOSER"] = [[now - 60, -1.0]] * 3
    _pair_with(t, "LOSER")
    pos = t.positions.get(MINT)
    assert pos is not None and pos.reason == "convergence"
    assert abs(pos.sol_in - round(full * cfg.copy.muted_size_mult, 4)) < 1e-6
    rows = _rows(t, "leader-muted")
    assert rows and rows[-1]["decision"] == "reduce"
    assert rows[-1]["evidence"]["convergence"] is True


def test_sensor_completed_pair_books_the_clean_leader_over_a_failed_one(cfg):
    """A sensor completes a pair over roster {failed, clean}: the booking
    name skips the transfer-test failure like it skips a ban, even when
    the failed wallet is the freshest/biggest roster rec."""
    cfg._d["copy"]["sensor_quorum"] = True
    t = trader_for(cfg, good_tok())
    seed_losses(t, "BLEEDER", 12)
    now = time.time()
    paused = t.breaker
    t.breaker = lambda _sp: "test-pause"     # votes register, nothing books
    run(t.on_wallet_event(buy_at(CLEAN1, now - 120, sol=0.5), 80.0,
                          copy_allowed=True))
    run(t.on_wallet_event(buy_at("BLEEDER", now - 60, sol=5.0), 80.0,
                          copy_allowed=True))
    t.breaker = paused
    run(t.on_wallet_event(buy_at(SENSOR, now), 80.0, copy_allowed=False))
    pos = t.positions.get(MINT)
    assert pos is not None and pos.reason == "convergence"
    assert pos.leader == CLEAN1


def test_second_look_refuses_a_failed_leader(cfg):
    cfg._d["copy"]["second_look"] = True
    tok = good_tok()
    tok.whale_net_sol = 5.0                  # whale support: look is live
    t = trader_for(cfg, tok)
    seed_losses(t, "BLEEDER", 12)
    t.second_look[MINT] = {"leader_px": 0.8, "t": time.time() - 40 * 60,
                           "wallet": "BLEEDER"}
    run(t.run_second_look(80.0))
    assert MINT not in t.positions
    rows = _rows(t, "transfer-test", stage="strategy")
    assert rows and rows[-1]["decision"] == "shadow-only"
    assert any(m["kind"] == "copy-muted" for m in t.shadow.marks)
    # a clean leader's second look still books
    t2 = trader_for(cfg, tok)
    t2.second_look[MINT] = {"leader_px": 0.8, "t": time.time() - 40 * 60,
                            "wallet": CLEAN1}
    run(t2.run_second_look(80.0))
    assert MINT in t2.positions


def _slow_trader(cfg, leaders):
    cfg._d["copy"]["slow_copy_paper"] = True
    cfg._d["copy"]["transfer_test_max_loss_usd"] = 10.0

    async def rt(mint):
        tok = good_tok(mint)
        tok.pair_created_ms = int((time.time() - 3600) * 1000)
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=rt)
    t.audit = Aud()
    t.slow_leaders = set(leaders)
    now = time.time()          # regime evidence: the lane WOULD enter
    for i in range(8):
        mark = t.shadow.mark_price("slow-copy", f"SEED-{i}", "S", 1.0)
        t.shadow.force_outcome(mark, "p60", price=2.0,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=2.0,
                               observed_at=now + 14400)
    return t


def slow_ev(wallet, mint=MINT):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=1000.0, sol_amount=2.0, sig="s",
                       ts=time.time())


def test_slow_copy_refuses_a_failed_leader(cfg):
    t = _slow_trader(cfg, {"BLEEDER", CLEAN1})
    seed_losses(t, "BLEEDER", 12)
    run(t.on_slow_event(slow_ev("BLEEDER"), 80.0))
    assert MINT not in t.positions
    rows = _rows(t, "transfer-test", stage="strategy")
    assert rows and rows[-1]["decision"] == "shadow-only"
    # the clean slow leader still books on the same trader
    m2 = "S2" + MINT[2:]
    run(t.on_slow_event(slow_ev(CLEAN1, mint=m2), 80.0))
    assert m2 in t.positions
