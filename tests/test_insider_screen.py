"""2026-07-15 insider screen: a manufactured record passes the PnL bar but
must not become a leader. Three tells, all from cached data — funder lineage,
one-family concentration, sniper speed. Unknown abstains (never guilty)."""
import time

from memehound import insider, walletcache
from memehound.insider import screen_events
from memehound.models import WalletEvent
from memehound.scout import Store, adopt_import_passers


class FakeBook:
    def __init__(self, creators=None):
        self.creators = creators or {}


def ev(mint, side, sol, ts, tok=1000.0):
    return WalletEvent(wallet="W", side=side, mint=mint, token_amount=tok,
                       sol_amount=sol, sig=f"{mint}{side}{ts}", ts=ts)


def roundtrip(mint, buy_sol, sell_sol, buy_ts, sell_ts=None):
    return [ev(mint, "BUY", buy_sol, buy_ts),
            ev(mint, "SELL", sell_sol, sell_ts or buy_ts + 3600)]


def test_ring_one_family_flagged():
    now = time.time()
    events = []
    idx = {}
    for i in range(4):
        m = f"ring{i}"
        events += roundtrip(m, 1.0, 3.0, now - 86400 + i)
        idx[m] = ("DEV1", None, now - 90000)     # same creator every time
    verdict, d = screen_events(events, idx, FakeBook())
    assert verdict == "insider-ring"
    assert d["top_frac"] == 1.0


def test_clean_trader_spread_across_creators():
    now = time.time()
    events, idx = [], {}
    for i in range(4):
        m = f"coin{i}"
        events += roundtrip(m, 1.0, 3.0, now - 86400 + i)
        idx[m] = (f"CREATOR{i}", None, now - 90000)   # all different teams
    verdict, _ = screen_events(events, idx, FakeBook())
    assert verdict == "clean"


def test_unknown_creators_abstain_from_ring():
    now = time.time()
    events, idx = [], {}
    for i in range(4):
        m = f"x{i}"
        events += roundtrip(m, 1.0, 3.0, now - 86400 + i)   # no index entries
    verdict, d = screen_events(events, idx, FakeBook())
    assert verdict == "clean"          # resolved < min → no ring judgment
    assert d["resolved"] == 0


def test_sniper_speed_profile_demotes_not_rejects():
    now = time.time()
    events, idx = [], {}
    for i in range(6):
        m = f"snipe{i}"
        created = now - 86400 + i * 100
        events += roundtrip(m, 1.0, 2.0, created + 2)   # bought 2s after mint
        idx[m] = (f"CREATOR{i}", None, created)          # diverse → not a ring
    verdict, d = screen_events(events, idx, FakeBook())
    assert verdict == "sniper-profile"
    assert d["median_latency_s"] < 10


def test_lineage_wallet_funder_is_its_own_winner_team():
    now = time.time()
    events = roundtrip("m1", 1.0, 5.0, now - 86400)
    idx = {"m1": ("TEAMDEV", "TREASURY", now - 90000)}
    verdict, _ = screen_events(events, idx, FakeBook(),
                               wallet_funder="TREASURY")
    assert verdict == "insider-lineage"


def test_slow_organic_bagholder_stays_clean():
    now = time.time()
    events, idx = [], {}
    for i in range(4):
        m = f"org{i}"
        created = now - 200000 + i * 1000
        events += roundtrip(m, 1.0, 4.0, created + 3600)   # bought an hour in
        idx[m] = (f"C{i}", None, created)
    verdict, _ = screen_events(events, idx, FakeBook())
    assert verdict == "clean"


def test_thin_coverage_is_inconclusive_not_ring():
    # the FLiYfD2z shape: 3 resolvable wins on one family (enough to trip
    # min_resolved) but 5 more wins on coins we can't resolve (creators
    # pre-date our registry). Coverage 3/8 < 0.5 → abstain, don't convict.
    now = time.time()
    events, idx = [], {}
    for i in range(3):
        m = f"fam{i}"
        events += roundtrip(m, 1.0, 3.0, now - 86400 + i)
        idx[m] = ("SAMEDEV", None, now - 90000)
    for i in range(5):
        m = f"unk{i}"
        events += roundtrip(m, 1.0, 5.0, now - 86400 + i)   # no index entry
    verdict, d = screen_events(events, idx, FakeBook())
    assert verdict == "inconclusive"
    assert d["profitable_mints"] == 8 and d["resolved"] == 3
    assert d["coverage"] == 0.375


def test_good_coverage_ring_still_convicts():
    # 5 wins all on one family, all resolvable → coverage 1.0, still a ring
    now = time.time()
    events, idx = [], {}
    for i in range(5):
        m = f"ring{i}"
        events += roundtrip(m, 1.0, 3.0, now - 86400 + i)
        idx[m] = ("ONEDEV", None, now - 90000)
    verdict, d = screen_events(events, idx, FakeBook())
    assert verdict == "insider-ring"
    assert d["coverage"] == 1.0


def test_inconclusive_is_roster_eligible():
    # inconclusive ranks with clean — not a reject, not sensor-only
    assert not insider.is_reject("inconclusive")
    assert not insider.is_sensor_only("inconclusive")
    assert insider._RANK["inconclusive"] == insider._RANK["clean"]


def test_version_bump_forces_rescreen():
    now = time.time()
    row = {}
    insider.stamp(row, "clean", {})
    assert insider.fresh_verdict(row) == "clean"           # fresh, current ver
    row["insider"]["ver"] = insider.SCREEN_VERSION - 1      # simulate old stamp
    assert insider.fresh_verdict(row) is None              # stale → re-screen
    # a verdict with no version at all is treated as v1 = stale now
    row2 = {"insider": {"verdict": "clean", "at": now}}
    assert insider.fresh_verdict(row2) is None


def _seed_cache(cfg, wallet, events):
    cache = walletcache.for_cfg(cfg)
    for e in events:
        cache.add_events(wallet, e.sig, [{"mint": e.mint, "side": e.side,
                                          "token_amount": e.token_amount,
                                          "sol_amount": e.sol_amount,
                                          "ts": e.ts}])
    return cache


def _write_launches(cfg, rows):
    import os
    os.makedirs(cfg.data_dir, exist_ok=True)
    import json
    with open(f"{cfg.data_dir}/launches.jsonl", "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def _import_row(net=5.0, wr=0.8):
    return {"passed": True, "via": "import", "closed_trades": 5,
            "wins": int(5 * wr), "net_sol": net, "win_rate": wr,
            "best_multiple": 3.0, "at": time.time()}


def test_adoption_rejects_insider_ring(cfg):
    insider._index_cache["key"] = None       # force reload for this data dir
    now = time.time()
    wallet = "RINGWALLET" + "1" * 30
    events = []
    rows = []
    for i in range(4):
        m = f"ringmint{i}"
        events += roundtrip(m, 1.0, 3.0, now - 86400 + i)
        rows.append({"mint": m, "creator": "SAMEDEV", "funder": None,
                     "t": now - 90000})
    _seed_cache(cfg, wallet, events)
    _write_launches(cfg, rows)
    store = Store(cfg.data_dir)
    store.graded[wallet] = _import_row()
    screen = insider.Screener(cfg)
    adopt_import_passers(store, cfg.scout, screen=screen)
    assert wallet not in store.wallets                    # not a leader
    assert store.graded[wallet]["insider"]["verdict"] == "insider-ring"


def test_adoption_admits_clean_trader(cfg):
    insider._index_cache["key"] = None
    now = time.time()
    wallet = "CLEANWALLET" + "2" * 30
    events, rows = [], []
    for i in range(4):
        m = f"cleanmint{i}"
        events += roundtrip(m, 1.0, 3.0, now - 86400 + i)
        rows.append({"mint": m, "creator": f"DEV{i}", "funder": None,
                     "t": now - 90000})
    _seed_cache(cfg, wallet, events)
    _write_launches(cfg, rows)
    store = Store(cfg.data_dir)
    store.graded[wallet] = _import_row()
    adopt_import_passers(store, cfg.scout, screen=insider.Screener(cfg))
    assert wallet in store.wallets                        # earned the spot


def test_screen_disabled_admits_everyone(cfg):
    insider._index_cache["key"] = None
    cfg._d["scout"]["insider_screen_enabled"] = False
    now = time.time()
    wallet = "ANY" + "3" * 40
    events, rows = [], []
    for i in range(4):
        m = f"m{i}"
        events += roundtrip(m, 1.0, 3.0, now - 86400 + i)
        rows.append({"mint": m, "creator": "SAMEDEV", "funder": None,
                     "t": now - 90000})
    _seed_cache(cfg, wallet, events)
    _write_launches(cfg, rows)
    store = Store(cfg.data_dir)
    store.graded[wallet] = _import_row()
    adopt_import_passers(store, cfg.scout, screen=insider.Screener(cfg))
    assert wallet in store.wallets            # screen off → legacy behavior
