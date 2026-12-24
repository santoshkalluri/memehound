import json
import os
import time

from v2.bridge import Bridge

# relative to now: a frozen date ages past DORMANT_AFTER_D and every test
# wallet turns dormant-alumni (this suite's known time-bomb class, cf 08aa5b6)
T0 = time.time()


def make(tmp_path, graded):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    for f in ("decisions.jsonl", "launches.jsonl", "gmgn_telegram_adapter.jsonl"):
        (data / f).touch()
    (data / "graded.json").write_text(json.dumps(graded))
    (data / "tracked.json").write_text(json.dumps({}))
    (data / "sensors.json").write_text(json.dumps({}))
    return data, Bridge(str(data), str(tmp_path / "state"))


def grade_row(w, passed, net, wins, closed, at=T0):
    return {"wallet": w, "passed": passed, "net_sol": net, "wins": wins,
            "closed_trades": closed, "win_rate": wins / closed if closed else 0.0,
            "at": at, "graded_at": at}


def test_seed_builds_lanes_and_exports_transport_lists(tmp_path):
    graded = {}
    for i in range(60):   # 60 passers -> 45 own_ws, 15 overflow to the broad tier
        graded[f"P{i}"] = grade_row(f"P{i}", True, 60.0 - i, 6, 10)
    # Enough graded near-misses to overflow v1's own 1,000-wallet watch tier.
    # Only the ones BELOW that cut are candidates for a Cielo seat — the rest
    # arrive on our own Helius socket already.
    for i in range(1200):
        graded[f"N{i}"] = grade_row(f"N{i}", False, 13.0 - i * 0.01, 2, 4)
    data, bridge = make(tmp_path, graded)

    counts = bridge.seed_wallets()
    assert counts["graded"] == 1260
    bridge.snapshot()

    state = tmp_path / "state"
    transports = json.load(open(state / "transports.json"))
    assert len(transports["own_ws"]) == 45
    assert "P0" in transports["own_ws"]           # best edge -> fast lane
    gmgn = open(state / "gmgn-track-wallets.txt").read().split()
    assert len(gmgn) <= 2000 and len(gmgn) > 0
    assert "P45" in gmgn                          # copy overflow -> broad tier

    # Cielo buys COVERAGE: 50 wallets we do not already stream ourselves, and
    # never a copy candidate. Before 2026-08-02 the overflow above landed here
    # instead and 47 of the 50 were already on Helius.
    cielo = open(state / "cielo-wallets.txt").read().split()
    assert len(cielo) == 50
    assert not set(cielo) & bridge._streamed
    assert not any(w.startswith("P") for w in cielo)

    # a wallet appears in exactly one tier
    all_assigned = transports["own_ws"] + transports["cielo"] + transports["gmgn_tg"]
    assert len(all_assigned) == len(set(all_assigned))


def test_streamed_set_mirrors_v1s_own_subscriptions(tmp_path):
    """The copy roster, the sensors and the slow roster are all on our own
    socket, so none of them may take a Cielo seat (app.py:1319-1354)."""
    graded = {f"N{i}": grade_row(f"N{i}", False, 6.0 - i * 0.01, 2, 4)
              for i in range(700)}
    data, bridge = make(tmp_path, graded)
    (data / "tracked.json").write_text(json.dumps({"ROSTER1": {}}))
    (data / "sensors.json").write_text(json.dumps({"SENSOR1": {}}))
    (data / "slow-tracked.json").write_text(json.dumps({"SLOW1": {}}))

    streamed = bridge._recompute_streamed()
    assert {"ROSTER1", "SENSOR1", "SLOW1"} <= streamed
    # 3 rosters + the 600 watch tier (tracker.watch_tier_max 500->600
    # 2026-08-04; fallback constant synced 2026-08-05)
    assert len(streamed) == 603

    # a read failure must KEEP the old set, never shrink it to "nothing is
    # streamed" — that would refill Cielo with our own feed
    (data / "graded.json").write_text("{ this is not json")
    assert bridge._recompute_streamed() == streamed


def test_seed_survives_restart_and_reseed_is_idempotent(tmp_path):
    data, bridge = make(tmp_path, {"W1": grade_row("W1", True, 5.0, 3, 5)})
    bridge.seed_wallets()
    bridge.snapshot()

    bridge2 = Bridge(str(data), str(tmp_path / "state"))
    assert bridge2.wallets.get("W1")["grade"]["passed"] is True
    bridge2.seed_wallets()                       # reseed must not duplicate
    assert len(bridge2.wallets.rows) == 1


def test_wake_event_enqueues_wildcard_and_grades_reload(tmp_path):
    import json as J
    from v2.contract import Event
    data, bridge = make(tmp_path, {"W1": grade_row("W1", True, 5.0, 3, 5,
                                                   at=T0 - 30 * 86400)})
    bridge.seed_wallets()
    # W1 traded 30d ago; a fresh trade event = wakeup -> queue
    bridge.spine.ingest(Event(kind="smart_buy", source="gmgn_tg",
                              observed_at=T0, wallet="W1", mint="M1"))
    q = tmp_path / "state" / "wildcard-queue.jsonl"
    row = J.loads(q.read_text().strip())
    assert row["wallet"] == "W1" and "wake after 30d" in row["reason"]

    # graded.json rewritten -> next tick auto-mirrors without --seed-wallets
    (data / "graded.json").write_text(J.dumps(
        {"W1": grade_row("W1", True, 5.0, 3, 5),
         "W2": grade_row("W2", True, 9.0, 4, 6)}))
    bridge._maybe_reload_grades()
    assert bridge.wallets.get("W2")["grade"]["passed"] is True
