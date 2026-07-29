"""Post-rug re-buy ban (exits.rug_reentry_ban_h): a rug-class exit bans
re-buying the mint for N hours across EVERY lane — including the pile-in
override, which bypasses the ordinary 1h re-entry cooldown.

The GE case (2026-07-28): liquidity-rug exit at 00:39, convergence re-bought
the same mint 6 minutes later, re-entry closed -$18.96. Ledger backtest
(07-01..07-29): 7 re-entries within 2h of a rug-class close, net -$8.27.
"""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader

MINT = "RUGMINT1111111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def make_tok(mint=MINT, price=1.0):
    return Token(mint=mint, symbol="GE", price_usd=price,
                 liquidity_usd=50_000, vol_m5=10_000, score=80.0, safety=80,
                 momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                 mint_renounced=True, freeze_renounced=True)


class Aud:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append((stage, action, kw))


def buy(wallet, ts=None, sol=2.0, tokens=160.0):
    return WalletEvent(wallet=wallet, side="BUY", mint=MINT,
                       token_amount=tokens, sol_amount=sol,
                       sig=f"sig-{wallet}", ts=ts or time.time())


def trader_for(cfg, ban_h=2.0):
    cfg._d["exits"]["rug_reentry_ban_h"] = ban_h
    tok = make_tok()

    async def resolve(_mint):
        return tok

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    t.audit = Aud()
    return t


def rug_close(t, why="liquidity-rug", ago_s=360.0):
    """Open + rug-close a position, backdating the close by ago_s."""
    run(t.open(make_tok(), 0.1, "convergence", "", 80.0))
    assert MINT in t.positions
    run(t.close(MINT, 0.5, why, 80.0))
    assert MINT not in t.positions
    assert MINT in t.rug_banned
    t.rug_banned[MINT][0] -= ago_s
    if MINT in t.recently_closed:
        t.recently_closed[MINT] -= ago_s


def ban_rows(t):
    return [r for r in t.audit.rows if r[2].get("reason") == "rug-ban"]


def test_rug_close_bans_every_lane_with_audit(cfg):
    t = trader_for(cfg)
    rug_close(t, "liquidity-rug", ago_s=360.0)         # 6 min ago
    for lane in ("copy:34dVL1", "convergence", "re-look:stack", "accum",
                 "fresh-green", "second-look", "whale-fomo"):
        assert run(t.open(make_tok(), 0.1, lane, "", 80.0)) is False
        assert MINT not in t.positions
    rows = ban_rows(t)
    assert len(rows) == 7
    ev = rows[0][2]["evidence"]
    assert ev["exit_reason"] == "liquidity-rug"
    assert 113 < ev["remaining_min"] <= 114             # 120 - 6 min
    assert ev["entry_reason"] == "copy:34dVL1"


def test_all_rug_class_reasons_arm_the_ban(cfg):
    from memehound.trader import RUG_EXIT_REASONS
    for why in RUG_EXIT_REASONS:
        t = trader_for(cfg)
        t.rug_banned.clear()          # shared tmp data dir: drop the ban
        t.recently_closed.clear()     # persisted by the previous iteration
        t.closed.clear()
        rug_close(t, why, ago_s=0.0)
        assert run(t.open(make_tok(), 0.1, "copy:X", "", 80.0)) is False
        assert t.rug_banned[MINT][1] == why


def test_conviction_override_cannot_bypass_the_ban(cfg):
    """The GE regression: rug exit, then the team piles in 6 minutes
    later. The override bypasses the 1h cooldown — the rug ban must sit
    ABOVE that bypass and refuse the entry."""
    cfg._d["copy"]["conviction_override"] = True
    t = trader_for(cfg)
    rug_close(t, "liquidity-rug", ago_s=360.0)
    now = time.time()

    async def flow():
        for i, w in enumerate(("W1", "W2", "W3")):
            await t.on_wallet_event(buy(w, ts=now - 540 + i * 180), 80.0,
                                    copy_allowed=True)
        await t.on_wallet_event(buy("W4"), 80.0, copy_allowed=True)

    run(flow())
    assert MINT not in t.positions                      # ban held
    assert t.conviction_count == 0                      # no override booked
    rows = ban_rows(t)
    assert rows and rows[-1][2]["evidence"]["exit_reason"] == "liquidity-rug"


def test_non_rug_close_keeps_legacy_behavior(cfg):
    """A stop-loss close arms only the 1h cooldown; the pile-in override
    still punches through it, exactly as before the ban existed."""
    cfg._d["copy"]["conviction_override"] = True
    t = trader_for(cfg)
    run(t.open(make_tok(), 0.1, "convergence", "", 80.0))
    run(t.close(MINT, 0.5, "stop-loss", 80.0))
    assert MINT not in t.rug_banned
    assert MINT in t.recently_closed
    now = time.time()

    async def flow():
        for i, w in enumerate(("W1", "W2", "W3")):
            await t.on_wallet_event(buy(w, ts=now - 540 + i * 180), 80.0,
                                    copy_allowed=True)
            assert MINT not in t.positions              # 1h cooldown holds
        await t.on_wallet_event(buy("W4"), 80.0, copy_allowed=True)

    run(flow())
    assert MINT in t.positions                          # pile-in still works
    assert t.conviction_count == 1
    assert not ban_rows(t)


def test_ban_expires_after_window(cfg):
    t = trader_for(cfg, ban_h=2.0)
    rug_close(t, "warden-rug", ago_s=2.0 * 3600 + 60)   # 2h01m ago
    assert run(t.open(make_tok(), 0.1, "copy:X", "", 80.0)) is True
    assert MINT in t.positions
    assert not ban_rows(t)


def test_ban_survives_restart(cfg):
    t = trader_for(cfg)
    rug_close(t, "dev-sold", ago_s=360.0)
    t.save()
    t2 = trader_for(cfg)                                # fresh process
    assert t2.rug_banned.get(MINT)
    assert run(t2.open(make_tok(), 0.1, "copy:X", "", 80.0)) is False
    assert MINT not in t2.positions
    rows = ban_rows(t2)
    assert rows and rows[0][2]["evidence"]["exit_reason"] == "dev-sold"


def test_expired_ban_pruned_on_save_and_load(cfg):
    t = trader_for(cfg)
    rug_close(t, "rug-risk", ago_s=3 * 3600)            # past the 2h window
    t.save()
    t2 = trader_for(cfg)
    assert MINT not in t2.rug_banned


def test_knob_zero_is_legacy(cfg):
    t = trader_for(cfg, ban_h=0)                        # default = off
    rug_close(t, "liquidity-rug", ago_s=0.0)
    t.recently_closed.pop(MINT, None)                   # isolate the ban
    assert run(t.open(make_tok(), 0.1, "copy:X", "", 80.0)) is True
    assert MINT in t.positions
    assert not ban_rows(t)
