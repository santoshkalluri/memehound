"""Fresh-green old-alive waiver (2026-07-27): the radar got its old-alive
waiver on 07-21 (revival class kept as candidates), but the fresh-green
entry gate kept its hard 30min age wall — so revived coins greened endlessly
and no lane could buy (ORANGECOIN: 1,121 age refusals in one day; 16 such
coins with liq>=25k + vol5>=2k went median 1.55x in 4h, none below 1.0x).

Under test: with copy.fresh_green_old_alive on, the age refusal stands down
when liq/vol clear the SAME radar.old_alive_* bars — every other fresh-green
condition still applies; entries and marks are stamped old_alive so briefs
can split revivals from young fresh-greens."""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def old_green(liq=30_000.0, vol5=3_000.0, age_min=200.0, **over):
    fields = dict(mint="REVIVAL1", symbol="Revival", price_usd=4.3e-05,
                  liquidity_usd=liq, vol_m5=vol5, score=87.0,
                  safety=93, momentum=84, verdict="🟢", roundtrip_pct=97.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  dex="pumpswap", pair_address="POOLPAIR", seen_at=time.time(),
                  pair_created_ms=int((time.time() - age_min * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def seed_regime(t, kind="fresh-green", n=8):
    now = time.time()
    for i in range(n):
        mark = t.shadow.mark_price(kind, f"SEED{i}", "S", 1.0)
        t.shadow.force_outcome(mark, "p60", price=2.0,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=2.0,
                               observed_at=now + 14400)


def arm(cfg, flag=True):
    cfg.copy._d["fresh_green_old_alive"] = flag
    cfg.radar._d["old_alive_min_liq_usd"] = 25_000   # deploy values
    cfg.radar._d["old_alive_min_vol5_usd"] = 2_000


class Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


def lane(a):
    return [r for r in a.rows if r["action"] == "fresh-green"]


def test_old_alive_coin_passes_age_gate_and_enters(cfg):
    arm(cfg)
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    run(t.maybe_fresh_green(old_green(), 80.0))
    assert "REVIVAL1" in t.positions
    row = lane(a)[-1]
    assert row["decision"] == "enter"
    assert row["evidence"]["old_alive"] is True     # briefs split on this
    assert t.positions["REVIVAL1"].evidence["old_alive"] is True


def test_old_coin_below_liquidity_bar_still_age_refused(cfg):
    arm(cfg)
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    run(t.maybe_fresh_green(old_green(liq=20_000.0), 80.0))
    assert "REVIVAL1" not in t.positions
    assert lane(a)[-1]["reason"] == "age"


def test_old_coin_below_volume_bar_still_age_refused(cfg):
    arm(cfg)
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    run(t.maybe_fresh_green(old_green(vol5=1_500.0), 80.0))
    assert "REVIVAL1" not in t.positions
    assert lane(a)[-1]["reason"] == "age"


def test_flag_off_keeps_legacy_age_refusal(cfg):
    arm(cfg, flag=False)                           # code default is off too
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    run(t.maybe_fresh_green(old_green(), 80.0))
    assert "REVIVAL1" not in t.positions
    assert lane(a)[-1]["reason"] == "age"


def test_waiver_only_stands_down_age_not_other_gates(cfg):
    arm(cfg)
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    run(t.maybe_fresh_green(old_green(shakeout="dipping"), 80.0))
    assert "REVIVAL1" not in t.positions           # dip-skip still applies
    assert lane(a)[-1]["reason"] == "shakeout-dipping"


def test_young_coin_path_untouched_and_unstamped(cfg):
    arm(cfg)
    a = Audit()
    t = Trader(cfg, cfg.data_dir, audit=a)
    seed_regime(t)
    run(t.maybe_fresh_green(old_green(mint="YOUNG1", age_min=13.0), 80.0))
    assert "YOUNG1" in t.positions
    row = lane(a)[-1]
    assert row["decision"] == "enter"
    assert row["evidence"]["old_alive"] is False
    assert "old_alive" not in t.positions["YOUNG1"].evidence


def test_parked_lane_mark_carries_old_alive(cfg):
    arm(cfg)
    cfg.copy._d["fresh_green_paper"] = False       # parked lane still marks
    t = Trader(cfg, cfg.data_dir)
    seed_regime(t)
    run(t.maybe_fresh_green(old_green(), 80.0))
    ours = [m for m in t.shadow.marks if m["mint"] == "REVIVAL1"]
    assert ours and ours[-1]["f"]["old_alive"] == 1
