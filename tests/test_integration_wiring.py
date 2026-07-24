"""2026-07-24 integration audit wiring: accum-confluence lane + flag,
hold-share map/boost, honest first-buyers parsing."""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader

MINT = "ACCMINT1111111111111111111111111111111111111"


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop() \
        .run_until_complete(coro)


def accum_tok(mint=MINT, confl=3):
    t = Token(mint=mint, symbol="ACC", price_usd=1.0, liquidity_usd=30_000,
              vol_m5=5_000, score=80, safety=80, momentum=70, verdict="🟡",
              roundtrip_pct=98.0, decimals=6, mint_renounced=True,
              freeze_renounced=True)
    t.phase = "quiet-accum"
    t.confluence = confl
    return t


def test_accum_lane_enters_on_confluent_accumulation(cfg):
    cfg._d["copy"]["accum_paper"] = True
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_accum(accum_tok(), 80.0))
    assert MINT in t.positions
    assert t.positions[MINT].reason == "accum"
    assert t.accum_count == 1
    # daily cap holds
    t.accum_count = cfg.copy.accum_per_day
    m2 = "M2" + MINT[2:]
    run(t.maybe_accum(accum_tok(mint=m2), 80.0))
    assert m2 not in t.positions


def test_accum_lane_respects_safety_and_conditions(cfg):
    cfg._d["copy"]["accum_paper"] = True
    t = Trader(cfg, cfg.data_dir)
    weak = accum_tok(confl=1)
    run(t.maybe_accum(weak, 80.0))            # one family = no signal
    assert MINT not in t.positions
    bad = accum_tok()
    bad.mint_renounced = False                # keys live = hard no
    run(t.maybe_accum(bad, 80.0))
    assert MINT not in t.positions


class _SpyAudit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **fields):
        self.rows.append({"stage": stage, "action": action, **fields})


def test_accum_lane_rejects_red_verdict(cfg):
    cfg._d["copy"]["accum_paper"] = True
    t = Trader(cfg, cfg.data_dir, audit=(audit := _SpyAudit()))
    red = accum_tok()
    red.verdict = "🔴"
    run(t.maybe_accum(red, 80.0))
    assert MINT not in t.positions
    rows = [r for r in audit.rows
            if r["action"] == "accum" and r.get("reason") == "red-verdict"]
    assert rows and rows[-1]["decision"] == "reject"


def test_accum_lane_liquidity_floor_with_curve_unknown_pass(cfg):
    """radar_gate's exact rule: thin measured liquidity rejects, but a
    curve-phase pair reading 0 is UNKNOWN, not thin — it passes."""
    cfg._d["copy"]["accum_paper"] = True
    t = Trader(cfg, cfg.data_dir, audit=(audit := _SpyAudit()))
    thin = accum_tok()
    thin.liquidity_usd = t.cfg.radar.min_liquidity_usd - 1
    run(t.maybe_accum(thin, 80.0))
    assert MINT not in t.positions
    rows = [r for r in audit.rows if r["action"] == "accum"
            and r.get("reason") == "low-liquidity"]
    assert rows and rows[-1]["decision"] == "reject"

    m2 = "M2" + MINT[2:]
    curve = accum_tok(mint=m2)
    curve.liquidity_usd = 0.0
    curve.dex = "pumpfun"                     # curve phase: 0 liq is unknown
    run(t.maybe_accum(curve, 80.0))
    assert m2 in t.positions


def test_hold_share_subtracts_sells(cfg):
    t = Trader(cfg, cfg.data_dir)
    t._note_hold_flow(MINT, "W1", "BUY", 100.0)
    t._note_hold_flow(MINT, "W2", "BUY", 100.0)
    t._note_hold_flow(MINT, "W3", "BUY", 100.0)
    share, n = t.hold_share(MINT)
    assert (share, n) == (1.0, 3)
    t._note_hold_flow(MINT, "W1", "SELL", 95.0)   # W1 basically out
    share, n = t.hold_share(MINT)
    assert n == 3 and abs(share - 2 / 3) < 1e-9


def test_first_buyers_degenerate_parse_reports_unknown():
    from memehound import solanatracker as st

    rows = [{"wallet": f"W{i}", "mystery_field": 5} for i in range(10)]
    assert st.summarize_first_buyers(rows) is None      # fiction refused
    assert st.last_unparsed_keys is not None

    real = [{"wallet": "A", "holding": 50.0, "bought": 100.0,
             "realized": 12.0},
            {"wallet": "B", "holding": 0.0, "bought": 100.0,
             "realized": -3.0}]
    out = st.summarize_first_buyers(real)
    assert out["first_buyers"] == 2 and out["holding"] == 1
    assert out["sold_pct"] == 50.0


def test_mooner_flag_accum_trigger(cfg):
    import os

    from memehound.moonerflag import MoonerFlag

    cfg._d.setdefault("mooner", {})["enabled"] = True
    os.makedirs(cfg.data_dir, exist_ok=True)
    rows = []

    class Aud:
        def write(self, stage, action, **kw):
            rows.append((stage, action, kw))

    mf = MoonerFlag(cfg, lambda s: None, Aud())
    mf.note_scan(accum_tok())
    fired = [r for r in rows if r[1] == "mooner-flag"]
    assert fired and fired[0][2]["reason"] == "accum-confluence"
