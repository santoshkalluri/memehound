"""Category 3 part 2 — wallet discovery: in equals out.

One `discovery/proposal` row per proposal; each ends in exactly one
terminal row (graded / benched / refused / dropped). Per source per day,
proposed = graded + benched + refused + dropped; a difference is a leak
with the source named.
"""
import asyncio
import contextlib
import json
import os
import time
from types import SimpleNamespace

import pytest

from memehound import bench, gradegovernor, minerdrip, revalpool, scout
from memehound import wallet_discovery as WD
from memehound.models import WalletEvent


class _Audit:
    def __init__(self):
        self.rows = []

    def write(self, stage, action, **kw):
        self.rows.append({"stage": stage, "action": action, **kw})


def _disc(audit, action=None):
    return [r for r in audit.rows if r["stage"] == "discovery"
            and (action is None or r["action"] == action)]


# ------------------------------------------------------------------ unit

def test_proposal_and_outcome_rows_and_the_day_tally(tmp_path):
    a = _Audit()
    led = WD.Ledger(str(tmp_path), audit=a)
    now = 1_790_000_000.0
    t1 = led.propose("W1", "winner", via="winner", now=now)
    t2 = led.propose("W2", "winner", via="winner", now=now)
    t3 = led.propose("W3", "dune", via="dune-20260925", now=now)
    assert led.settle(t1, "graded", "graded", passed=True, now=now + 1)
    assert led.settle(t2, "dropped", "governor", now=now + 1)
    assert led.settle(t3, "refused", "graded-recently", now=now + 1)
    # a token cannot end twice
    assert not led.settle(t1, "dropped", "again", now=now + 2)
    assert led.double_settled == 1
    with pytest.raises(ValueError):
        led.settle(led.propose("W4", "x", now=now), "vanished", "?")
    led.flush()
    props = _disc(a, "proposal")
    outs = _disc(a, "outcome")
    assert [r["wallet"] for r in props] == ["W1", "W2", "W3", "W4"]
    assert props[0]["reason"] == "winner" and props[2]["reason"] == "dune"
    assert [(r["wallet"], r["decision"], r["reason"]) for r in outs] == [
        ("W1", "graded", "graded"), ("W2", "dropped", "governor"),
        ("W3", "refused", "graded-recently")]
    assert outs[0]["evidence"]["passed"] is True
    day = WD.day_of(now)
    counts = WD.day_counts(str(tmp_path), day)
    assert counts["winner"]["proposed"] == 2
    assert counts["winner"]["graded"] == 1 and counts["winner"]["passed"] == 1
    assert counts["winner"]["dropped"] == 1
    assert counts["winner"]["reasons"] == {"graded:graded": 1,
                                          "dropped:governor": 1}
    assert counts["dune"]["refused"] == 1
    # W4 never ended: its source leaks by one
    assert WD.leaks(counts) == [{"source": "x", "proposed": 1, "settled": 0,
                                 "missing": 1}]
    line = WD.summary_line(counts)
    assert "winner in 2 = graded 1 (1 pass) + benched 0 + refused 0 + dropped 1" in line
    assert "x in 1 = " in line and "LEAK +1" in line
    # the ledger file holds every row
    rows = [json.loads(ln) for ln in open(os.path.join(str(tmp_path),
                                                       WD.LEDGER_FILE))]
    assert [r["ev"] for r in rows] == ["proposal"] * 3 + ["outcome"] * 3 \
        + ["proposal"]


def test_tally_merges_across_processes(tmp_path):
    now = 1_790_000_000.0
    a = WD.Ledger(str(tmp_path))
    b = WD.Ledger(str(tmp_path))
    a.propose_and_settle("W1", "cielo", "refused", "unmapped-label", now=now)
    b.propose_and_settle("W2", "cielo", "refused", "unmapped-label", now=now)
    a.flush()
    b.flush()
    c = WD.day_counts(str(tmp_path), WD.day_of(now))["cielo"]
    assert c["proposed"] == 2 and c["refused"] == 2
    assert c["reasons"] == {"refused:unmapped-label": 2}


def test_read_only_ledger_writes_no_file(tmp_path):
    led = WD.Ledger(str(tmp_path))
    led.read_only = True
    led.propose_and_settle("W1", "winner", "refused", "x")
    led.flush()
    assert not os.path.exists(os.path.join(str(tmp_path), WD.LEDGER_FILE))
    assert not os.path.exists(os.path.join(str(tmp_path), WD.TALLY_FILE))


# ------------------------------------------------------------- run_scout

class _Refuser:
    def __init__(self, line, grant):
        self.line, self.grant = line, grant

    def allow(self, line, now=None):
        return line != self.line or self.grant > 0

    @contextlib.contextmanager
    def walk(self, line, rpc=None, now=None):
        if line == self.line:
            self.grant -= 1
        yield self


def _sell(w, mint, sol_in, sol_out, ts):
    return [WalletEvent(wallet=w, side="BUY", mint=mint, token_amount=1000.0,
                        sol_amount=sol_in, sig=f"b{mint}{w}", ts=ts),
            WalletEvent(wallet=w, side="SELL", mint=mint, token_amount=1000.0,
                        sol_amount=sol_out, sig=f"s{mint}{w}", ts=ts + 600)]


def test_run_scout_every_nomination_ends_once(cfg, monkeypatch):
    cfg._d["scout"]["bench_enabled"] = True
    cfg._d["scout"]["grade_per_run"] = 2
    monkeypatch.setitem(bench._instances, cfg.data_dir,
                        bench.Bench(cfg.data_dir))

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        return _sell(w, "m", 1.0, 0.5, time.time() - 3600)   # a loser

    monkeypatch.setattr(scout, "wallet_history", fake_history)
    monkeypatch.setattr(revalpool, "for_cfg", lambda _c: None)
    fake = _Refuser("hunt", grant=1)
    monkeypatch.setattr(gradegovernor, "for_cfg", lambda _c: fake)
    a = _Audit()
    store = scout.Store(cfg.data_dir)
    store.wallets["KNOWN1AAAAAAAAAAAAAAAAAAAAAAAAAA"] = {"net_sol": 5.0}
    buyers = ["KNOWN1AAAAAAAAAAAAAAAAAAAAAAAAAA",
              "FRESH1AAAAAAAAAAAAAAAAAAAAAAAAAA",
              "FRESH2AAAAAAAAAAAAAAAAAAAAAAAAAA",
              "OVER1AAAAAAAAAAAAAAAAAAAAAAAAAAA"]
    asyncio.run(scout.run_scout(cfg, SimpleNamespace(name="paid"), [], store,
                                launch_buyers=buyers, audit=a))
    outs = {r["wallet"]: (r["decision"], r["reason"])
            for r in _disc(a, "outcome")}
    props = [r["wallet"] for r in _disc(a, "proposal")]
    assert sorted(props) == sorted(buyers)
    assert outs["KNOWN1AAAAAAAAAAAAAAAAAAAAAAAAAA"] == ("refused",
                                                      "already-tracked")
    assert outs["OVER1AAAAAAAAAAAAAAAAAAAAAAAAAAA"] == ("dropped",
                                                      "over-budget")
    graded = [w for w, (d, _) in outs.items() if d == "graded"]
    shed = [w for w, (d, r) in outs.items() if (d, r) == ("dropped",
                                                          "governor")]
    assert len(graded) == 1 and len(shed) == 1
    # the governor drop is parked on the bench with a next-day clock
    b = bench.for_cfg(cfg)
    assert shed[0] in b
    assert b.wallets[shed[0]]["from"] == "governor"
    assert b.wallets[shed[0]]["next_due"] <= time.time() + 86400 + 5
    # the graded loser is benched too, through the roster
    assert store.roster.tier(graded[0]) == "bench"
    counts = WD.day_counts(cfg.data_dir, WD.day_of(time.time()))
    assert WD.leaks(counts) == []
    assert counts["launchwin"]["proposed"] == 4


def test_gmgn_feed_refusals_are_named(cfg, monkeypatch):
    from memehound import sources as S

    async def fake_trades(_gcfg):
        return [{"maker": "SOLBUYAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                 "base_address": S.SOL_MINT, "amount_usd": 500,
                 "_source": "gmgn-kol"},
                {"maker": "SMALLAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                 "base_address": "MEME", "amount_usd": 5,
                 "_source": "gmgn-smartmoney"},
                {"maker": "OKAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                 "base_address": "MEME", "amount_usd": 500,
                 "_source": "gmgn-smartmoney"}]

    monkeypatch.setattr(S, "gmgn_track_trades", fake_trades)
    refused = []
    out = asyncio.run(S.gmgn_track_wallets(cfg.gmgn, refused=refused))
    assert out == [("OKAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "gmgn-smartmoney")]
    assert refused == [
        ("SOLBUYAAAAAAAAAAAAAAAAAAAAAAAAAAA", "gmgn-kol", "quote-mint"),
        ("SMALLAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "gmgn-smartmoney",
         "below-min-usd")]


# ------------------------------------------------------------ miner drip

W1 = "MINERWALLETAAAAAAAAAAAAAAAAAAA1"
W2 = "MINERWALLETBBBBBBBBBBBBBBBBBBB2"
DUP = "ALREADYGRADEDXXXXXXXXXXXXXXXXXX"


def _lib(cfg, wallets):
    os.makedirs(cfg.data_dir, exist_ok=True)
    with open(f"{cfg.data_dir}/coin-winners.jsonl", "a") as fh:
        for w in wallets:
            fh.write(json.dumps({"wallet": w, "mint": "M"}) + "\n")


def test_miner_drip_dedupes_and_sheds_are_rows(cfg, monkeypatch):
    cfg._d["scout"]["miner_drip"] = True

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        return []

    monkeypatch.setattr(minerdrip, "wallet_history", fake_history)
    monkeypatch.setattr(revalpool, "for_cfg",
                        lambda _c: SimpleNamespace(pick=lambda: "rung"))
    monkeypatch.setattr(minerdrip, "_seen_cache", {})
    fake = _Refuser("miner", grant=1)
    monkeypatch.setattr(gradegovernor, "for_cfg", lambda _c: fake)
    a = _Audit()
    store = scout.Store(cfg.data_dir)
    store.graded[DUP] = {"at": 1.0, "passed": False}
    _lib(cfg, [DUP, W1, W2])
    res = asyncio.run(minerdrip.sweep(cfg, store, audit=a))
    assert res == {"checked": 1, "passed": 0, "near": 0, "failed": 1,
                   "deduped": 1}
    outs = {r["wallet"]: (r["decision"], r["reason"])
            for r in _disc(a, "outcome")}
    assert outs[DUP] == ("refused", "already-graded")
    assert outs[W1] == ("graded", "below-bar")
    assert outs[W2] == ("dropped", "governor")
    assert _disc(a, "outcome")[1]["evidence"]["passed"] is False
    counts = WD.day_counts(cfg.data_dir, WD.day_of(time.time()))
    assert WD.leaks(counts) == [] and counts["miner"]["proposed"] == 3


# ---------------------------------------------------------- grade_wallets

def test_grade_wallets_every_import_wallet_ends_once(cfg, monkeypatch):
    from memehound import app as app_mod
    cfg._d["scout"]["bench_enabled"] = True
    monkeypatch.setitem(bench._instances, cfg.data_dir,
                        bench.Bench(cfg.data_dir))

    async def fake_history(rpc, w, max_swaps, max_tx, max_age_s,
                           tx_chunk_size=20, cache=None):
        if w.startswith("BOOM"):
            raise RuntimeError("rpc down")
        return _sell(w, "m", 1.0, 0.5, time.time() - 3600)

    monkeypatch.setattr(app_mod, "wallet_history", fake_history)
    monkeypatch.setattr(app_mod.revalpool, "for_cfg", lambda _c: None)
    fake = _Refuser("lists", grant=2)
    monkeypatch.setattr(app_mod.gradegovernor, "for_cfg", lambda _c: fake)
    a = _Audit()
    store = scout.Store(cfg.data_dir)
    store._bench = bench.for_cfg(cfg)
    store.discovery.audit = a
    store.graded["RECENTAAAAAAAAAAAAAAAAAAAAAAAAAA"] = {"at": time.time(),
                                                      "passed": False}
    app = SimpleNamespace(cfg=cfg, rpc=SimpleNamespace(name="paid"),
                          store=store)
    wallets = ["RECENTAAAAAAAAAAAAAAAAAAAAAAAAAA",
               "BOOM1AAAAAAAAAAAAAAAAAAAAAAAAAAA",
               "FAILAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
               "SHEDAAAAAAAAAAAAAAAAAAAAAAAAAAAA"]
    stats = asyncio.run(app_mod.grade_wallets(app, wallets,
                                              via="dune-20260925"))
    assert stats["shed"] == 1 and stats["failed"] == 1
    outs = {r["wallet"]: (r["decision"], r["reason"])
            for r in _disc(a, "outcome")}
    assert outs["RECENTAAAAAAAAAAAAAAAAAAAAAAAAAA"] == ("refused",
                                                      "graded-recently")
    assert outs["BOOM1AAAAAAAAAAAAAAAAAAAAAAAAAAA"] == ("dropped", "error")
    assert outs["FAILAAAAAAAAAAAAAAAAAAAAAAAAAAAA"] == ("graded", "below-bar")
    assert outs["SHEDAAAAAAAAAAAAAAAAAAAAAAAAAAAA"] == ("dropped", "governor")
    assert all(r["reason"] == "dune" for r in _disc(a, "proposal"))
    b = bench.for_cfg(cfg)
    assert b.wallets["SHEDAAAAAAAAAAAAAAAAAAAAAAAAAAAA"]["from"] == "governor"
    assert store.roster.tier("FAILAAAAAAAAAAAAAAAAAAAAAAAAAAAA") == "bench"
    counts = WD.day_counts(cfg.data_dir, WD.day_of(time.time()))
    assert WD.leaks(counts) == [] and counts["dune"]["proposed"] == 4


def test_grade_wallets_accepts_a_minimal_store(cfg, monkeypatch):
    """The passive/CLI fakes carry no ledger, bench or roster."""
    from memehound import app as app_mod

    async def fake_history(rpc, w, max_swaps, max_tx, max_age_s,
                           tx_chunk_size=20, cache=None):
        return [w]

    monkeypatch.setattr(app_mod, "wallet_history", fake_history)
    monkeypatch.setattr(app_mod.scout_mod, "grade",
                        lambda evs, w: SimpleNamespace(
                            wallet=w, closed_trades=4, win_rate=1.0,
                            net_sol=1.0, as_dict=lambda: {"wallet": w}))
    monkeypatch.setattr(app_mod.scout_mod, "passes", lambda *_: True)
    monkeypatch.setattr(app_mod.scout_mod, "near_miss", lambda *_: False)
    monkeypatch.setattr(app_mod.revalpool, "for_cfg", lambda _c: None)
    monkeypatch.setattr(app_mod.gradegovernor, "for_cfg", lambda _c: None)

    class Store:
        def graded_recently(self, w, ttl):
            return False

        def record(self, *a, **k):
            pass

        def save(self):
            pass

    app = SimpleNamespace(cfg=cfg, rpc=SimpleNamespace(name="paid"),
                          store=Store())
    stats = asyncio.run(app_mod.grade_wallets(app, ["W" * 32]))
    assert stats["graded"] == 1


# ------------------------------------------------------------ bench sweep

def test_bench_sweep_proposals_end_once(cfg, monkeypatch):
    cfg._d["scout"]["bench_enabled"] = True
    monkeypatch.setitem(bench._instances, cfg.data_dir,
                        bench.Bench(cfg.data_dir))

    async def fake_history(rpc, w, depth, max_tx=0, max_age_s=0, cache=None,
                           **kw):
        return []

    monkeypatch.setattr(scout, "wallet_history", fake_history)
    monkeypatch.setattr(revalpool, "for_cfg",
                        lambda _c: SimpleNamespace(pick=lambda: object()))
    fake = _Refuser("bench", grant=1)
    monkeypatch.setattr(gradegovernor, "for_cfg", lambda _c: fake)
    b = bench.for_cfg(cfg)
    now = time.time()
    for i in range(2):
        b.add(f"BENCHED{i}AAAAAAAAAAAAAAAAAAAAAAAA", "grade",
              now=now - 10 * 86400)
    a = _Audit()
    store = scout.Store(cfg.data_dir)
    res = asyncio.run(scout.bench_sweep(cfg, store, audit=a))
    assert res["checked"] == 1
    outs = sorted((r["decision"], r["reason"]) for r in _disc(a, "outcome"))
    assert outs == [("dropped", "governor"), ("graded", "below-bar")]
    assert all(r["reason"] == "bench" for r in _disc(a, "proposal"))


# -------------------------------------------------------------- cielo

def test_cielo_listener_unmapped_label_is_a_refused_proposal(tmp_path):
    from memehound import cielo_telegram_listener as L
    out = tmp_path / "gmgn_telegram_adapter.jsonl"
    seen = L.SeenMessageStore(tmp_path / "seen.json")
    health = L.ListenerHealth(tmp_path / "health.json")
    from datetime import datetime, timezone
    msg = SimpleNamespace(
        id=6805, out=False,
        raw_text="#new-wallet Swapped 1.98 #SOL ($160.99) for 13.17M #BELLA "
                 "On #PumpFun @ MC: $12.2k | Age: 2h #solana | Trade | ViewTx",
        date=datetime(2026, 7, 7, 18, 54, 58, tzinfo=timezone.utc))
    res = L.process_cielo_message(
        msg, label_to_wallet={"old": "1" * 32}, seen=seen, jsonl=out,
        heartbeat=tmp_path / "hb.json", health=health,
        logger=lambda *_: None)
    assert res == "unmapped_label"
    assert not out.exists()                     # the alert is still dropped
    counts = WD.day_counts(str(tmp_path), WD.day_of(time.time()))
    assert counts["cielo"]["refused"] == 1
    assert counts["cielo"]["reasons"] == {"refused:unmapped-label": 1}


def test_cielo_sync_unplaced_wallets_are_refused_with_the_reason(tmp_path):
    from memehound import cielo_sync as CS
    visible = [f"V{i:02d}" + "x" * 41 for i in range(45)]
    hidden5 = [f"H{i:02d}" + "x" * 41 for i in range(5)]
    live = CS.LiveList(wallets={w: "lbl" for w in visible}, solana_used=50,
                       solana_limit=50, truncated=True)
    roster = visible + hidden5
    plan = CS.build_sync_plan(roster, live)
    assert plan.adds == [] and plan.removes == []
    out = CS.record_unplaced(plan, roster, live, str(tmp_path),
                             now=1_790_000_000.0)
    assert out == [(w, "no-seat-list-truncated") for w in hidden5]
    counts = WD.day_counts(str(tmp_path), WD.day_of(1_790_000_000.0))
    assert counts["cielo"]["proposed"] == 5
    assert counts["cielo"]["reasons"] == {"refused:no-seat-list-truncated": 5}
