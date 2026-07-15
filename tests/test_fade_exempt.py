"""2026-07-15 fade exemption for golden entries.

A correct convergence entry on SOLdiers faded out at -2% eight minutes in,
then the coin tripled (brain the day before, same shape). Proven multi-wallet
evidence overrides the twitchy launch-coin distribution cutter; convergence
positions exit only via banking/breakeven/trail/blow-off/stop/safety.
"""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def tok_(mint="M", symbol="S", age_min=30.0, **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=80.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - age_min * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def _fade(t, tok):
    tok.buys_m5, tok.sells_m5 = 2, 20                    # fade trigger shape
    pos = t.positions[tok.mint]
    pos.opened = time.time() - 10 * 60
    run(t._exit_ladder(tok.mint, pos, tok, pos.entry_price * 0.99, 80.0,
                       time.time()))


def test_convergence_never_fades_when_exempt(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.exits._d["fade_exempt_convergence"] = True
    run(t.open(tok_(mint="GOLD"), 0.1, "convergence", "", 80.0))
    _fade(t, tok_(mint="GOLD"))
    assert "GOLD" in t.positions                          # exempt: no fade


def test_whale_lane_still_fades(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.exits._d["fade_exempt_convergence"] = True
    run(t.open(tok_(mint="WHALE"), 0.1, "whale-fomo", "", 80.0))
    _fade(t, tok_(mint="WHALE"))
    assert "WHALE" not in t.positions                     # legacy fade intact


def test_flag_off_restores_legacy_fade(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.cfg.exits._d["fade_exempt_convergence"] = False
    run(t.open(tok_(mint="GOLD"), 0.1, "convergence", "", 80.0))
    _fade(t, tok_(mint="GOLD"))
    assert "GOLD" not in t.positions                      # flag off: fades
