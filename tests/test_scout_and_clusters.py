"""Scout grading integrity + cluster detection."""
from memehound import scout
from memehound.clusters import Clusters
from memehound.models import WalletEvent


def ev(side, mint, qty, sol, ts):
    return WalletEvent(wallet="W", side=side, mint=mint, token_amount=qty,
                       sol_amount=sol, sig="s", ts=ts)


def test_grade_profitable_roundtrip():
    events = [ev("BUY", "A", 1000, 1.0, 100), ev("SELL", "A", 1000, 2.0, 200)]
    g = scout.grade(events, "W")
    assert g.closed_trades == 1 and g.wins == 1
    assert abs(g.net_sol - 1.0) < 1e-9
    assert abs(g.best_multiple - 2.0) < 1e-9


def test_grade_airdrop_dump_attack_neutralized():
    """Buy dust, get 10x the stack by transfer, dump everything: proceeds from
    unmatched quantity must NOT count as trading profit."""
    events = [ev("BUY", "A", 100, 0.05, 100),
              ev("SELL", "A", 1100, 5.0, 200)]      # 11x the bought qty
    g = scout.grade(events, "W")
    # matched = 100 of 1100 sold -> proceeds scaled to ~0.4545 SOL
    assert g.net_sol < 0.5, g.net_sol
    assert g.best_multiple < 10.0


def test_grade_sells_without_buys_ignored():
    g = scout.grade([ev("SELL", "A", 500, 3.0, 100)], "W")
    assert g.closed_trades == 0 and g.net_sol == 0.0


def test_passes_bar(cfg):
    # holds must look human — perfect wins on 10-second holds now trip the
    # farm-guard by design, so this wallet holds ~30 minutes
    g = scout.grade([ev("BUY", m, 100, 0.5, i) for i, m in
                     enumerate("ABCD")] +
                    [ev("SELL", m, 100, 1.0, 1800 + i) for i, m in
                     enumerate("ABCD")], "W")
    assert g.closed_trades == 4 and g.win_rate == 1.0
    assert scout.passes(g, cfg.scout)


def test_clusters_union_and_discount(tmp_path):
    c = Clusters(str(tmp_path / "c.json"))
    for i, m in enumerate(("m1", "m2", "m3")):       # 3 mints, same-second
        for w in ("w1", "w2", "w3"):
            c.add_buy(w, m, 1000.0 + i * 100)
    assert c.same("w1", "w3")
    assert c.independent_count(["w1", "w2", "w3"]) == 1
    assert c.independent_count(["w1", "outsider"]) == 2
    # two co-bought mints alone do NOT link under the tight rule
    c2 = Clusters(str(tmp_path / "c2.json"))
    for i, m in enumerate(("mX", "mY")):
        c2.add_buy("a", m, 1000.0 + i * 100)
        c2.add_buy("b", m, 1002.0 + i * 100)
    assert not c2.same("a", "b")


def test_clusters_persist_and_rebuild(tmp_path):
    path = str(tmp_path / "c.json")
    c = Clusters(path)
    for i, m in enumerate(("m1", "m2", "m3")):
        c.add_buy("a", m, 1000.0 + i * 100)
        c.add_buy("b", m, 1002.0 + i * 100)
    c.save(force=True)
    c2 = Clusters(path)
    assert c2.same("a", "b")


def test_clusters_herding_never_links(tmp_path):
    """EPIK regression (2026-07-27): independent wallets that chase the same
    trending coins tens of seconds apart must NOT fuse — the old 180s/2-mint
    rule chained 91% of the tracked universe into one blob and pile-in could
    never fire (13 real buyers counted as 2 opinions)."""
    c = Clusters(str(tmp_path / "c.json"))
    wallets = [f"w{i}" for i in range(13)]
    for j in range(6):                       # 6 shared trending mints
        for i, w in enumerate(wallets):
            c.add_buy(w, f"trend{j}", 1000.0 + j * 3600 + i * 30)
    assert c.independent_count(wallets) == len(wallets)


def test_clusters_size_cap(tmp_path):
    """No union may grow a cluster past MAX_CLUSTER_WALLETS — a 'cluster'
    holding half the graded universe is herding, not one hand."""
    from memehound.clusters import MAX_CLUSTER_WALLETS
    c = Clusters(str(tmp_path / "c.json"))
    wallets = [f"w{i}" for i in range(MAX_CLUSTER_WALLETS + 10)]
    for j in range(4):                       # tight same-second bundles
        for w in wallets:
            c.add_buy(w, f"m{j}", 1000.0 + j * 100)
    biggest = max(len(c.cluster_of(w)) for w in wallets)
    assert biggest <= MAX_CLUSTER_WALLETS
    assert c.independent_count(wallets) >= 2


def test_clusters_legacy_book_resets(tmp_path):
    """A pre-v2 clusters.json (old loose-rule evidence) is discarded on load."""
    import json
    path = str(tmp_path / "c.json")
    with open(path, "w") as f:
        json.dump({"a|b": ["m1", "m2", "m3"]}, f)    # legacy bare-map format
    c = Clusters(path)
    assert not c.same("a", "b")
    # and the new format round-trips
    for i, m in enumerate(("m1", "m2", "m3")):
        c.add_buy("a", m, 1000.0 + i * 100)
        c.add_buy("b", m, 1002.0 + i * 100)
    c.save(force=True)
    assert Clusters(path).same("a", "b")


# ---------------------------------------------------- winner-seller discovery

def tok(mint, symbol, liq=50000, vol_h1=9000, chg_h1=0.0, chg_h24=0.0,
        pair="P"):
    from memehound.models import Token
    return Token(mint=mint, symbol=symbol, pair_address=pair,
                 liquidity_usd=liq, vol_h1=vol_h1,
                 chg_h1=chg_h1, chg_h24=chg_h24)


def test_pick_winners_filters_and_ranks_fresh_pumps_first(cfg):
    tokens = {
        "fresh": tok("fresh", "FRESH", chg_h1=60, chg_h24=10),
        "stale": tok("stale", "STALE", chg_h1=2, chg_h24=150),
        "thin": tok("thin", "THIN", liq=2000, chg_h1=300, chg_h24=900),
        "flat": tok("flat", "FLAT", chg_h1=5, chg_h24=20),
        "nopair": tok("nopair", "NOPAIR", chg_h1=90, chg_h24=90, pair=""),
        "quiet": tok("quiet", "QUIET", vol_h1=100, chg_h1=90, chg_h24=90),
        "glitch": tok("glitch", "GLITCH", chg_h1=50, chg_h24=2e11),
    }
    w = scout.pick_winners(tokens, cfg.scout)
    # fresh h1 pump outranks a bigger pump that ended hours ago; thin
    # liquidity / dead tape / no pair / launch-tick-artifact never qualify
    assert [t.symbol for t in w] == ["FRESH", "STALE"]


def test_near_miss_is_two_of_three(cfg):
    from memehound.models import WalletGrade
    on_cusp = WalletGrade(wallet="W", closed_trades=7, wins=4, net_sol=0.1)
    assert not scout.passes(on_cusp, cfg.scout)
    assert scout.near_miss(on_cusp, cfg.scout)          # closed ✓ wr ✓ net ✗
    bot = WalletGrade(wallet="B", closed_trades=0, wins=0, net_sol=0.0)
    assert not scout.near_miss(bot, cfg.scout)
    passer = WalletGrade(wallet="P", closed_trades=5, wins=4, net_sol=2.0)
    assert scout.passes(passer, cfg.scout)
    assert not scout.near_miss(passer, cfg.scout)       # passing ≠ near


def test_sensor_candidate_and_store_lifecycle(cfg, tmp_path):
    from memehound.models import WalletGrade
    g = WalletGrade(wallet="S", closed_trades=4, wins=2, net_sol=0.2,
                    median_hold_min=30.0)
    assert scout.sensor_candidate(g, cfg.scout)

    store = scout.Store(str(tmp_path))
    store.add_sensor(g, max_sensors=3, via="winner")
    assert "S" in store.sensors
    assert scout.Store(str(tmp_path)).sensors["S"]["label"].startswith("watch:")

    p = WalletGrade(wallet="S", closed_trades=4, wins=3, net_sol=1.0,
                    median_hold_min=30.0)
    store.add(p, max_wallets=3, via="winner")
    fresh = scout.Store(str(tmp_path))
    assert "S" in fresh.wallets and "S" not in fresh.sensors


def test_sensor_cap_survives_merge_on_save(tmp_path):
    from memehound.models import WalletGrade
    store = scout.Store(str(tmp_path))
    for i in range(4):
        g = WalletGrade(wallet=f"W{i}", closed_trades=2, wins=1,
                        net_sol=0.1 + i, median_hold_min=30.0)
        store.add_sensor(g, max_sensors=2, via="hot-pair")
    assert set(scout.Store(str(tmp_path)).sensors) == {"W2", "W3"}


def test_store_near_miss_quarter_ttl(cfg, tmp_path):
    import time
    from memehound.models import WalletGrade
    store = scout.Store(str(tmp_path))
    g = WalletGrade(wallet="W", closed_trades=7, wins=4, net_sol=0.1)
    store.record(g, passed=False, via="winner", near=True)
    assert store.graded_recently("W", 24)               # inside 6h window
    store.graded["W"]["at"] = time.time() - 7 * 3600
    assert not store.graded_recently("W", 24)           # near: free after 6h
    store.record(g, passed=False, via="hot-pair", near=False)
    store.graded["W"]["at"] = time.time() - 7 * 3600
    assert store.graded_recently("W", 24)               # full TTL still holds


def test_label_marks_winner_channel():
    from memehound.models import WalletGrade
    g = WalletGrade(wallet="W", closed_trades=5, wins=4, net_sol=4.0)
    assert "💰" in scout.label_for(g, "winner")
    assert "💰" not in scout.label_for(g, "")


def test_discover_sellers_keeps_pure_profit_takers_only(cfg):
    """Sellers of the winner mint count; buyers and same-tx arb bots don't."""
    import asyncio
    import time

    from memehound import sources
    sources._sol_price_cache = (150.0, time.time())     # no network in tests

    def fake_tx(signer, lamport_delta, mints_delta):
        pre_tok = [{"owner": signer, "mint": m,
                    "uiTokenAmount": {"uiAmount": 1000.0}}
                   for m in mints_delta]
        post_tok = [{"owner": signer, "mint": m,
                     "uiTokenAmount": {"uiAmount": 1000.0 + d}}
                    for m, d in mints_delta.items()]
        return {"blockTime": 1_700_000_000,
                "transaction": {"message": {"accountKeys": [
                    {"pubkey": signer, "signer": True}]}},
                "meta": {"err": None, "fee": 5000,
                         "preBalances": [10_000_000_000],
                         "postBalances": [10_000_000_000 + lamport_delta - 5000],
                         "preTokenBalances": pre_tok,
                         "postTokenBalances": post_tok}}

    txs = {
        "s1": fake_tx("SELLER", +2_000_000_000, {"WIN": -500}),
        "s2": fake_tx("BUYER", -1_000_000_000, {"WIN": +300}),
        "s3": fake_tx("ARB", +50_000_000, {"WIN": -100, "OTHER": +100}),
        "s4": fake_tx("DUST", +10_000_000, {"WIN": -1}),     # 0.01 SOL < floor
    }

    class FakeRpc:
        async def signatures(self, addr, limit=50, before=None):
            return [{"signature": s, "err": None} for s in txs]

        async def transaction(self, sig):
            return txs[sig]

    async def run():
        return await scout.discover_sellers(FakeRpc(),
                                            [tok("WIN", "WIN", chg_h1=90)])

    sellers = asyncio.run(run())
    assert sellers == ["SELLER"]


def test_birdeye_gainers_filter_realized_only():
    """Birdeye's headline pnl is mark-to-market: a bag-holder can show +300M
    unrealized while being down cash. Only positive REALIZED survives."""
    from memehound.sources import filter_gainers
    items = [
        {"address": "BAGHOLDER", "pnl": 3.2e8, "realized_pnl": -15295.0,
         "trade_count": 337},
        {"address": "REALIZED", "pnl": 5000.0, "realized_pnl": 4200.0,
         "trade_count": 80},
        {"address": "LUCKY", "realized_pnl": 900.0, "trade_count": 2},
        {"address": "MEVBOT", "realized_pnl": 9000.0, "trade_count": 80000},
        {"realized_pnl": 100.0, "trade_count": 50},
    ]
    assert filter_gainers(items) == ["REALIZED"]


def test_birdeye_label_tag():
    from memehound.models import WalletGrade
    g = WalletGrade(wallet="W", closed_trades=5, wins=4, net_sol=1.0)
    assert "🐦" in scout.label_for(g, "birdeye")


def test_wallet_history_horizon_is_a_parameter(monkeypatch):
    """The 30-day position ruler reads history the 3-day scalper ruler
    stops at."""
    import asyncio, time
    from memehound import tracker

    async def solp():
        return 150.0
    monkeypatch.setattr("memehound.tracker.S.sol_price", solp)

    now = time.time()

    class Rpc:
        tx_calls = 0

        async def signatures(self, addr, limit=50, before=None):
            if before:                       # single page
                return []
            return [{"signature": "new", "blockTime": now - 3600},
                    {"signature": "old", "blockTime": now - 10 * 86400}]

        async def transaction(self, sig):
            Rpc.tx_calls += 1
            return {"meta": {}, "transaction": {"message": {}}}

    run = asyncio.new_event_loop().run_until_complete
    run(tracker.wallet_history(Rpc(), "W", max_age_s=86400))
    assert Rpc.tx_calls == 1                 # stopped at the old row
    Rpc.tx_calls = 0
    run(tracker.wallet_history(Rpc(), "W", max_age_s=30 * 86400))
    assert Rpc.tx_calls == 2                 # position ruler reads it


def test_wallet_history_passes_transaction_chunk_size(monkeypatch):
    import asyncio, time
    from memehound import tracker

    async def solp():
        return 150.0
    monkeypatch.setattr("memehound.tracker.S.sol_price", solp)

    now = time.time()

    class Rpc:
        chunk_sizes = []

        async def signatures(self, addr, limit=50, before=None):
            if before:
                return []
            return [{"signature": "s1", "blockTime": now - 60},
                    {"signature": "s2", "blockTime": now - 60}]

        async def transactions(self, sigs, chunk_size=20):
            Rpc.chunk_sizes.append(chunk_size)
            return [{"meta": {}, "transaction": {"message": {}}}
                    for _ in sigs]

    run = asyncio.new_event_loop().run_until_complete
    run(tracker.wallet_history(Rpc(), "W", max_tx=2, tx_chunk_size=3))

    assert Rpc.chunk_sizes == [3]


def test_store_save_merges_disk_grades(tmp_path):
    """A CLI import and the daemon must not clobber each other's grades."""
    from memehound.scout import Store
    a = Store(str(tmp_path))
    b = Store(str(tmp_path))
    a.graded["W1"] = {"at": 100.0, "net_sol": 1.0}
    a.save()
    b.graded["W2"] = {"at": 200.0, "net_sol": 2.0}
    b.save()                                  # must not erase W1
    fresh = Store(str(tmp_path))
    assert set(fresh.graded) >= {"W1", "W2"}
    # newest verdict per wallet wins
    a.graded["W2"] = {"at": 50.0, "net_sol": -9.0}   # stale copy of W2
    a.save()
    assert Store(str(tmp_path)).graded["W2"]["at"] == 200.0


def test_fast_wallet_history_paginates_past_100(monkeypatch):
    """Audit finding #7: deep graders must not truncate at one page."""
    import asyncio, time
    from memehound import tracker as T

    NOW = time.time()

    class Rpc:
        def __init__(self):
            self.pages = 0
        async def transactions_for_address(self, addr, limit=100,
                                           pagination_token=None):
            self.pages += 1
            base = 0 if pagination_token is None else 100
            items = [{"blockTime": NOW - (base + i),
                      "meta": {"err": None, "preBalances": [], "postBalances": [],
                               "preTokenBalances": [], "postTokenBalances": []},
                      "transaction": {"signatures": [f"s{base+i}"],
                                      "message": {"accountKeys": []}}}
                     for i in range(min(limit, 100))]
            return items, (None if pagination_token else "tok2")

    async def fake_sol_price():
        return 150.0
    monkeypatch.setattr(T.S, "sol_price", fake_sol_price)
    rpc = Rpc()
    out = asyncio.run(T.wallet_history(rpc, "W", max_swaps=500, max_tx=150,
                                       max_age_s=30 * 86400))
    assert rpc.pages == 2                        # paginated past page one
    assert out == []                             # no swaps in empty txs, but
                                                 # both pages were consumed


def test_grade_counts_meaningful_partial_exits_as_trades():
    """A wallet banking half of each winner has a track record — zero
    'closed trades' was the grader's biggest false-negative (2026-07-11)."""
    from memehound.models import WalletEvent
    from memehound.scout import grade

    def ev(side, mint, qty, sol, ts):
        return WalletEvent(wallet="W", side=side, mint=mint, token_amount=qty,
                           sol_amount=sol, sig=f"s{ts}", ts=ts)

    events = [
        # sold 50%: counts as a closed WIN (cost 0.5, proceeds 1.5)
        ev("BUY", "M1", 100, 1.0, 1000), ev("SELL", "M1", 50, 1.5, 2000),
        # sold 30% but cost of matched part is dust (< 0.05 SOL): no trade
        ev("BUY", "M2", 100, 0.04, 1000), ev("SELL", "M2", 30, 0.05, 2000),
        # sold 15%: below the 25% bar — realized part counts, trade doesn't
        ev("BUY", "M3", 100, 1.0, 1000), ev("SELL", "M3", 15, 0.3, 2000),
    ]
    g = grade(events, "W")
    assert g.closed_trades == 1
    assert g.wins == 1
    # M1 +1.0 (trade), M2 +0.038 and M3 +0.15 (realized-only, no trade)
    assert abs(g.net_sol - (1.0 + 0.038 + 0.15)) < 0.01


def test_adopt_import_passers_a_tier_only(cfg, tmp_path):
    from memehound.scout import Store, adopt_import_passers

    store = Store(str(tmp_path))
    store.graded = {
        "GOODWALLET": {"passed": True, "via": "import", "closed_trades": 6,
                       "wins": 4, "net_sol": 5.2, "swaps_seen": 30},
        "WEAKPASSER": {"passed": True, "via": "import", "closed_trades": 4,
                       "wins": 3, "net_sol": 0.8, "swaps_seen": 20},  # < A bar
        "SCOUTFIND": {"passed": True, "via": "winner", "closed_trades": 6,
                      "wins": 4, "net_sol": 9.0},   # not import channel
    }
    n = adopt_import_passers(store, cfg.scout)
    assert n == 1
    assert "GOODWALLET" in store.wallets
    assert "WEAKPASSER" not in store.wallets
    assert "SCOUTFIND" not in store.wallets


def test_scout_loop_empty_tick_never_skips_revalidation():
    """2026-08-02 trap: winners_to_sample 0 (or a starved feed) made the
    empty-tick guard skip the WHOLE sweep, freezing roster revalidation and
    demotions too. The skip must sit AFTER the revalidate() call, and the
    zero-knob must be called out loudly before the loop starts."""
    from pathlib import Path

    src = (Path(__file__).parent.parent / "memehound" / "app.py").read_text()
    block = src.split("async def scout_loop", 1)[1]
    assert block.index("revalidate(") < \
        block.index("if not hot and not winners"), \
        "empty-tick skip runs before revalidate() — the 08-02 trap is back"
    pre_loop = block.split("while not stop", 1)[0]
    assert "winners_to_sample" in pre_loop, \
        "zero winners_to_sample no longer warned about before the loop"


def test_adopt_import_passers_accepts_dune_batch_vias(cfg, tmp_path):
    """Weekly Dune pulls grade with dated provenance tags (dune-YYYYMMDD).
    They are batch-graded imports and must adopt through the same door —
    prefix-matched, so next week's tag works without a code change. The
    A-tier bar still holds, and a regrade that flips `via` must not orphan
    the wallet while `first_via` keeps the dune tag."""
    from memehound.scout import Store, adopt_import_passers

    store = Store(str(tmp_path))
    store.graded = {
        "DUNEACE": {"passed": True, "via": "dune-20260804",
                    "closed_trades": 10, "wins": 8, "net_sol": 28.6,
                    "swaps_seen": 40},
        "DUNEWEAK": {"passed": True, "via": "dune-20260804",
                     "closed_trades": 5, "wins": 3, "net_sol": 0.9,
                     "swaps_seen": 20},          # below A bar: stays out
        "DUNEREGRADED": {"passed": True, "via": "auto",
                         "first_via": "dune-20260728",
                         "closed_trades": 8, "wins": 6, "net_sol": 5.0,
                         "swaps_seen": 30},      # regrade flipped via
        "SCOUTFIND": {"passed": True, "via": "winner",
                      "closed_trades": 6, "wins": 4, "net_sol": 9.0},
    }
    n = adopt_import_passers(store, cfg.scout)
    assert n == 2
    assert "DUNEACE" in store.wallets
    assert "DUNEREGRADED" in store.wallets
    assert "DUNEWEAK" not in store.wallets
    assert "SCOUTFIND" not in store.wallets


def test_adopt_graded_passers_seats_every_qualifier_in_one_cycle(cfg,
                                                                 tmp_path):
    """The 1-2 wallets/cycle roster crawl (owner flag 2026-08-04) was loop
    shape: discovery passers only ever seated inside grade_one, in the one
    run that graded them. The backfill sweep seats EVERY stranded passer in
    a single cycle — bars unchanged."""
    from memehound.scout import Store, adopt_graded_passers

    store = Store(str(tmp_path))
    store.graded = {
        f"PASSER{i:02d}": {"passed": True, "via": "winner",
                           "closed_trades": 6, "wins": 4,
                           "net_sol": 2.0 + i, "swaps_seen": 30}
        for i in range(30)
    }
    store.graded["BELOWBAR"] = {"passed": False, "via": "winner",
                                "closed_trades": 2, "wins": 2,
                                "net_sol": 9.0}       # grader said no
    store.graded["IMPORTROW"] = {"passed": True, "via": "import",
                                 "closed_trades": 6, "wins": 4,
                                 "net_sol": 9.0}      # import door's job
    store.graded["SLOWSTAR"] = {"passed": True, "via": "winner",
                                "closed_trades": 6, "wins": 4,
                                "net_sol": 9.0}
    store.slow["SLOWSTAR"] = {"net_sol": 9.0}         # slow lane owns it
    n = adopt_graded_passers(store, cfg.scout)
    assert n == 30                     # every qualifier, ONE cycle
    assert all(f"PASSER{i:02d}" in store.wallets for i in range(30))
    assert "BELOWBAR" not in store.wallets
    assert "IMPORTROW" not in store.wallets
    assert "SLOWSTAR" not in store.wallets


def test_adopt_graded_passers_insider_screen_still_bars_the_door(cfg,
                                                                 tmp_path):
    from memehound.scout import Store, adopt_graded_passers

    class RingScreen:
        enabled = True

        def verdict(self, w, **_):
            return ("insider-ring" if w == "RINGED" else "clean"), {}

    store = Store(str(tmp_path))
    store.graded = {
        "RINGED": {"passed": True, "via": "winner", "closed_trades": 8,
                   "wins": 6, "net_sol": 12.0, "swaps_seen": 30},
        "HONEST": {"passed": True, "via": "gmgn-smartmoney",
                   "closed_trades": 8, "wins": 6, "net_sol": 4.0,
                   "swaps_seen": 30},
    }
    n = adopt_graded_passers(store, cfg.scout, screen=RingScreen())
    assert n == 1
    assert "HONEST" in store.wallets
    assert "RINGED" not in store.wallets


def test_adopt_per_cycle_ceiling_spends_on_the_strongest(cfg, tmp_path):
    """scout.adopt_per_cycle is the tunable ceiling (0/None = unlimited,
    the code default). A finite budget goes to the best-ranked records."""
    from memehound.scout import Store, adopt_graded_passers

    store = Store(str(tmp_path))
    store.graded = {
        f"W{i}": {"passed": True, "via": "winner", "closed_trades": 6,
                  "wins": 4, "net_sol": float(i), "swaps_seen": 30}
        for i in range(1, 6)
    }
    n = adopt_graded_passers(store, cfg.scout, limit=2)
    assert n == 2
    assert set(store.wallets) == {"W5", "W4"}   # strongest first


def test_adopt_graded_passers_full_roster_floor_skip(cfg, tmp_path):
    """The 2026-07-14 churn lesson holds for the backfill too: at a full
    roster, an at-or-below-floor candidate is never adopt-then-evicted."""
    from memehound.scout import Store, adopt_graded_passers

    cfg.as_dict()["scout"]["max_wallets"] = 2
    store = Store(str(tmp_path))
    store.wallets = {
        "INCUMBENT1": {"net_sol": 5.0},
        "INCUMBENT2": {"net_sol": 4.0},
    }
    store.graded = {
        "BELOWFLOOR": {"passed": True, "via": "winner", "closed_trades": 6,
                       "wins": 4, "net_sol": 3.0, "swaps_seen": 30},
        "OUTRANKER": {"passed": True, "via": "winner", "closed_trades": 8,
                      "wins": 6, "net_sol": 9.0, "swaps_seen": 30},
    }
    n = adopt_graded_passers(store, cfg.scout)
    assert n == 1
    assert "OUTRANKER" in store.wallets
    assert "BELOWFLOOR" not in store.wallets
