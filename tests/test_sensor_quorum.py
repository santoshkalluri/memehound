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
    # cold attack A3.2 (round 4): the trader books one chain signature
    # once, so each fake swap carries its own (a fixed "s" made a later
    # ROSTER buy read as a replay of the first)
    return WalletEvent(wallet=wallet, side="BUY", mint=mint,
                       token_amount=0.0, sol_amount=1.0,
                       sig=f"s-{wallet}-{ts}", ts=ts)


def gmgn_buy(wallet, ts=None, mint="CONV", *, sol_amount=999.0,
             token_amount=999.0):
    return WalletEvent(
        wallet=wallet, side="BUY", mint=mint,
        token_amount=token_amount, sol_amount=sol_amount,
        sig=f"gmgn-{wallet}", ts=ts, source="gmgn_feed",
    )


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


def test_gmgn_vote_records_pair_but_only_chain_event_can_trigger(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    t = make_trader(cfg, chg_m5=100.0)
    now = time.time()
    run(t.on_wallet_event(buy("ROSTER", now - 60), 80.0,
                          copy_allowed=True))

    run(t.on_wallet_event(gmgn_buy("WATCH", now), 80.0,
                          copy_allowed=True, observed_role="roster"))

    assert not t.positions
    assert t.sensor_buys["CONV"]["WATCH"][1] == 0.0
    assert t.sensor_roles["CONV"]["WATCH"] == "watcher"

    # The registered GMGN vote may second a later chain-truth roster event.
    run(t.on_wallet_event(buy("ROSTER", now + 1), 80.0,
                          copy_allowed=True))
    assert t.positions["CONV"].leader == "ROSTER"
    assert t.positions["CONV"].reason == "convergence"


def test_gmgn_vote_cannot_open_without_a_roster_leader_even_via_pile_in(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    cfg.as_dict()["copy"]["conviction_wallets"] = 1
    cfg.as_dict()["copy"]["conviction_min_roster"] = 0
    t = make_trader(cfg)

    run(t.on_wallet_event(gmgn_buy("WATCH", time.time()), 80.0,
                          copy_allowed=True, observed_role="roster"))

    assert not t.positions
    assert "WATCH" in t.sensor_buys["CONV"]


def test_gmgn_vote_does_not_resolve_or_mutate_non_vote_books(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    calls = []

    async def resolve(mint):
        calls.append(mint)
        return make_tok(mint=mint)

    t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
    run(t.on_wallet_event(gmgn_buy("WATCH", time.time()), 80.0,
                          copy_allowed=True, observed_role="roster"))

    assert calls == []
    assert t.sensor_buys["CONV"] == {"WATCH": (t.sensor_buys["CONV"]["WATCH"][0], 0.0)}
    assert not t.conviction_buys
    assert not t._hold_flow
    assert not t._leader_buy_tokens


def test_gmgn_sell_cannot_operate_the_exit_ladder(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("ROSTER", now), 80.0, copy_allowed=True))
    assert "CONV" in t.positions
    sell = WalletEvent(
        wallet="ROSTER", side="SELL", mint="CONV", token_amount=1_000,
        sol_amount=50, sig="gmgn-sell", ts=now + 1, source="gmgn_feed",
    )

    run(t.on_wallet_event(sell, 80.0, copy_allowed=True,
                          observed_role="roster"))

    assert "CONV" in t.positions


def test_two_sensors_record_but_never_enter(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    t = make_trader(cfg)
    now = time.time()
    run(t.on_wallet_event(buy("S1", now - 60), 80.0, copy_allowed=False))
    run(t.on_wallet_event(buy("S2", now), 80.0, copy_allowed=False))

    assert not t.positions                       # a sensor is never the thesis
    assert "convergence-sensor-only" in {m["kind"] for m in t.shadow.marks}


def test_sensor_only_mark_freezes_wallet_roles_and_clusters(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True

    class FakeClusters:
        def __init__(self, roots):
            self.roots = roots

        def add_buy(self, *_args):
            return None

        def independent_count(self, wallets):
            return len({self.roots[w] for w in wallets})

        def cluster_of(self, wallet):
            root = self.roots[wallet]
            return [w for w, value in self.roots.items() if value == root]

    class Audit:
        def __init__(self):
            self.rows = []

        def write(self, stage, action, **fields):
            self.rows.append((stage, action, fields))

    # C1/C2 are existing members whose names remain stable even if union-find
    # later chooses a different internal root or returns members out of order.
    clusters = FakeClusters({"W1": "C1", "C1": "C1",
                             "W2": "C2", "C2": "C2"})
    t = make_trader(cfg)
    t.clusters = clusters
    t.audit = Audit()
    now = time.time()
    run(t.on_wallet_event(buy("W1", now - 60), 80.0,
                          copy_allowed=False, observed_role="watcher"))
    run(t.on_wallet_event(buy("W2", now), 80.0,
                          copy_allowed=False, observed_role="sensor"))

    row = next(m for m in t.shadow.marks
               if m["kind"] == "convergence-sensor-only")
    expected = {
        "quorum_wallets": ["W1", "W2"],
        "quorum_roles": {"W1": "watcher", "W2": "sensor"},
        "quorum_clusters": {"W1": "C1", "W2": "C2"},
        "independent_count": 2,
        "convergence_window_s": 1800,
    }
    assert {key: row["f"][key] for key in expected} == expected
    audit = next(fields for stage, action, fields in t.audit.rows
                 if (stage, action) == ("strategy",
                                        "convergence-sensor-only"))
    assert {key: audit["evidence"][key] for key in expected} == expected

    clusters.roots["W2"] = "C1"
    assert {key: row["f"][key] for key in expected} == expected


def test_sensor_only_mark_snapshots_before_token_resolution(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True

    class FakeClusters:
        def __init__(self):
            self.roots = {"W1": "C1", "C1": "C1",
                          "W2": "C2", "C2": "C2"}

        def add_buy(self, *_args):
            return None

        def independent_count(self, wallets):
            return len({self.roots[w] for w in wallets})

        def cluster_of(self, wallet):
            root = self.roots[wallet]
            return [w for w, value in self.roots.items() if value == root]

    class Audit:
        def __init__(self):
            self.rows = []

        def write(self, stage, action, **fields):
            self.rows.append((stage, action, fields))

    async def scenario():
        resolve_started = asyncio.Event()
        resolve_release = asyncio.Event()

        async def resolve(_mint):
            resolve_started.set()
            await resolve_release.wait()
            return make_tok(mint=_mint)

        clusters = FakeClusters()
        t = Trader(cfg, cfg.data_dir, resolve_token=resolve)
        t.clusters = clusters
        t.audit = Audit()
        now = time.time()
        await t.on_wallet_event(
            buy("W1", now - 60), 80.0, copy_allowed=False,
            observed_role="watcher")
        marking = asyncio.create_task(t.on_wallet_event(
            buy("W2", now), 80.0, copy_allowed=False,
            observed_role="sensor"))
        await asyncio.wait_for(resolve_started.wait(), timeout=1.0)

        # Simulate another worker changing live evidence while token resolution
        # is in flight. The pending mark must retain the quorum that triggered it.
        t.sensor_roles["CONV"]["W1"] = "sensor"
        clusters.roots["W2"] = "C1"
        resolve_release.set()
        await marking
        return t

    t = run(scenario())
    expected = {
        "quorum_wallets": ["W1", "W2"],
        "quorum_roles": {"W1": "watcher", "W2": "sensor"},
        "quorum_clusters": {"W1": "C1", "W2": "C2"},
        "independent_count": 2,
        "convergence_window_s": 1800,
    }
    row = next(m for m in t.shadow.marks
               if m["kind"] == "convergence-sensor-only")
    assert {key: row["f"][key] for key in expected} == expected
    audit = next(fields for stage, action, fields in t.audit.rows
                 if (stage, action) == ("strategy",
                                        "convergence-sensor-only"))
    assert {key: audit["evidence"][key] for key in expected} == expected


def test_sensor_roles_mirror_event_time_prune(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    t = make_trader(cfg)
    now = time.time()
    t.sensor_buys["CONV"] = {"OLD": (now - 31 * 60, 1.0)}
    t.sensor_roles["CONV"] = {"OLD": "watcher", "ORPHAN": "watcher"}

    run(t.on_wallet_event(buy("NEW", now), 80.0,
                          copy_allowed=False, observed_role="sensor"))

    assert set(t.sensor_buys["CONV"]) == {"NEW"}
    assert t.sensor_roles["CONV"] == {"NEW": "sensor"}


def test_sensor_roles_mirror_periodic_prune(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True
    t = make_trader(cfg)
    now = time.time()
    t.sensor_buys["MIXED"] = {
        "OLD": (now - 31 * 60, 1.0),
        "LIVE": (now - 60, 1.0),
    }
    t.sensor_roles["MIXED"] = {
        "OLD": "watcher", "LIVE": "sensor", "ORPHAN": "watcher"}
    t.sensor_buys["GONE"] = {"OLD": (now - 31 * 60, 1.0)}
    t.sensor_roles["GONE"] = {"OLD": "watcher"}

    run(t.refresh({}, {}, 80.0))

    assert set(t.sensor_buys["MIXED"]) == {"LIVE"}
    assert t.sensor_roles["MIXED"] == {"LIVE": "sensor"}
    assert "GONE" not in t.sensor_buys
    assert "GONE" not in t.sensor_roles


def test_sensor_only_audit_requires_successful_shadow_mark(cfg):
    cfg.as_dict()["copy"]["sensor_quorum"] = True

    class Audit:
        def __init__(self):
            self.rows = []

        def write(self, stage, action, **fields):
            self.rows.append((stage, action, fields))

    t = make_trader(cfg)
    t.audit = Audit()
    now = time.time()
    run(t.on_wallet_event(buy("W1", now - 60), 80.0,
                          copy_allowed=False, observed_role="watcher"))
    run(t.on_wallet_event(buy("W2", now), 80.0,
                          copy_allowed=False, observed_role="sensor"))
    rows = lambda: [r for r in t.audit.rows
                    if r[:2] == ("strategy", "convergence-sensor-only")]
    assert len(rows()) == 1

    # Bypass Trader's shorter throttle to exercise Shadow's six-hour dedupe.
    t._sensor_only_marked.clear()
    run(t._mark_sensor_only(buy("W2", now), t.sensor_buys["CONV"]))
    assert len(rows()) == 1

    async def resolve_without_price(_mint):
        tok = make_tok(mint=_mint)
        tok.price_usd = 0.0
        return tok

    t.resolve_token = resolve_without_price
    t._sensor_only_marked.clear()
    run(t._mark_sensor_only(buy("X", now, mint="NO_PRICE"), {"X": (now, 1.0)}))
    assert len(rows()) == 1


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
