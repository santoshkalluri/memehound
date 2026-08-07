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
