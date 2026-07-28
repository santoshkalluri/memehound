"""Pile-in override: accumulated team evidence punches through ops gates,
never through safety. (The Jimothy fix.)"""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader

MINT = "PILEMINT111111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def good_tok(mint=MINT, price=1.0):
    return Token(mint=mint, symbol="PILE", price_usd=price,
                 liquidity_usd=50_000, vol_m5=10_000, score=80.0, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append((stage, action, kw))


def arm(cfg, **over):
    cfg._d["copy"]["conviction_override"] = True
    for k, v in over.items():
        cfg._d["copy"][k] = v


def trader_for(cfg, tok):
    async def resolve(_mint):
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    t.audit = Aud()
    return t


def buy(wallet, ts=None, sol=2.0, tokens=160.0):
    return WalletEvent(wallet=wallet, side="BUY", mint=MINT,
                       token_amount=tokens, sol_amount=sol,
                       sig=f"sig-{wallet}", ts=ts or time.time())


def test_pile_in_breaks_reentry_cooldown(cfg):
    arm(cfg)
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.recently_closed[MINT] = time.time()          # cooldown armed
    now = time.time()

    async def flow():
        for i, w in enumerate(("W1", "W2", "W3")):
            await t.on_wallet_event(buy(w, ts=now - 540 + i * 180), 80.0,
                                    copy_allowed=True)
            assert MINT not in t.positions         # cooldown still holds
        await t.on_wallet_event(buy("W4"), 80.0, copy_allowed=True)

    run(flow())
    assert MINT in t.positions                     # 4th buy punched through
    assert t.conviction_count == 1
    overrides = [r for r in t.audit.rows
                 if r[2].get("reason") == "conviction-override"]
    assert len(overrides) == 1
    assert "reentry-cooldown" in overrides[0][2]["evidence"]["bypassed"]


def test_pile_in_books_conviction_lane_without_convergence(cfg):
    """Buys older than the convergence window still count for the pile-in
    window — the entry books in its own 'conviction' lane."""
    arm(cfg)
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.recently_closed[MINT] = time.time()
    old = time.time() - 40 * 60          # outside 30m convergence window,
                                         # inside 60m pile-in window

    async def flow():
        for i, w in enumerate(("W1", "W2", "W3")):
            await t.on_wallet_event(buy(w, ts=old + i * 120), 80.0,
                                    copy_allowed=True)
        assert MINT not in t.positions
        await t.on_wallet_event(buy("W4"), 80.0, copy_allowed=True)

    run(flow())
    assert MINT in t.positions
    assert t.positions[MINT].reason.startswith("conviction:")


def test_sensors_alone_never_pile_in(cfg):
    arm(cfg)
    cfg._d["copy"]["sensor_quorum"] = True
    tok = good_tok()
    t = trader_for(cfg, tok)

    async def flow():
        for w in ("S1", "S2", "S3", "S4", "S5"):
            await t.on_wallet_event(buy(w), 80.0, copy_allowed=False)

    run(flow())
    assert MINT not in t.positions                 # no roster = no lead


def test_pile_in_never_overrides_safety(cfg):
    arm(cfg)
    bad = good_tok()
    bad.safety = 10.0
    bad.verdict = "🔴"
    t = trader_for(cfg, bad)
    t.recently_closed[MINT] = time.time()
    now = time.time()

    async def flow():
        for i, w in enumerate(("W1", "W2", "W3", "W4")):
            await t.on_wallet_event(buy(w, ts=now - 540 + i * 180), 80.0,
                                    copy_allowed=True)

    run(flow())
    assert MINT not in t.positions
    assert any(r[2].get("reason") == "safety" for r in t.audit.rows)
    assert t.conviction_count == 0


def test_pile_in_daily_cap_and_per_mint_guard(cfg):
    arm(cfg)
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.recently_closed[MINT] = time.time()
    t.conviction_count = cfg.copy.conviction_max_per_day    # cap spent

    async def flow():
        for w in ("W1", "W2", "W3", "W4"):
            await t.on_wallet_event(buy(w), 80.0, copy_allowed=True)

    run(flow())
    assert MINT not in t.positions                 # cap holds

    t.conviction_count = 0
    t.conviction_last[MINT] = time.time()          # fired <24h ago
    run(flow())
    assert MINT not in t.positions


def test_pile_in_requires_independent_clusters(cfg):
    arm(cfg)
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.recently_closed[MINT] = time.time()

    class OneCluster:
        def add_buy(self, *_a, **_k):
            return None

        def independent_count(self, _buys):
            return 1                               # all one entity

    t.clusters = OneCluster()

    async def flow():
        for w in ("W1", "W2", "W3", "W4"):
            await t.on_wallet_event(buy(w), 80.0, copy_allowed=True)

    run(flow())
    assert MINT not in t.positions


def test_pile_in_counters_survive_restart(cfg):
    arm(cfg)
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.conviction_count = 3
    t.conviction_last[MINT] = time.time()
    t.save()

    t2 = Trader(cfg, cfg.data_dir)
    assert t2.conviction_count == 3                # restart must not refill
    assert MINT in t2.conviction_last


def test_sensor_waiver_trips_pile_in_without_roster(cfg):
    """B1 2026-07-24: 8+ independent sensors waive the roster leg (the gate
    never fired in 3 days; looong had 21 sensors and no roster co-timing)."""
    arm(cfg, conviction_sensor_waiver=8, conviction_min_wallets=4)
    cfg._d["copy"]["sensor_quorum"] = True
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.recently_closed[MINT] = time.time()          # ops gate to punch through
    now = time.time()

    async def flow():
        for i in range(7):
            await t.on_wallet_event(buy(f"S{i}", ts=now - 420 + i * 60),
                                    80.0, copy_allowed=False)
        assert MINT not in t.positions             # 7 sensors: not enough
        await t.on_wallet_event(buy("S7"), 80.0, copy_allowed=False)

    run(flow())
    assert MINT in t.positions                     # 8th sensor tripped it
    assert t.positions[MINT].reason.startswith("conviction:")


def test_pile_in_burst_veto_refuses_bundles(cfg):
    """EPIK study 2026-07-27: piles whose buys land pairwise within seconds
    are one bundle hitting one coin — every such fire halved or died."""
    arm(cfg)
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.recently_closed[MINT] = time.time()          # ops gate to punch through
    now = time.time()

    async def flow():
        for i, w in enumerate(("W1", "W2", "W3", "W4")):
            await t.on_wallet_event(buy(w, ts=now - 4.5 + i * 1.5), 80.0,
                                    copy_allowed=True)

    run(flow())
    assert MINT not in t.positions                 # same-seconds pile = bundle
    assert t.conviction_count == 0


def test_pile_in_freshness_refuses_stale_quorum(cfg):
    """Fire only near quorum formation: a pile whose 4th wallet arrived long
    ago (e.g. rediscovered when a daily cap resets) measured median 0.26x."""
    arm(cfg)
    tok = good_tok()
    t = trader_for(cfg, tok)
    t.recently_closed[MINT] = time.time()
    now = time.time()
    old = now - 40 * 60                            # quorum formed 40 min ago

    async def flow():
        for i, w in enumerate(("W1", "W2", "W3", "W4")):
            await t.on_wallet_event(buy(w, ts=old + i * 120), 80.0,
                                    copy_allowed=True)
        assert MINT not in t.positions
        # a 5th buy NOW must not resurrect the stale pile
        await t.on_wallet_event(buy("W5"), 80.0, copy_allowed=True)

    run(flow())
    assert MINT not in t.positions
    assert t.conviction_count == 0
