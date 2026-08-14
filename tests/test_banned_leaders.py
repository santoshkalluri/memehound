"""copy.banned_leaders (owner-approved 2026-08-14): the measured bleeder
wallets (FVVazf −$106..−$139, BbH4yD −$116..−$131, 7BNaxx −$53..−$70 as
leaders; leader-quality 08-12 + license backtest 08-13) lose lead/booking/
trigger rights. The knob is flag-gated ([] = legacy) and checked ABOVE the
convergence fork — the timed mute and the transfer test run only
`if not convergence`, the hole BbH4 rode for 23 convergence entries after
its transfer-test fire. Banned wallets stay tracked/watched and still COUNT
in quorums; only entries in their name are refused."""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader

BANNED = "BANNEDW4LLET1111111111111111111111111111111"
CLEAN = "CLEANW4LLET22222222222222222222222222222222"
SENSOR = "SENSORW4LLET3333333333333333333333333333333"
MINT = "BANMINT1111111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def make_tok(mint=MINT):
    return Token(mint=mint, symbol="BANNY", price_usd=1.0,
                 liquidity_usd=50_000, vol_m5=10_000, score=80.0, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


def buy(wallet, ts=None, sol=1.0, mint=MINT):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=0.0, sol_amount=sol, sig="s",
                       ts=ts or time.time())


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


def make_trader(cfg, banned=(BANNED,), sensor_quorum=False, mint=MINT):
    cfg.as_dict()["copy"]["banned_leaders"] = list(banned)
    if sensor_quorum:
        cfg.as_dict()["copy"]["sensor_quorum"] = True
    tok = make_tok(mint)

    async def resolve(_mint):
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    t.audit = Aud()
    return t


def skips(t, reason):
    return [r for r in t.audit.rows
            if r["stage"] == "copy" and r["action"] == "skip"
            and r.get("reason") == reason]


def test_banned_wallet_cannot_solo_copy(cfg):
    t = make_trader(cfg)
    run(t.on_wallet_event(buy(BANNED), 80.0, copy_allowed=True))
    assert MINT not in t.positions
    rows = skips(t, "banned-leader")
    assert len(rows) == 1 and rows[0]["decision"] == "shadow-only"
    assert rows[0]["wallet"] == BANNED


def test_empty_list_is_legacy_and_clean_wallet_unaffected(cfg):
    # feature dark ([]) books the solo copy exactly as before
    t = make_trader(cfg, banned=())
    run(t.on_wallet_event(buy(CLEAN), 80.0, copy_allowed=True))
    assert MINT in t.positions
    # armed list bans only the listed wallet, not the clean one
    m2 = "M2" + MINT[2:]
    t2 = make_trader(cfg, banned=(BANNED,), mint=m2)
    run(t2.on_wallet_event(buy(CLEAN, mint=m2), 80.0, copy_allowed=True))
    assert m2 in t2.positions
    assert not skips(t2, "banned-leader")


def test_banned_wallet_cannot_book_a_convergence_entry(cfg):
    """The known hole: mute/transfer-test never see convergence. The banned
    wallet completing the pair must not book the convergence entry."""
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy(CLEAN, now - 60), 80.0, copy_allowed=True))
    # CLEAN's solo copy booked; drop it so the banned trigger meets an
    # empty book and only the ban can refuse the convergence
    t.positions.pop(MINT, None)
    run(t.on_wallet_event(buy(BANNED, now), 80.0, copy_allowed=True))
    assert MINT not in t.positions
    rows = skips(t, "banned-leader")
    assert rows and rows[-1]["evidence"]["convergence"] is True
    assert rows[-1]["wallet"] == BANNED


def test_banned_wallet_still_counts_in_the_quorum(cfg):
    """The vote stays: banned buys first (books nothing), the clean
    wallet's next buy converges WITH the banned wallet as second opinion —
    the entry books as convergence, under the clean wallet's name."""
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy(BANNED, now - 60), 80.0, copy_allowed=True))
    assert MINT not in t.positions                    # no entry in its name
    assert BANNED in t.recent_buys.get(MINT, {})      # but the vote stands
    run(t.on_wallet_event(buy(CLEAN, now), 80.0, copy_allowed=True))
    pos = t.positions.get(MINT)
    assert pos is not None
    assert pos.reason == "convergence"                # pair, not solo copy
    assert pos.leader == CLEAN


def test_sensor_triggered_convergence_books_the_clean_roster_leader(cfg):
    """Sensor completes a pair over roster {banned, clean}: the booking
    name skips the banned wallet even when it is the freshest/biggest
    roster rec (legacy max() would have picked it)."""
    t = make_trader(cfg, sensor_quorum=True)
    now = time.time()
    paused = t.breaker
    t.breaker = lambda _sp: "test-pause"     # votes register, nothing books
    run(t.on_wallet_event(buy(CLEAN, now - 120, sol=0.5), 80.0,
                          copy_allowed=True))
    run(t.on_wallet_event(buy(BANNED, now - 60, sol=5.0), 80.0,
                          copy_allowed=True))
    t.breaker = paused
    run(t.on_wallet_event(buy(SENSOR, now), 80.0, copy_allowed=False))
    pos = t.positions.get(MINT)
    assert pos is not None and pos.reason == "convergence"
    assert pos.leader == CLEAN               # never the banned name


def test_sensor_triggered_convergence_with_only_banned_roster_books_nothing(
        cfg):
    t = make_trader(cfg, sensor_quorum=True)
    now = time.time()
    run(t.on_wallet_event(buy(BANNED, now - 60), 80.0, copy_allowed=True))
    run(t.on_wallet_event(buy(SENSOR, now), 80.0, copy_allowed=False))
    assert MINT not in t.positions
    rows = skips(t, "banned-leader")
    assert rows and rows[-1]["evidence"]["booking"] == BANNED
    assert rows[-1]["evidence"]["trigger"] == SENSOR


# ---- slow lane: its roster refreshes at runtime, so a banned wallet could
# be promoted there later — the lane must refuse its bookings too ----

def slow_ev(wallet, side="BUY", mint=MINT):
    return WalletEvent(wallet=wallet, side=side, mint=mint,
                       token_amount=1000.0, sol_amount=2.0, sig="s",
                       ts=time.time())


def make_slow_trader(cfg, banned=(BANNED,)):
    cfg.as_dict()["copy"]["banned_leaders"] = list(banned)
    cfg.as_dict()["copy"]["slow_copy_paper"] = True

    async def rt(mint):
        tok = make_tok(mint)
        tok.pair_created_ms = int((time.time() - 3600) * 1000)
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=rt)
    t.audit = Aud()
    t.slow_leaders = {BANNED, CLEAN}
    now = time.time()          # regime evidence: the lane WOULD enter
    if hasattr(t.shadow, "force_outcome"):        # durable shadow store
        for i in range(8):
            mark = t.shadow.mark_price("slow-copy", f"SEED-{i}", "S", 1.0)
            t.shadow.force_outcome(mark, "p60", price=2.0,
                                   observed_at=now + 3600)
            t.shadow.force_outcome(mark, "p240", price=2.0,
                                   observed_at=now + 14400)
    else:                                         # legacy in-RAM marks
        for i in range(8):
            t.shadow.marks.append({"mint": f"SEED{i}", "symbol": "S",
                                   "kind": "slow-copy", "t0": now - 20000 - i,
                                   "p0": 1.0, "p15": 1.0, "p60": 2.0,
                                   "p240": 2.0, "f": {}})
    return t


def test_banned_wallet_cannot_book_a_slow_copy(cfg):
    t = make_slow_trader(cfg)
    run(t.on_slow_event(slow_ev(BANNED), 80.0))
    assert MINT not in t.positions
    rows = [r for r in t.audit.rows if r["stage"] == "strategy"
            and r.get("reason") == "banned-leader"]
    assert rows and rows[0]["decision"] == "shadow-only"
    # the clean slow leader still books on the same trader
    m2 = "S2" + MINT[2:]
    run(t.on_slow_event(slow_ev(CLEAN, mint=m2), 80.0))
    assert m2 in t.positions


def test_banned_slow_leader_sell_still_follows_out(cfg):
    """Existing positions keep their management (bags doctrine): a ban that
    lands mid-hold must not orphan the copy — the leader's SELL still
    follows out."""
    t = make_slow_trader(cfg, banned=())
    run(t.on_slow_event(slow_ev(BANNED), 80.0))
    assert MINT in t.positions
    cfg.as_dict()["copy"]["banned_leaders"] = [BANNED]   # ban lands mid-hold
    run(t.on_slow_event(slow_ev(BANNED, side="SELL"), 80.0))
    assert MINT not in t.positions          # followed out, not orphaned
