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
    for i in range(60):   # 60 passers -> 45 own_ws, 15 overflow to cielo
        graded[f"P{i}"] = grade_row(f"P{i}", True, 60.0 - i, 6, 10)
    for i in range(60):   # graded near-misses overflow cielo into gmgn tier
        graded[f"N{i}"] = grade_row(f"N{i}", False, 0.2, 2, 4)
    data, bridge = make(tmp_path, graded)

    counts = bridge.seed_wallets()
    assert counts["graded"] == 120
    bridge.snapshot()

    state = tmp_path / "state"
    transports = json.load(open(state / "transports.json"))
    assert len(transports["own_ws"]) == 45
    assert "P0" in transports["own_ws"]           # best edge -> fast lane
    cielo = open(state / "cielo-wallets.txt").read().split()
    assert len(cielo) <= 50 and "P45" in cielo    # passer overflow -> cielo
    gmgn = open(state / "gmgn-track-wallets.txt").read().split()
    assert len(gmgn) <= 2000 and len(gmgn) > 0

    # a wallet appears in exactly one tier
    all_assigned = transports["own_ws"] + transports["cielo"] + transports["gmgn_tg"]
    assert len(all_assigned) == len(set(all_assigned))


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
