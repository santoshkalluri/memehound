"""2026-07-12 fix batch: ticker cooldown, path-aware regime gate,
mark-while-parked, entry-audit-after-gates, momentum-fade grace."""
import asyncio
import time

from memehound.models import Token
from memehound.trader import Trader


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def green_tok(mint="MINT1", symbol="USOH", age_min=5.0, **over):
    fields = dict(mint=mint, symbol=symbol, price_usd=1.0,
                  liquidity_usd=60_000, vol_m5=10_000, score=80.0,
                  safety=80, momentum=70, verdict="🟢", roundtrip_pct=98.0,
                  decimals=6, mint_renounced=True, freeze_renounced=True,
                  pair_created_ms=int((time.time() - age_min * 60) * 1000))
    fields.update(over)
    return Token(**fields)


def seed_regime(t, kind="fresh-green", n=8, good=True):
    """Scored marks so the regime gate has evidence; path-aware needs p240."""
    now = time.time()
    for i in range(n):
        p60 = 2.0 if good else 0.5
        p240 = 2.0 if good else 0.5
        mark = t.shadow.mark_price(kind, f"SEED{i}", "S", 1.0)
        t.shadow.force_outcome(mark, "p60", price=p60,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=p240,
                               observed_at=now + 14400)


# ---------------------------------------------------------- ticker cooldown

def test_fresh_green_loss_blocks_the_ticker_not_just_the_mint(cfg):
    t = Trader(cfg, cfg.data_dir)
    seed_regime(t)
    run(t.maybe_fresh_green(green_tok(mint="MINT1", symbol="USOH"), 80.0))
    assert "MINT1" in t.positions

    run(t.close("MINT1", 0.5, "stop-loss", 80.0))          # a losing close
    assert t.fresh_symbol_block.get("USOH")

    # the RELAUNCH: same ticker, brand-new mint — must be refused
    run(t.maybe_fresh_green(green_tok(mint="MINT2", symbol="USOH"), 80.0))
    assert "MINT2" not in t.positions
    # ...but still shadow-marked: parked signals keep accruing evidence
    assert any(m["kind"] == "fresh-green" and m["mint"] == "MINT2"
               for m in t.shadow.marks)

    # a DIFFERENT ticker is unaffected
    run(t.maybe_fresh_green(green_tok(mint="MINT3", symbol="OTHER"), 80.0))
    assert "MINT3" in t.positions


def test_fresh_green_winning_close_sets_no_ticker_block(cfg):
    t = Trader(cfg, cfg.data_dir)
    seed_regime(t)
    run(t.maybe_fresh_green(green_tok(mint="MINT1", symbol="WIN"), 80.0))
    run(t.close("MINT1", 5.0, "take-profit-half", 80.0, fraction=1.0))
    assert "WIN" not in t.fresh_symbol_block


def test_ticker_block_survives_restart(cfg):
    t = Trader(cfg, cfg.data_dir)
    t.fresh_symbol_block["USOH"] = time.time()
    t.save()
    t2 = Trader(cfg, cfg.data_dir)
    assert "USOH" in t2.fresh_symbol_block


# ------------------------------------------------------ path-aware regime

def test_path_aware_hit_needs_the_4h_checkpoint_too(cfg):
    t = Trader(cfg, cfg.data_dir)
    now = time.time()
    # spike-then-dump: up at 60m, dead by 4h — the 07-12 signature
    for i in range(8):
        mark = t.shadow.mark_price("fresh-green", f"S{i}", "S", 1.0)
        t.shadow.force_outcome(mark, "p60", price=1.4,
                               observed_at=now + 3600)
        t.shadow.force_outcome(mark, "p240", price=0.2,
                               observed_at=now + 14400)
    rate60, n = t.shadow.recent_hit_rate(kinds=("fresh-green",))
    rate_path, n_path = t.shadow.recent_hit_rate(kinds=("fresh-green",),
                                                 path_aware=True)
    assert rate60 == 1.0                 # the old gate saw perfection
    assert rate_path == 0.0              # the path gate sees the dump
    assert n == n_path == 8


def test_dead_scored_marks_count_as_misses_not_missing(cfg):
    t = Trader(cfg, cfg.data_dir)
    now = time.time()
    for i, p60 in enumerate((2.0, 0.0, 0.0, 0.0)):   # 0.0 = scored dead
        mark = t.shadow.mark_price("fresh-green", f"D{i}", "D", 1.0,
                                   observed_at=now - 3600)
        if p60 == 0.0:
            t.shadow.fill({}, dead_mints={f"D{i}"}, source="jupiter-route",
                          observed_at=now)
        else:
            t.shadow.force_outcome(mark, "p60", price=p60,
                                   observed_at=now)
    rate, n = t.shadow.recent_hit_rate(kinds=("fresh-green",))
    assert n == 4                        # truthiness used to hide the dead
    assert rate == 0.25


# -------------------------------------------------- mark while parked

def test_parked_fresh_green_still_marks(cfg):
    cfg.as_dict()["copy"]["fresh_green_paper"] = False
    t = Trader(cfg, cfg.data_dir)
    run(t.maybe_fresh_green(green_tok(), 80.0))
    assert not t.positions
    assert any(m["kind"] == "fresh-green" for m in t.shadow.marks)


def test_parked_inflow_still_marks_on_quorum(cfg):
    cfg.as_dict()["copy"]["smart_inflow_paper"] = False
    t = Trader(cfg, cfg.data_dir)
    tok = green_tok(symbol="INF")
    tok.inflow_proven = {"W1": 100.0, "W2": 90.0}
    run(t.maybe_smart_inflow(tok, 80.0))
    assert not t.positions
    assert any(m["kind"] == "smart-inflow" for m in t.shadow.marks)


def test_parked_whale_fomo_still_marks_when_conditions_met(cfg):
    cfg.as_dict()["copy"]["whale_fomo_paper"] = False
    t = Trader(cfg, cfg.data_dir)
    tok = green_tok(symbol="WF", large_buyers=2, whale_net_sol=10.0,
                    flow_breadth=15, tape_organic=60.0)
    run(t.maybe_whale_fomo(tok, 80.0))
    assert not t.positions
    assert any(m["kind"] == "whale-fomo" for m in t.shadow.marks)


# ------------------------------------------------ enter audit after gates

def test_gate_refusal_audits_blocked_not_enter(cfg):
    rows = []

    class Audit:
        def write(self, stage, action, **kw):
            rows.append({"stage": stage, "action": action, **kw})

    t = Trader(cfg, cfg.data_dir, audit=Audit())
    seed_regime(t)
    t.v2gate.enabled = True
    t.v2gate._map = {"MINT1": "creator-rugged-75x"}
    t.v2gate._checked = time.time() + 3600      # freeze the lineage map
    run(t.maybe_fresh_green(green_tok(mint="MINT1"), 80.0))
    assert not t.positions
    lane = [r for r in rows if r["action"] == "fresh-green"]
    assert lane and lane[-1]["decision"] == "blocked"
    assert not any(r.get("decision") == "enter" for r in lane)


def test_open_returns_true_on_booked_paper_fill(cfg):
    t = Trader(cfg, cfg.data_dir)
    ok = run(t.open(green_tok(mint="OK1"), 0.1, "copy:x", "w", 80.0))
    assert ok is True
    assert "OK1" in t.positions
    ok2 = run(t.open(green_tok(mint="OK1"), 0.1, "copy:x", "w", 80.0))
    assert ok2 is False                  # already held: gate refusal


# ---------------------------------------------------- momentum-fade grace

def test_momentum_fade_waits_out_the_entry_grace(cfg):
    t = Trader(cfg, cfg.data_dir)
    tok = green_tok(mint="MF1", symbol="MF")
    tok.buys_m5, tok.sells_m5 = 2, 20            # sell-heavy tape
    run(t.open(tok, 0.1, "whale-fomo", "", 80.0))
    pos = t.positions["MF1"]

    # 1 second old, pnl<0 from the haircut: must NOT fade out
    run(t._exit_ladder("MF1", pos, tok, pos.entry_price * 0.99,
                       80.0, time.time()))
    assert "MF1" in t.positions

    # past the grace window the fade works as before
    pos.opened = time.time() - 10 * 60
    run(t._exit_ladder("MF1", pos, tok, pos.entry_price * 0.99,
                       80.0, time.time()))
    assert "MF1" not in t.positions
    assert t.closed[-1].exit_reason == "momentum-fade"
