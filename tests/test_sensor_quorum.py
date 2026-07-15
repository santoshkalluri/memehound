"""Sensor-assisted convergence quorum, third-buyer diary, lane-aware caps.

A sensor (watch-only) wallet may COMPLETE a convergence pair with a roster
leader — never trigger a solo copy. Two sensors alone record but don't enter.
A third proven buyer on a held mint is recorded (survives restart). And the
per-trade ceiling is lane-aware so the concentration boost isn't clipped.
"""
import asyncio
import time

from memehound.models import Token, WalletEvent
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_tok(mint="CONV", chg_m5=0.0):
    return Token(mint=mint, symbol="T", price_usd=1.0, liquidity_usd=50_000,
                 vol_m5=10_000, score=80.0, safety=80, momentum=70,
                 verdict="🟢", roundtrip_pct=98.0, decimals=6, chg_m5=chg_m5,
                 mint_renounced=True, freeze_renounced=True)


def buy(wallet, ts=None, mint="CONV"):
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=0.0, sol_amount=1.0, sig="s", ts=ts)


def make_trader(cfg, chg_m5=0.0):
    async def resolve(_mint):
        return make_tok(chg_m5=chg_m5)
    return Trader(cfg, cfg.data_dir, resolve_token=resolve)


# ---- change 2: sensor-assisted quorum ----

def test_sensor_completes_pair_with_a_roster_leader(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    # high m5 so the lone roster leader's SOLO copy is chase-skipped (but the
    # buy is still recorded); the sensor then completes a convergence pair,
    # and convergence bypasses the chase guard -> it opens.
    t = make_trader(cfg, chg_m5=100.0)
    now = time.time()
    run(t.on_wallet_event(buy("ROSTER", now - 60), 80.0, copy_allowed=True))
    assert not t.positions                       # solo chase-skipped
    run(t.on_wallet_event(buy("SENSOR", now), 80.0, copy_allowed=False))

    assert "CONV" in t.positions
    pos = t.positions["CONV"]
    assert pos.reason == "convergence"
    assert pos.sensor_assisted is True
    assert pos.leader == "ROSTER"                # copied under the proven wallet


def test_two_sensors_record_but_never_enter(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("S1", now - 60), 80.0, copy_allowed=False))
    run(t.on_wallet_event(buy("S2", now), 80.0, copy_allowed=False))

    assert not t.positions                       # a sensor is never the thesis
    assert "convergence-sensor-only" in {m["kind"] for m in t.shadow.marks}


def test_sensor_solo_never_copies_and_leaves_no_mark(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    t = make_trader(cfg)
    run(t.on_wallet_event(buy("S1"), 80.0, copy_allowed=False))
    assert not t.positions
    assert "convergence-sensor-only" not in {m["kind"] for m in t.shadow.marks}


def test_flag_off_keeps_sensor_watch_only(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = False
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("ROSTER", now - 60), 80.0, copy_allowed=True))
    run(t.on_wallet_event(buy("SENSOR", now), 80.0, copy_allowed=False))
    # sensor never registered in a window -> no assisted entry
    assert not any(getattr(p, "sensor_assisted", False)
                   for p in t.positions.values())
    assert "CONV" not in t.sensor_buys


# ---- change 3: third-buyer diary ----

def test_third_buyer_stamped_once_and_survives_restart(cfg):
    t = make_trader(cfg)                          # low m5: solo copy opens
    now = time.time()
    run(t.on_wallet_event(buy("A", now), 80.0, copy_allowed=True))
    assert "CONV" in t.positions                  # held, led by A

    run(t.on_wallet_event(buy("C", now + 1), 80.0, copy_allowed=True))
    run(t.on_wallet_event(buy("C", now + 2), 80.0, copy_allowed=True))  # dupe
    assert t.positions["CONV"].extra_buyers == ["C"]   # stamped exactly once

    t.save()
    t2 = Trader(cfg, cfg.data_dir, resolve_token=t.resolve_token)
    assert t2.positions["CONV"].extra_buyers == ["C"]  # persisted


def test_leader_is_not_counted_as_a_third_buyer(cfg):
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("A", now), 80.0, copy_allowed=True))
    run(t.on_wallet_event(buy("A", now + 1), 80.0, copy_allowed=True))
    assert t.positions["CONV"].extra_buyers == []
