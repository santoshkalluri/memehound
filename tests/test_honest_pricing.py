"""Honest pricing across era 2 exits and era 3 exact-quote entries.

Entry truth: PAPER books the token outAmount from a fresh quote for the exact
SOL size, without a second haircut; no quote means no booking. Exit truth:
leader-sold/leader-exit refresh their price at close time.
"""
import asyncio
import json
import os
import time

import pytest

from memehound.models import Position, SOL_MINT, Token, WalletEvent
from memehound.trader import Trader


pytestmark = pytest.mark.real_paper_entry_quote


@pytest.fixture(autouse=True)
def _default_exact_entry_quote(monkeypatch):
    async def quote(in_mint, out_mint, amount_raw, _slippage_bps=250,
                    **_kwargs):
        if in_mint != SOL_MINT:
            return None
        out_raw = int(amount_raw / 1e9 * 80.0 / 1.0 * 1e6)
        return {"inAmount": str(amount_raw), "outAmount": str(out_raw),
                "routePlan": []}

    monkeypatch.setattr("memehound.sources.jup_quote", quote)


def run(coro):
    return asyncio.run(coro)     # closes its loop: clean under -W error


def make_tok(mint="MINT1", price=1.0, **over):
    fields = dict(mint=mint, symbol="T", price_usd=price,
                  liquidity_usd=50_000, vol_m5=10_000, score=80.0, safety=80,
                  momentum=70, verdict="🟢", roundtrip_pct=98.0, decimals=6,
                  mint_renounced=True, freeze_renounced=True,
                  seen_at=time.time())
    fields.update(over)
    return Token(**fields)


def ledger_rows(t: Trader, kind=None):
    path = os.path.join(t.data_dir, "ledger.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        rows = [json.loads(l) for l in fh]
    return [r for r in rows if kind is None or r.get("kind") == kind]


def jup_stub(monkeypatch, table):
    calls = []

    async def jup(mints, **_kwargs):
        calls.append(list(mints))
        return {m: table[m] for m in mints if table.get(m)}

    async def quote(in_mint, out_mint, amount_raw, _slippage_bps=250,
                    **_kwargs):
        if in_mint != SOL_MINT or not table.get(out_mint):
            return None
        out_raw = int(amount_raw / 1e9 * 80.0 / table[out_mint] * 1e6)
        return {"inAmount": str(amount_raw), "outAmount": str(out_raw),
                "routePlan": []}

    monkeypatch.setattr("memehound.sources.jup_prices", jup)
    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    return calls


HAIRCUT = None  # filled per-test from cfg


# --------------------------------------------------------------- entry truth

def test_entry_books_jup_price_with_dual_stamp(cfg, monkeypatch):
    # feed says $1.00; the exact-size quote yields tokens at $0.93. Entry
    # basis comes from that outAmount with no second paper haircut.
    jup_stub(monkeypatch, {"MINT1": 0.93})
    t = Trader(cfg, cfg.data_dir)
    assert run(t.open(make_tok(price=1.0), 0.1, "test", "", 80.0))
    pos = t.positions["MINT1"]
    assert abs(pos.entry_price - 0.93) < 1e-6
    assert pos.feed_price == 1.0
    assert pos.price_src == "jupiter-exact-quote"
    row = ledger_rows(t, "open")[-1]
    assert row["price_src"] == "jupiter-exact-quote"
    assert row["feed_price"] == 1.0
    assert abs(row["price"] - 0.93) < 1e-6
    assert row["entry_quote"]["requested_in_raw"] == 100_000_000


def test_entry_and_close_price_truth_use_execution_priority(cfg, monkeypatch):
    from memehound.jupiter_priority import DEVELOPER

    calls = []

    async def jup(mints, **kwargs):
        calls.append((list(mints), kwargs))
        return {mint: 0.93 for mint in mints}

    monkeypatch.setattr("memehound.sources.jup_prices", jup)
    trader = Trader(cfg, cfg.data_dir)

    assert run(trader.open(make_tok(), 0.1, "test", "", 80.0))
    trader._route_px.clear()
    assert run(trader._fresh_close_price("MINT1")) == (0.93, "jup")

    assert calls == [
        (["MINT1"], {"lane": DEVELOPER, "priority": "actual_trade"}),
        (["MINT1"], {"lane": DEVELOPER, "priority": "actual_trade"}),
    ]


def test_price_v3_miss_does_not_block_an_exact_quote(cfg, monkeypatch):
    async def quote(_in, _out, amount_raw, _slippage_bps=250, **_kwargs):
        return {"inAmount": str(amount_raw), "outAmount": "4000000",
                "routePlan": []}

    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    t = Trader(cfg, cfg.data_dir)
    assert run(t.open(make_tok(price=2.0), 0.1, "test", "", 80.0))
    pos = t.positions["MINT1"]
    assert abs(pos.entry_price - 2.0) < 1e-9
    assert pos.feed_price == 2.0
    assert pos.price_src == "jupiter-exact-quote"
    row = ledger_rows(t, "open")[-1]
    assert row["price_src"] == "jupiter-exact-quote"


def test_parasite_guard_still_rejects_on_feed_divergence(cfg, monkeypatch):
    # the ±35% guard keeps judging the FEED print vs jupiter — a 3600x
    # phantom is still refused, honest booking or not
    jup_stub(monkeypatch, {"MINT1": 0.0004})
    t = Trader(cfg, cfg.data_dir)
    assert not run(t.open(make_tok(price=1.43), 0.1, "test", "", 80.0))
    assert not t.positions
    assert ledger_rows(t, "entry_price_rejected")


def test_position_roundtrip_keeps_dual_stamp_and_old_rows_load(cfg, monkeypatch):
    jup_stub(monkeypatch, {"MINT1": 0.93})
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(price=1.0), 0.1, "test", "", 80.0))
    reborn = Position.from_dict(t.positions["MINT1"].as_dict())
    assert reborn.feed_price == 1.0 \
        and reborn.price_src == "jupiter-exact-quote"
    # a pre-era-2 state row (no stamps) still loads: absence = era 1
    old = Position.from_dict({"mint": "OLD", "symbol": "O", "entry_price": 1.0,
                              "qty": 1.0, "sol_in": 0.1, "usd_in": 8.0,
                              "opened": time.time(), "reason": "r"})
    assert old.feed_price == 0.0 and old.price_src == ""


# ---------------------------------------------------------------- era stamp

def test_exact_quote_paper_open_and_exit_have_component_era_3(cfg):
    t = Trader(cfg, cfg.data_dir)
    run(t.open(make_tok(), 0.1, "test", "", 80.0))
    run(t.close("MINT1", 2.0, "test-exit", 80.0))
    rows = ledger_rows(t)
    opened = [row for row in rows if row.get("kind") == "open"][-1]
    closed = [row for row in rows if row.get("kind") == "close"][-1]
    assert opened["pricing_era"] == 3
    assert opened["entry_pricing_era"] == 3
    assert closed["pricing_era"] == 3
    assert closed["exit_pricing_era"] == 3
    assert "entry_pricing_era" not in closed


# ---------------------------------------------------------------- exit truth

def arm_keep(cfg):
    cfg._d["exits"]["leader_keep"] = True
    return cfg


def open_kept(t, tok, leader="LDR"):
    t.hands_lookup = lambda w: "diamond"
    t._leader_buy_tokens[(tok.mint, leader)] = (1000.0, time.time())
    assert run(t.open(tok, 0.1, f"copy:{leader}", leader, 80.0))
    return t.positions[tok.mint]


def leader_dump(t, tok, leader="LDR"):
    ev = WalletEvent(wallet=leader, side="SELL", mint=tok.mint,
                     token_amount=600.0, sol_amount=0.06, sig="s",
                     ts=time.time(), symbol="T")
    run(t.on_wallet_event(ev, 80.0))


def test_leader_exit_books_refreshed_price_not_entry_mark(cfg, monkeypatch):
    # THE fixture for the 537-flat-close class: price moved after entry;
    # the close must book the moved market, never the frozen entry mark.
    # resolve_token here mimics the old frozen cache (returns the entry
    # print) — the close must not even consult it.
    table = {"MINT1": 1.0}
    jup_stub(monkeypatch, table)

    async def frozen_cache(_mint):
        return make_tok(price=1.0)               # the stale entry print
    t = Trader(arm_keep(cfg), cfg.data_dir, resolve_token=frozen_cache)
    tok = make_tok(price=1.0)
    pos = open_kept(t, tok)
    table["MINT1"] = 1.5                         # the market moved +50%
    leader_dump(t, tok)
    hc = cfg.copy.sim_haircut_pct / 100.0
    assert "MINT1" not in t.positions
    assert abs(t.closed[-1].exit_price - 1.5 * (1 - hc)) < 1e-9
    row = ledger_rows(t, "close")[-1]
    assert row["reason"] == "leader-exit"
    assert row["price_src"] == "jupiter-exact-quote"
    assert row["trigger_price_src"] == "jup"
    # the old bug's fingerprint must be gone: exit != entry * 0.985/1.015
    assert abs(row["price"] / row["entry_price"] - (1 - hc) / (1 + hc)) > 0.01


def test_leader_sold_reuses_fresh_route_quote(cfg, monkeypatch):
    # a route-stop quote ≤60s old is already the realizable price — reuse
    # it, no second fetch
    cfg._d["exits"]["follow_leader_sell"] = "hard"
    table = {"MINT1": 1.0}
    calls = jup_stub(monkeypatch, table)
    t = Trader(cfg, cfg.data_dir)
    tok = make_tok(price=1.0)
    t.hands_lookup = lambda w: "diamond"
    assert run(t.open(tok, 0.1, "copy:LDR", "LDR", 80.0))
    calls.clear()
    table["MINT1"] = 9.9                            # must NOT be consulted
    t._route_px["MINT1"] = (1.31, time.time())      # fresh realizable quote
    leader_dump(t, tok)
    hc = cfg.copy.sim_haircut_pct / 100.0
    assert abs(t.closed[-1].exit_price - 1.31 * (1 - hc)) < 1e-9
    assert not calls                                 # reused, not refetched
    row = ledger_rows(t, "close")[-1]
    assert row["reason"] == "leader-sold"
    assert row["price_src"] == "jupiter-exact-quote"
    assert row["trigger_price_src"] == "route-quote"


def test_stale_route_quote_is_ignored_and_jup_fetched(cfg, monkeypatch):
    cfg._d["exits"]["follow_leader_sell"] = "hard"
    jup_stub(monkeypatch, {"MINT1": 1.2})
    t = Trader(cfg, cfg.data_dir)
    tok = make_tok(price=1.0)
    assert run(t.open(tok, 0.1, "copy:LDR", "LDR", 80.0))
    t._route_px["MINT1"] = (1.31, time.time() - 120)   # >60s: stale
    leader_dump(t, tok)
    hc = cfg.copy.sim_haircut_pct / 100.0
    assert abs(t.closed[-1].exit_price - 1.2 * (1 - hc)) < 1e-9
    row = ledger_rows(t, "close")[-1]
    assert row["price_src"] == "jupiter-exact-quote"
    assert row["trigger_price_src"] == "jup"


def test_close_last_resorts_stamp_their_src(cfg):
    # jup absent (conftest stub) + no route quote: path print, src stamped
    cfg._d["exits"]["follow_leader_sell"] = "hard"
    t = Trader(cfg, cfg.data_dir)
    tok = make_tok(price=1.0)
    assert run(t.open(tok, 0.1, "copy:LDR", "LDR", 80.0))
    t.positions["MINT1"].path.append((time.time(), 0.4))
    leader_dump(t, tok)
    row = ledger_rows(t, "close")[-1]
    assert row["price_src"] == "jupiter-exact-quote"
    assert row["trigger_price_src"] == "path-print"
    hc = cfg.copy.sim_haircut_pct / 100.0
    assert abs(row["price"] - 0.4 * (1 - hc)) < 1e-9
    # ...and with no print ever recorded, entry is the honest last resort
    t2 = Trader(cfg, cfg.data_dir)
    tok2 = make_tok(mint="MINT2", price=1.0)
    assert run(t2.open(tok2, 0.1, "copy:LDR", "LDR", 80.0))
    ev = WalletEvent(wallet="LDR", side="SELL", mint="MINT2",
                     token_amount=600.0, sol_amount=0.06, sig="s2",
                     ts=time.time(), symbol="T")
    run(t2.on_wallet_event(ev, 80.0))
    row = ledger_rows(t2, "close")[-1]
    assert row["price_src"] == "jupiter-exact-quote"
    assert row["trigger_price_src"] == "entry-fallback"


def test_route_stop_check_caches_realizable_quote(cfg, monkeypatch):
    cfg._d["exits"]["route_stop"] = True
    t = Trader(cfg, cfg.data_dir)
    assert run(t.open(make_tok(price=1.0), 0.1, "test", "", 80.0))

    async def quote(_in, _out, _raw, *_a, **_k):
        return {"outAmount": str(int(0.09 * 1e9))}   # 0.09 SOL out
    monkeypatch.setattr("memehound.sources.jup_quote", quote)
    pos = t.positions["MINT1"]
    now = time.time()
    run(t._route_stop_check("MINT1", pos, 1.0, 80.0, now))
    px, at = t._route_px["MINT1"]
    assert px > 0 and abs(at - now) < 1.0
    realizable = 0.09 * 80.0 / pos.qty
    assert abs(px - realizable) < 1e-9


# ------------------------------------------------------- resolve_token heal

def _app(cfg):
    from memehound.app import App
    return App(cfg)


def test_resolve_token_freshness_is_seen_at_age_not_roundtrip(cfg):
    app = _app(cfg)
    deep_called = []

    async def fake_deep(mint):
        deep_called.append(mint)
        return make_tok(mint=mint, price=3.0)
    app.scanner.deep_check = fake_deep
    # STALE + roundtrip stamped (the exact frozen-cache shape: every mint we
    # ever bought) -> must refresh now
    app.scanner.tokens["MINT1"] = make_tok(price=1.0,
                                           seen_at=time.time() - 600,
                                           roundtrip_pct=98.0)
    tok = run(app.resolve_token("MINT1"))
    assert deep_called == ["MINT1"] and tok.price_usd == 3.0
    # FRESH -> served from the registry, no fetch
    deep_called.clear()
    app.scanner.tokens["MINT2"] = make_tok(mint="MINT2", price=2.0,
                                           seen_at=time.time())
    tok = run(app.resolve_token("MINT2"))
    assert not deep_called and tok.price_usd == 2.0
    # refresh failure -> the stale token still beats nothing

    async def boom(_mint):
        raise RuntimeError("feed down")
    app.scanner.deep_check = boom
    tok = run(app.resolve_token("MINT1"))
    assert tok is app.scanner.tokens["MINT1"]


def test_second_look_price_test_heals_via_fresh_resolve(cfg):
    # second-look's "price still below the leader's fill" ran on the frozen
    # cache; with the freshness repair a stale watch re-resolves and sees
    # the REAL price above the leader's fill -> entry proceeds
    cfg._d["copy"]["second_look"] = True
    cfg._d["copy"]["second_look_min_wait_min"] = 0

    async def fresh(mint):
        return make_tok(mint=mint, price=1.4, whale_net_sol=5.0,
                        large_buyers=2, seen_at=time.time())
    t = Trader(cfg, cfg.data_dir, resolve_token=fresh)
    t.second_look["MINT1"] = {"leader_px": 1.2, "t": time.time() - 60,
                              "wallet": "LDRWALLET"}
    run(t._second_look_sweep(80.0))
    assert "MINT1" in t.positions            # 1.4 > 1.2: skip disproved


def test_deep_check_stamps_seen_at(cfg, monkeypatch):
    from memehound.scanner import Scanner

    async def pairs(mints):
        return {m: {"price_usd": 5.0, "liquidity_usd": 10_000,
                    "pair_address": "PAIR"} for m in mints}
    monkeypatch.setattr("memehound.sources.dex_token_pairs", pairs)
    sc = Scanner(cfg, rpc=None)

    async def no_enrich(_tok):
        return None
    sc.enricher.enrich = no_enrich
    sc.tokens["MINT1"] = make_tok(price=1.0, seen_at=time.time() - 600)
    tok = run(sc.deep_check("MINT1"))
    assert tok.price_usd == 5.0
    assert time.time() - tok.seen_at < 5.0


# ------------------------------------------------------------- shadow marks

def test_entry_class_shadow_mark_rebased_to_jup(cfg, monkeypatch):
    jup_stub(monkeypatch, {"MINT1": 0.9})
    t = Trader(cfg, cfg.data_dir)
    tok = make_tok(price=1.0)
    m = t.shadow.mark("convergence", tok)
    assert m and m["p0"] == 1.0
    run(t.open(tok, 0.1, "convergence", "LDR", 80.0))
    assert m["p0"] == 0.9                        # honest base
    assert m["f"]["p0_src"] == "jup"
    assert m["f"]["p0_feed"] == 1.0
    # marks for OTHER mints / already-scored marks are untouched
    other = t.shadow.mark("green", make_tok(mint="MINT9", price=4.0))
    assert other["p0"] == 4.0 and "p0_src" not in other["f"]


def test_feed_fallback_entry_leaves_mark_feed_based(cfg):
    t = Trader(cfg, cfg.data_dir)          # conftest: jup absent
    tok = make_tok(price=1.0)
    m = t.shadow.mark("convergence", tok)
    run(t.open(tok, 0.1, "convergence", "LDR", 80.0))
    assert m["p0"] == 1.0 and "p0_src" not in m["f"]


def test_pool_gap_refresh_judges_only_the_current_mark(cfg):
    """1D task 6 pin: after a pool feed gap the exit path judges the
    CURRENT observed mark. No intragap peak, trail crossing or transaction
    count is ever synthesized — the peak moves only when a real print
    exceeds it, and stays put when the real print sits below it."""
    t = Trader(cfg, cfg.data_dir)
    tok = make_tok(price=1.0)
    run(t.open(tok, 0.1, "copy:TEST", "", 80.0))
    pos = t.positions[tok.mint]
    pos.opened = time.time() - 10 * 60
    pos.peak_price = 1.3                       # last REAL pre-gap print

    run(t.tick(tok.mint, 1.05, tok, 80.0))     # current mark below the peak
    assert pos.peak_price == 1.3               # nothing invented
    assert tok.mint in t.positions             # judged, not spooked

    run(t.tick(tok.mint, 1.35, tok, 80.0))     # a real new high
    assert pos.peak_price == 1.35              # observed, so it advances
